# Pending: meme_jito_bot relay-bus push as the default trigger (follow-up to PR #769)

Status: spec only, not built. Lane B (`meme_jito_bot/`, `deploy/solana_laserstream_relay.mjs`). Start only after
PR #734 (meme `woundDown()` abort) has merged; rebase on it first.

## Why it was pulled from PR #769

PR #769 round 1 made `MEME_JITO_BUS_PORT` / `MEME_JITO_BUS_SOCKET` switch the runner into bus mode with no CLI flag and
reconnect forever. Review (Gemini, c588cc9f) found:

1. **P0, silent exit blindness after a relay restart.** The relay's bus `seq` restarts at 1 on every relay process
   start, but `createMemeBusSession().push(seq, line)` compares against the persisted `book.busSeq` and drops every
   `seq <= book.busSeq` as a duplicate. After a relay restart every frame is dropped, so signal-driven exits
   (stop-loss, dev dump, liquidity drained) never fire, while `keeper_status.json` still reports a healthy bus.
2. **State-dir collision.** Under the fleet supervisor `APEX_FLEET_STATE_DIR` is the file-feed book's directory; bus
   mode defaulted its book to the same directory, so the two books (file-feed and bus) could overwrite each other.
3. **Conflict + reconnect-loop hazard with PR #734**, whose `woundDown()` aborts the bus on an inventory drain; an
   unconditional reconnect loop would reopen the bus after a deliberate wind-down.

## Required design

### 1. Relay session epoch on every bus event

- `deploy/solana_laserstream_relay.mjs`: at bus creation draw `epoch` = 16 random bytes (hex) and stamp every wire
  event `{ epoch, seq, topic, ... }`. `seq` stays one counter across all topics (unchanged).
- The epoch also appears in the bus hello / status so a reader can log it.

### 2. Epoch-scoped `busSeq` (never compare across relay sessions)

- `book.busSeq` becomes `book.bus = { epoch, seq }`.
- `session.push(epoch, seq, line)`:
  - `epoch !== book.bus.epoch` => new relay session: set `book.bus = { epoch, seq: 0 }`, count `relaySessions += 1`,
    record a `bus_session_reset` journal entry, then process the frame (never drop it as a duplicate).
  - same epoch and `seq <= book.bus.seq` => duplicate (dropped, counted).
  - same epoch and `seq > book.bus.seq + 1` over ALL topics => gap (counted in status; see 4).
- A frame with a missing / malformed epoch is refused (fail closed, counted), never treated as the old session.
- Migration: an old book with only `busSeq` loads as `{ epoch: null, seq: busSeq }`; the first event (any epoch) resets it.

### 3. Bus checkpoint under `join(stateDir, "bus")`

- Bus mode always stores its book, journal and checkpoint under `join(stateDir, "bus")` (stateDir = CLI
  `--state-dir`, else `APEX_FLEET_STATE_DIR`, else the paper default), never in the file-feed book's directory.
- `keeper_status.json` stays at `stateDir` (the supervisor reads it there) and names the bus book path.

### 4. Health that cannot report healthy while exits are blind

- Feed every topic's `{ epoch, seq }` to the meme runner's own sequence tracker (heartbeats included) so gaps are real
  gaps. Note (W68 #769 round 4): the shared `keepers_evm/push_trigger.mjs` gate is wake / health only and keeps no
  sequence state, so exit-critical gap accounting must live in the meme runner, not in that gate.
- `pushTrigger.healthy` is false while: the socket is down, no event for `MEME_BUS_STALE_MS`, or any `meme_frame`
  was dropped as a duplicate in the last 5 s (the P0 signature). Each case is a distinct `state`.
- An open position with a bus that is not healthy for > `MEME_BUS_STALE_MS` raises the existing exit-watch alarm.

### 5. Reconnect loop guarded by `woundDown()` (after PR #734)

- The reconnect loop runs only while `!stopping && !session.woundDown()`; PR #734's abort ends it for good.
- Backoff 250 ms -> 5 s; the backoff resets only after a connection stayed up ~10 s (same rule as
  `keepers_evm/loopback_bus_trigger.mjs`).
- A session (decision / journal) failure is fatal: never reconnect past it.

## Tests required (fail before / pass after)

- Relay restart: seq resets to 1 under a new epoch => frames processed, a stop-loss frame closes the position.
- Same epoch replay => duplicates dropped; missing epoch => refused.
- Fleet run: bus book under `<stateDir>/bus`, file-feed book untouched.
- `woundDown()` during a disconnect => no reconnect.
- Heartbeat-only traffic => no false gaps, no decisions.
- Merge-tree clean against `feat/agent-desk` after #734.
