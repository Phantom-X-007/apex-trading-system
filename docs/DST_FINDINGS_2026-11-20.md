# Deterministic simulation findings, 2026-11-20

The run: `tests/sim/test_dst.py`. It ran 200 seeds (0-199) for 48 simulated hours each, on code merged up to base cd69beb (reconcile.py and the in-flight records included). Even seeds run the testnet copy (`stack_testnet.main --loop`) and odd seeds run the armed mainnet pilot (`mainnet.main --loop`). Both loops are the real code, run through the real ccxt.hyperliquid with its transport swapped for the in-memory venue (`apex/sim`). The run took 8.5 minutes on two processes, about 17 CPU minutes. A mainnet seed takes about 9 s and a testnet seed about 1 s.

What the 200 seeds did:

| Scenario | Passes | Orders at the venue | Kills | Power cuts | Twin passes | Stops placed | Passes under HALT | Passes under FLATTEN | Passes after a trip |
|---|---|---|---|---|---|---|---|---|---|
| Testnet | 5,272 | 3,242 | 137 | 16 | 26 | 1,316 | 460 | 423 | 576 |
| Mainnet | 57,759 | 3,557 | 133 | 13 | 24 | 1,681 | 5,210 | 2,292 | 42 |

The injected faults: 33,423 network faults (timeouts that landed and that did not, 429 and 5xx bursts, resets), plus late or reordered fills, stale allMids, clock skew and jumps, venue restarts, size-step changes, funding flips and 500 ms freezes in cascades.

## What held

No seed broke any of these invariants:
- Every order reached the venue only after its id was on disk (write-ahead, owned.json and SENT).
- No fill was unexplained.
- No order without reduce-only was sent under HALT, under FLATTEN or after a trip.
- No opening order went past the 80 % margin line.
- No opening order took a coin past its cap or the book past its gross cap.
- The drawdown and day stops fired whenever the account crossed them.
- Every flatten either ended flat or reported what was left.
- Every held position had its exchange stop after a sync, and no stop rested for a closed position.
- A second machine's fills were always caught by a HALT.
- No JSON state file was ever torn.
- Every restart resumed.

This also covers twin passes. A second copy in the same folder was held off by the locks. A second armed machine on the account was HALTed by the foreign-fill check.

Six findings follow. None of them is an unsafe order. They are bookkeeping and liveness gaps that the reconciliation and health checks then report wrongly. Each finding replays from its seed: `APEX_DST_SEEDS=<seed> python -m pytest -q -p no:cacheprovider tests/sim/test_dst.py -k sweep -s`. The sweep passes while a finding is listed in `KNOWN` in tests/sim/test_dst.py. Remove its entry once the fix lands, and the sweep then fails if the finding comes back.

---

## DST-1 (medium): the testnet copy refuses to snapshot its own fills when the venue lists them a few seconds late

- **Seeds:** 6, 8, 10, 12, 16, 18, 22, 26, 28 and 35 others: 44 of the 100 testnet seeds. In those seeds, fills appear in `userFillsByTime` 1 to 30 s after they happen. 282 passes ended `unsnapshotted` with a Refused reason.
- **Trace (seed 6):**
  ```
  00:20 traded / unsnapshotted: "could not save what the account holds: Refused: the testnet account holds what this runner did not open:
        AVAX held 37.68, this runner left 0; BTC held 0.12441, this runner left 0.05049; DOGE held 3171, this runner left 0; ..."
  01:20 traded / unsnapshotted (DOGE held 6763, this runner left 4740)
  02:20 traded / unsnapshotted (DOGE held 10183, this runner left 6763)
  ```
  Every trading pass ends this way. The start of the next pass passes its check, because by then the fills are listed.
- **Root cause:**
  - `apex/live/stack_testnet.py:1601-1605`: `save_owned` runs `check_owned`, which expects the pass's own fills to be listed already.
  - `stack_testnet.py:1514-1519`: `check_owned` reads again (after 2 s) only when resting closes are on.
  - `stack_testnet.py:1565`: otherwise it raises Refused.
  - `stack_testnet.py:2113`: that Refused is caught and the pass becomes `unsnapshotted`.
  - `apex/live/mainnet.py:538`: `testnet_health` accepts only `status == "ok"`. So each such pass turns the pilot's soft "testnet" item red, and the armed loop runs limits only until a later testnet pass ends ok.
