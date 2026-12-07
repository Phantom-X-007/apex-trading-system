# Solana feed sidecars: relay + live snapshot writer (W69, Lane B)

Two read-only processes feed the two Solana bots on the EU host. Both run under `deploy/fleet_supervisor.mjs` (the
same supervisor the systemd unit and the compose `fleet-supervisor` service start) when the fleet profile is
`eu-solana-push`. Neither holds a key, an arming flag or a signer; both ship disarmed with everything else.

Delivered in two PRs (the lane guard forbids mixing): the Lane B PR adds the supervisor entries, env scoping, wiring
check, writer CLI, meme notice and deploy units; the stacked Lane A PR adds the relay's supervised mode (SOL_RELAY_*
settings, 1 s status heartbeat, refusal of a non-live supervised run, exit 1 when a supervised stream ends), the
EU / root env templates, the preflight profile mirror and `deploy/benchmark_sol_push_latency.mjs`. Until the Lane A PR
lands, a supervised relay has no live mode and ends at once: run `eu-solana-push` only with both merged.

| Sidecar id | Entry | Produces | Consumer |
|---|---|---|---|
| `sol_laserstream_relay` | `deploy/solana_laserstream_relay.mjs` | loopback NDJSON event bus (`SOL_RELAY_EVENT_BUS_PORT`), meme `feed.jsonl` | `sol_jito_bot` push trigger (`SOL_JITO_EVENT_BUS_PORT`, PR #769); `meme_jito_bot` file feed |
| `sol_snapshot_writer` | `sol_jito_bot/live_pool_snapshot_writer.mjs` | `SOL_JITO_POOL_SNAPSHOT_FILE` (atomic) | `sol_jito_bot` opportunity producer (file source) |

## State transitions

Relay (supervised): `SPAWN -> RUNNING (status heartbeat every 1 s) -> {stream frames -> bus publish}`;
`RUNNING -> GLOBAL_HALTED` on `GLOBAL_HALT` / relay `HALT` (exit 3); `RUNNING -> exit 2` when the env is not read-only
(an arming flag that is not "0") or not a live mode; crash / hang -> supervisor deadman (`relay_status.json`
`heartbeat_ms` older than 15 s) -> SIGTERM -> backoff -> respawn; 5 crashes in 5 min -> QUARANTINED.

Writer (supervised): `SPAWN -> LOOP { fetch single-slot snapshot (3 read-only RPC methods) -> atomic write -> status }`
every `--interval-ms` (400); a failed fetch writes no snapshot (the old one ages out) and records the code in
`writer_status.json`; SIGTERM -> exit 0; crash / hang -> deadman on `writer_status.json` -> respawn.

`sol_jito_bot` cycle trigger (PR #769 `createSolPushTrigger`): `POLL (no bus configured)`;
`PUSH (bus connected, event within 2 s)`: a changed `sol_delta` wakes a cycle, the poll timer is idle;
`PUSH -> POLL` at once on socket close (relay crash / restart) and after 2 s of bus silence (stale relay);
`POLL -> PUSH` on the next bus event after the reconnect (250 ms -> 5 s backoff).

`sol_jito_bot` data path, every cycle: read the snapshot file -> refuse if missing, future-dated or
`now - asOfMs > SOL_JITO_POOL_SNAPSHOT_MAX_AGE_MS` (2 s) -> producer slot-freshness gate against the cycle's own RPC head
-> candidates. A dead writer therefore produces `POOL_SNAPSHOT_STALE` and zero candidates within 2 s.

## Invariants

1. The sidecars' env is a closed allowlist (`buildReadOnlySidecarEnv`): the relay gets exactly the ten names it reads
   (`SOL_RELAY_ENV_NAMES`: `SOL_RELAY_STREAM`, `_EVENT_BUS_PORT` / `_SOCKET`, `_PROGRAMS`, `_ACCOUNTS`, `_LOGS_MENTIONS`,
   `_COMMITMENT`, `_MEME_FEED`, `_ENDPOINT`, `_X_TOKEN`), the writer its three; a key-file path (`SOL_RELAY_KEYFILE`,
   `_SIGNER_FILE`, `_ID_JSON`, ...) reaches neither. No `*_ARMED` variable at all (not even "0"), no secret-named
   variable except the relay's own `SOL_RELAY_X_TOKEN` (a secret name, never an "own URL"), and no private-key material
   ANYWHERE in a value under any name. Round 3 (#779): key material is recognised by EXACT MATCH, not by shape (a 64-hex
   Yellowstone x-token and a 32-byte hex key are the same shape). `collectHostKeyIndex` reads every signing key the host
   configures for any bot (inline `*_PRIVATE_KEY` / `*_KEY` values and the files behind `*_PRIVATE_KEY_FILE`,
   `APEX_SOL_KEYPAIR_FILE`, `APEX_SUI_PRIVATE_KEY_FILE`, `*_KEYSTORE`, ...; never an API-key / token / UUID name), parses
   each to raw bytes (seed, Sui flag || seed, 64-byte keypair) and fingerprints them in hex, base58, base64 / base64url,
   decimal byte list and `suiprivkey` bech32; public keys are never fingerprints. A value is unwrapped (NFKC, zero-width
   characters, JSON `\u` escapes, %XX up to 4 levels, lower-case / whitespace-free copies) and refused when any
   fingerprint is a substring, when it names a configured key file, or on the three unambiguous shapes (PEM block,
   `suiprivkey1`, 12-24 word mnemonic). The key buffers are zeroed after fingerprinting; an unreadable key file is
   reported by variable NAME and skipped. The relay keeps its own refusal (`enforceRelayDisarmed`), which an absent flag
   passes, so it runs next to armed bots without ever seeing their flags.
2. `allowLive` on a sidecar is a config error; a sidecar never counts as an armed bot, never takes the gas floor and
   never touches a signer lock.
3. A push event is a wake-up only: every cycle takes its own RPC head and its own snapshot read. Nothing on the bus is
   priced or signed from.
4. Never act on stale data: a stale / missing snapshot yields no candidates; a stale / closed bus returns the bot to
   its poll timer. Both are visible (`soakMetrics.pushTrigger.healthy`, producer `lastReason`).
5. One writer per snapshot file: the supervisor refuses `eu-solana-push` with `sol_snapshot_writer` enabled while the
   bot's env also sets `SOL_JITO_LIVE_SNAPSHOT_CONFIG_FILE` (the bot would write the same file in-process).
6. Wiring is typed (`assertSolanaFeedWiring`, before anything spawns): each bus side is `{kind: "port", port 1..65535}`
   or `{kind: "socket", path}` (resolved against the root). Refused: `_PORT` and `_SOCKET` both set on one side, a port
   that is 0 / out of range / not an integer, relay + `sol_jito_bot` with either side unset or different in kind or
   value, and the writer + `sol_jito_bot` with `SOL_JITO_PRODUCER=0`. Round 3: nothing is dropped silently. A variable of
   a sidecar's closed list that is set but would not reach it (for ANY filter) fails the start, naming the variable and
   a reason code (`CONFIGURED_SIGNING_KEY`, `KEY_FILE_PATH`, `PEM_PRIVATE_KEY`, `SUI_PRIVATE_KEY`, `MNEMONIC`,
   `TELEGRAM_TOKEN`), never the value; the relay needs `SOL_RELAY_ENDPOINT`, the writer `SOL_JITO_SNAPSHOT_RPC_URLS`, and
   a relay feeding `sol_jito_bot` needs `SOL_RELAY_PROGRAMS` or `SOL_RELAY_ACCOUNTS`.
7. `--once` is bounded for both: the writer runs `--once`, the relay `--duration-sec 1` (a one-second run of the same
   live stream under the Lane A supervised mode, then a clean stop), so a `--once --profile eu-solana-push` smoke
   finishes instead of waiting for `ONCE_TIMEOUT`.

## Failure modes

| Failure | Effect | Bot behaviour |
|---|---|---|
| relay crash | bus socket closes; status heartbeat stops | push gate down at once -> poll (1 s); supervisor respawns relay |
| relay hang / upstream stream dead | no bus events | bus stale after 2 s -> poll; hung process -> deadman restart after 15 s |
| relay streams slots but no account delta | heartbeats only | heartbeats count only within 10 s of the last `sol_delta` (`SOL_PUSH_DELTA_LIVENESS_MS`): push unhealthy -> poll |
| relay restart (seq resets) | new connection | #769 gate keeps no seq state: resumes push, nothing wedged |
| writer crash / RPC down | snapshot stops updating | `POOL_SNAPSHOT_STALE` after 2 s: zero candidates, never stale prices |
| torn snapshot write | impossible: temp file + rename | — |
| GLOBAL_HALT | relay exits 3; supervisor holds every child | bots halt by their own HALT path |

## Writer config file (`SOL_JITO_SNAPSHOT_CONFIG`)

JSON, validated by `normalizeWriterConfig` before any network I/O (Drift / dSOL refused, unknown venues refused,
at most 16 LSTs and 16 pools each). Example with public mainnet addresses only, checked on 2026-12-07 with
`getAccountInfo` (owner program and account size):
`sol_jito_bot/live_snapshot_config.example.json`.

- `kaminoWsolReserve.address`: Kamino Main Market WSOL reserve `d4A2prbA2whesmvHaL88BH6Ewn5N4bTSU2Ze8P6Bc4Q`
  (owner `KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD`, 8624 bytes).
- `lsts[].stakePool.address`: Jito stake pool `Jito4APyf642JPZPx3hGc6WWJ8zPKtRbRs4P815Awbb`
  (owner `SPoo1Ku8WFXoNDMHPsrGSTSG1Y47rzgn41SLUNakuHy`).
- `lsts[].pools[]`: Orca SOL/JitoSOL whirlpool `Hp53XEtt4S8SvPCXarsLSdGfZBuUr5mMmZmX2DRNXQKp`
  (owner `whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc`, 653 bytes).
- Optional: `sanctum: { venue: "sanctum_infinity" | "sanctum_reserve", unstakeFeeBp, mintFeeBp }`,
  `pools[].arrayRadius` (0-6, default 2), `pools[].computeUnits`, `maxSlotSpread` (default 2), `maxSlotLag`
  (default 10), `commitment` (`confirmed` default).

## meme_jito_bot

The meme bot is fed by the relay's `feed.jsonl` (`SOL_RELAY_MEME_FEED`, the bot's own `<state>/feed.jsonl`), the
reviewed file-feed path. `MEME_JITO_BUS_PORT` / `MEME_JITO_BUS_SOCKET` are still not a push trigger: PR #769 pulled
meme bus push (relay-restart sequence P0, see `docs/pending/meme_bus_default.md`). The runner now reads the two
variables and says so on start instead of ignoring them silently.