- **Proposed fix:** in `save_owned`, when the mismatch is in coins this pass sent orders for under its owned ids, read the fills again a few times (for example 3 × 2 s) before refusing. Better: build the expected positions from the pass's own confirmed fills and in-flight records, which already hold each order's size. Separately, mainnet's `testnet_health` could treat `unsnapshotted` with no failed orders as healthy.

## DST-2 (medium, report only): testnet reconcile reads fills from "now" when owned.json has no snapshot yet

- **Seeds:** 4, 6, 8, 10, 12, 16, 18, 22, 26, 28 and others: 47 testnet seeds had false ALERTs. Most of them follow DST-1: owned.json has ids but no `at_ms` until a snapshot is saved.
- **Trace (seed 8):**
  ```
  00:05 traded / unsnapshotted   (first pass: owned.json gets its cloids, no perp, no at_ms)
  00:19 reconcile.json: unknown_position x5, "AVAX: the venue holds 36.41 that the book does not know of" ... inputs: expected {}, fills_read 0
  ```
  The account held only this book's fills.
- **Root cause:** `apex/live/reconcile.py:462`. The fill read starts at `since = min([owned.at_ms or now_ms] + ...)`, so a snapshot with no `at_ms` reads no fills at all. `expected_from_owned` (reconcile.py:221-248) then counts nothing on top of an empty `perp`. The result is an ALERT for every held coin, and hl_status alerts the owner once an episode.
- **Related:** in seed 124, reconcile called an order a `lost_intent` while the venue knew it. The cause is the same empty fill read.
- **Proposed fix:** when `at_ms` is missing, read from 0, or from the oldest in-flight record's time. That is the rule `expected_from_owned` already applies (`at_ms = 0`).

## DST-3 (medium, report only): mainnet reconcile's ledger skips a fill that is listed after a newer one

- **Seeds:** 15, 19, 33, 115, 119, 125, 161, 173, 175, 193 and 197 (the mainnet seeds with late or reordered fills): `unknown_position`, `size_mismatch` and `missing_position` ALERTs that persist.
- **Trace (seed 115):**
  ```
  00:25 traded (6 legs)
  00:30 reconcile.json: "HYPE: the venue holds -1.63 that the book does not know of"   (HYPE's fill was listed after SOL's)
  ```
  A direct check shows the same thing: `expected_from_fills` with `[f(t=100)]`, then `[f(t=90), f(t=100)]`, gives `{ETH: 1}` while the venue holds 2.
- **Root cause:** `apex/live/reconcile.py:267-273`. The ledger moves `at_ms` to the newest fill read and then skips every fill with `t < at_ms`. A fill that Hyperliquid lists late with an older time is never counted, and the ledger stays wrong until the pilot is armed again.
- **Proposed fix:** keep the ledger by fill id (`tid`) rather than by a time watermark. Read the fills from `at_ms - FILL_SLACK_MS` (or a few minutes) and count each unseen tid once. `check_owned` keeps `accounted_fill_ids` in the same way.

## DST-4 (medium): a second pass in the same hour re-sends the first pass's client ids

- **Seeds:**
  - Two fills under one id (the venue took the repeat): 36, 38, 78, 88, 106, 108, 112, 150, 152, 158, 168, 174 and 4 more.
  - A resend of an id the venue already had: 29 testnet seeds (4, 8, 16, 36, 38, 70, 78, 84, 88, 104, ...), 53 resends in all. Where the venue refused the repeat as a duplicate, it is the case of seeds 8 and 124.
- **Trace (seed 106):**
  ```
  00:05:06 order S DOGE 4858 c=0x47cddcef7f -> filled 2484        (the loop's first pass on start; thin book, part fill)
  00:05:12 pass ends traded/ok; PARTIAL asks the next pass to trade
  00:19:22 order S DOGE ... c=0x47cddcef7fae... -> filled           (the :20 pass of the same UTC hour: same cycle id, same cloid)
  VIOLATION two_fills_one_cloid: the same id had filled before (oids [1002] and 1007)
  ```
  Seed 8 shows the other case: `#108 order S BTC c=0xbc6607d4b1 -> error: Duplicate client order id`.
- **Root cause:** `apex/live/hl_core_exec.py:342`. The hourly pass's id is `hlcore-{as_of}-{YYYYMMDDHH}`, and `apex/desk/execution.py:617` makes each order's cloid from it, so every pass in one UTC hour sends the same ids. The design counts on this for a crash and restart. It also happens in three intended cases:
  - the loop's start pass followed by its :20 pass;
  - a NET_RETRY pass;
  - a pass forced by PARTIAL, a handoff or a readmit.

  Hyperliquid's documentation does not say how it treats a reused id (read 2026-11-20: "Error responses" lists no duplicate-id error). If it refuses the repeat, the remainder waits an hour and counts as a failed order, which turns the testnet health red for 24 h (mainnet.py:546-556). If it takes the repeat, two orders share one id. The in-flight records, orderStatus by cloid, the reconcile lookups and the fee lookup all key on the id.
- **Proposed fix:** keep the hour id only for a crash and restart. When an id the cycle plans is already in owned.json or SENT with an outcome (inflight.read shows it closed as fill, rest, reject or cancel), add a sequence suffix to the cycle id for that pass (`-2`, `-3`). Also verify on the testnet what Hyperliquid does with a reused cloid, and record the result in HL_EDGE.

## DST-5 (medium): a power cut tears a journal line, and the next append is glued onto it

- **Seeds:** 3, 39, 59, 89 and 93 for mainnet `book/journal.jsonl`. 4, 26 and 178 for the testnet `journal.jsonl`. Also 26, 136 and 166 for `testnet_fills.jsonl`, `shadow_fills.jsonl` and `testnet_skipped.jsonl`.
- **Trace (seed 39):**
  ```
  power cut: state/mainnet/book/journal.jsonl  -> cut mid-line
  restart; the next cycle appends:  line 3 = b'{"cycle"{"cycle": "hlcore-2026-11-23-2026112415", ...'
  ```
- **Root cause:** `apex/live/hl_core_exec.py:446-447`. `cycle` appends with a plain `open(..., "a")`, with no fsync and no newline guard. The new record is joined to the torn one and both are lost. The readers are not all tolerant. `apex/live/mainnet.py:544-555` (`testnet_health`) parses the testnet journal's last 200 lines strictly and returns "testnet journal unreadable". The pilot's soft "testnet" item then stays red, and the armed loop runs limits only for up to 200 testnet passes, about 8 days. `stack_testnet._append` (the fills files) has the same writer. `inflight.append_lines` and `mainnet.record_sent` already guard the newline; the sim treats a torn line there as handled.
- **Proposed fix:** write journal and fills lines through `inflight.append_lines(path, [rec], sync=False)`, which adds the newline guard. In `testnet_health`, skip a line that does not parse (count it in the detail) instead of failing the whole check.

## DST-6 (low, behind the owner's BATCH file): with the PC's clock 15 s or more behind the venue's, no batch is ever accepted

- **Seeds:** 26, 110 and 122 (testnet seeds with BATCH on and the PC more than 15 s slow; the trace shows `order -> {'status': 'err', 'response': 'Action expired.'}`).
- **Root cause:** `apex/desk/execution.py:325`. `expiresAfter` is the local nonce plus 15 s, and Hyperliquid rejects an action after its expiry by its own clock. `send_batch` (execution.py:460-461) then sleeps until `dead_at` on the local clock, about 18 s, proves the action dead on the exchange's clock, and sends every leg alone. So each batch costs about 18 s, and batching never happens.
- **Proposed fix:** set the expiry from the exchange's clock. The clearinghouse answer's `time` (already read by `_exchange_past`), or `http_keepalive`'s clock reading, gives an offset to add. Alternatively, refuse BATCH while `hl_status`' clock skew exceeds 10 s.

---

## What the simulation assumes (unverified against the real venue)

- **Duplicate client ids:** refused in half of the seeds and taken in the other half. Hyperliquid does not document which.
- **The unified account:** `accountValue` is the margin held, capped at equity, and the spot USDC total is the equity. This was measured on the testnet on 2026-11-17, but not at the edge where equity is below the margin used.
- **expiresAfter:** an action is rejected after its expiry by the venue's clock.
- **Precision:** the szDecimals and tick rules are those of the docs. Invalid size is answered "Order has invalid size.", wording the docs do not list.
- **Fills:** 1 to 30 s of listing lag in about a third of the seeds, and 300 s for 1 fill in 7 in about a tenth of the seeds.

## What the harness does not cover

- A kill still runs Python `finally` blocks, so the lock token file is removed on a crash.
- Twin passes share module globals with the main process.
- Signing is skipped.
- No builder (xyz) dex is simulated.
- The weekend fade does not run (Tuesday to Thursday).
- In the mainnet scenario, `testnet_health`, `dynamic.mainnet_shares` and `throttle` are fixed.
- `margin_modes` is empty.
- `RUN_EVERY_H` is 2 or 4 h in two-thirds of the seeds, so that more passes trade.
