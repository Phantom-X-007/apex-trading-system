# OMS and execution review, 2026-11-20

Scope: apex/desk/execution.py (the Executioner, its slicer, batches), apex/desk/risk.py, apex/live/order_gate.py, hl_core_exec.py,
stack_exec.py, stack_testnet.py, mainnet.py (arming, the armed loop, flatten, disarm, the foreign-fills halt, the host lock),
exch_stops.py (stops by weight included), fast_watch.py, apex/singleton.py, apex/fsutil.py (write_durable, read_json_safe, replace_retry).
I read the code only and ran no orders. Each finding has a test in tests/test_oms_review.py. The tests for the two fixes (H1, H2) pass;
every other finding's test is `xfail(strict=True)` and fails today on its own assertion (checked with `--runxfail`).

No CRITICAL finding. No path was found that sends an opening order under mainnet HALT, double-sends after a timeout within a pass, or
lets a check meant for openings block a flatten's closes (the turnover hold and the HYPE price are the two partial exceptions: M5, L1).

## Findings

| id | sev | where | status |
|----|-----|-------|--------|
| H1 | HIGH | hl_core_exec.py:351 `cycle` | fixed |
| H2 | HIGH | desk/execution.py:172-200 `write_book`/`read_book`, PaperVenue, hl_core_exec.PaperSpot | fixed |
| M1 | MEDIUM | desk/execution.py:764-820 `Executioner.execute` | described |
| M2 | MEDIUM | mainnet.py:1208, stack_testnet.py:953 and 1271 | docs/pending/oms_fixes.md |
| M3 | MEDIUM | mainnet.py:391 `info` | described |
| M4 | MEDIUM | order_gate.py:48, 150 | described |
| M5 | MEDIUM | hl_core_exec.py:401, risk.py:86 | described |
| M6 | MEDIUM | stack_testnet.py:1532, 837 | docs/pending/oms_fixes.md |
| M7 | MEDIUM | mainnet.py:1214 | docs/pending/oms_fixes.md |
| L1 | LOW | hl_core_exec.py:345, 474 | described |
| L2 | LOW | stack_testnet.py:951 `_geared_submit` | docs/pending/oms_fixes.md (no test) |
| L3 | LOW | mainnet.py:1524, 1541 | described |
| L4 | LOW | mainnet.py:942 signer `check`; brokers.py; testnet_check.py:267 | docs/pending/oms_fixes.md |
| L5 | LOW | every `amount_to_precision` after the gate | described (no test) |
| L6 | LOW | singleton.py `held` | described (no test) |
| L7 | LOW | fsutil.py:104, hl_core_exec `_load` | described |
| L8-L10 | LOW | notes | no code defect |

### H1: a new trip is flattened at prices 20 s older than the ones that confirmed it (FIXED)
`cycle` reads `mids`, and `confirmed_halt` then pauses CONFIRM_S (20 s), calls `venue.refresh()` and reads again to confirm a new trip.
The flatten was still priced from the first read. Scenario: BTC long, 100 to 78 at the first read (an 11 % drawdown) and 75 at the
confirming read. The reduce-only IOC sell goes at 78 × 0.995 = 77.61, above the market. It does not fill, the result is FLATTEN INCOMPLETE,
and the next try comes at the next limit pass (five minutes on mainnet). This happens whenever the trip appears first in the cycle rather
than in `watch()`, for example when it crosses during stack_exec.run's build phase in a fast fall.
Fix: on a new trip, the cycle's mids are replaced by the venue's confirming read (merged, so a coin missing from it keeps the first price).
A trip that already stood is not re-read. Tests: `test_h1_*`.

### H2: a power cut can zero a paper book and stop the runner, and the testnet copy's limits with it (FIXED)
PaperVenue._save and PaperSpot.trade wrote through one fixed `<name>.tmp` with no fsync, and they were read back with `json.loads`. This is
lane E's failure class (risk.json, 2026-11-18): NTFS keeps the rename and loses the data. Every pass of that runner then raised at build.
The testnet copy's shadow is a PaperVenue, so `open_venue` and `shadow_only_pass` both failed, and fast_watch could not mark the book.
Nothing checked the testnet account's limits until the file was fixed by hand. Testnet and paper only: no mainnet path uses PaperVenue
(mainnet's NoSpot never writes).
Fix: `write_book` (the .bak first, then the file, each fsync'd under its own temporary name, through the module's replace_retry so lane H's
test still bites) and `read_book` (falls back to the .bak; raises CorruptFile, a ValueError, when neither reads). Tests: `test_h2_*`.

### M1: no stale-book cutoff
MainnetVenue and StackTestnetVenue keep `_m` from the start of the pass (watch) until a refresh, and the Executioner re-reads only
between slices. On mainnet a 70-order first pass priced its last orders from a mid about 2 minutes old (the code's own note, 2026-11-17).
The 100 bp price band is measured against that same mid, so it cannot catch the age. Effect: in a moving market, reductions do not fill and
openings fill up to 0.5 % past an old price.
Fix: `Executioner(clock=time.monotonic, max_mid_age_s=10)`: before each order whose plan mid is older, `venue.refresh()` and re-price as
the slices do; an opening with no fresh mid is skipped, and a reduction goes at the old one. Ship it off, then on. The test needs `clock=v.t`
once the fix lands.

### M2: the margin ceiling is checked before the order, not with it
MainnetVenue.submit refuses only when the use before the order is over MARGIN_MAX (0.80). An order that takes 0.79 to 0.99 goes through.
The testnet `_geared_submit` and `_submit_batch` work the same way against REAL_MARGIN_MAX. `test_mainnet.py::test_the_margin_reading_is_shared...`
asserts today's behaviour (0.70 to 0.90 passes), so the fix changes that test. The fix is in docs/pending/oms_fixes.md (order-send lines).

### M3: trade-path reads are not metered or retried
`mainnet.info` raises on the first 429 or 5xx. A 429 at the watch or flatten read fails the pass, and it is tried again 5 minutes later.
Research shares the IP's 1,200 weight a minute, and ratelimit.py says no trading path is metered.
Fix: retry 429 and 5xx twice (1 s, 3 s) for info bodies only (reads are idempotent), and call `ratelimit.acquire(info_weight(body),
"trade")`, which never waits but makes research yield.

### M4: no per-minute order-rate breaker
The gate caps a cycle at 200 and a UTC day at 1,200. Six passes in one minute (the C1 incident of 2026-11-18: a pass that raised after its
orders and was run again every 5 minutes) all pass: 600 in the test.
Fix: MAX_ORDERS_MINUTE (for example 200) kept in order_gate.json beside the day count, openings only, in shadow (ticket line only) first.

### M5: the turnover hold also holds the exits that are due
`risk.review` holds the whole cycle when turnover > max_turnover. The cut path (the hedge resize, the weekend legs due out) runs only for
stale targets, so a due exit waits with the rest.
Fix: in `cycle`, take the cut path on any hold except HALT (`not d.approved and not paused`).

### M6: owned.json grows without bound
`_check_owned` keeps every accounted fill id forever, and `own()` reads and rewrites owned.json durably before every order. Pass latency
grows, which feeds M1. Ids older than `at_ms` can never be returned again. Fix in pending (stack_testnet is being edited by the
reconcile agent).

### M7: an opening that rounding takes under $10 is a failed order on mainnet
The planner checks $10 before rounding, and MainnetVenue.submit answers "below venue minimum 10". That is not an `is_venue_skip` prefix,
so `failed` > 0, `did_its_job` is false, the next hour trades again and the owner is told of failed orders.
Fix: answer with `VENUE_SKIP + ...` (pending).

### LOW
- L1: `cycle` returns "held: no HYPE price" before it looks at FLATTEN or a trip, and so does `watch` (no trigger). The mainnet pilot holds
  no HYPE, yet its flatten depends on HYPE's mid. Fix: use px only for the spot leg; a flatten goes without it.
- L2: the testnet copy reads HALT once per pass (`paused`, run_testnet). A HALT set mid-pass does not stop that pass's remaining openings.
  Mainnet checks per order. Fix: the same `HALT.exists() and not o.reduce_only` check in `_geared_submit`/`_submit` (pending).
- L3 (clock domains): `_foreign_fills` puts its cutoff on the PC's clock (now, ARMED's time, SENT's start) and compares it with the
  exchange's fill times. With the PC s seconds fast, another loop's fills in the first s seconds after arming are not judged. Fix: lower the
  cutoff by the measured skew (state/fund/health.json `clock.skew_s`, PC minus exchange), never more. That is stricter: it only judges more.
- L4 (idempotency): the mainnet signer passes a plain order with no client id, or with another system's id. Every mainnet send path today
  uses `order_cloid` or a stop id, so requiring `ORDER_PREFIX + host_tag` (or an own stop id) is free and stricter. Order paths with no
  cloid: apex/execution/brokers.py CCXTBroker market_order, close and modify_sl (Binance/Bybit and MT5 runner, not Hyperliquid), and
  testnet_check.py:267, the manual check's reduce-only unwind. Random (non-deterministic) ids: `sweep_split` and `rest_closes`. Both are
  reduce-only, so a resend cannot close more than the position.
- L5: `amount_to_precision` in ccxt 4.5.45 ROUNDs (it does not truncate) after the gate has judged the unrounded size. On a coarse-step
  coin an opening can be up to half a step over its coin cap. Fix: the gate judges the rounded size, or openings round down.
- L6: `singleton.held` takes and drops the lock to probe it. A loop starting in that instant exits 3, and the probe answers "free".
  A small window; the next keepalive tick recovers.
- L7: write_durable writes the .bak first. If the main replace fails (Windows, about 5 s of a reader) or the power cuts between the two,
  the trip is only in risk.json.bak and `_load` reads the untripped main. The `_save` raises out of `cycle` before the flatten, so the next
  pass re-trips if the loss still stands; if the price came back, the "sticky" trip is lost. Fix: `_load(risk.json)` treats a .bak that
  holds a trip the main lacks as tripped.
- L8: with exchange stops on and the PC on, the next full pass re-opens a leg whose stop fired (no cooldown). This is by design ("it changes
  nothing the loop decides"), but note it before turning stops by weight on, since 10 % stops then re-enter after every 10 % move.
- L9: Hyperliquid's address limit is 10,000 requests plus 1 per USDC traded, then one request every 10 s. Unfilled IOCs and stop re-syncs
  spend it; a flatten under that limit takes about 10 s an order.
- L10: the code comments assume Hyperliquid refuses a repeated cloid (hl_core_exec.cycle docstring). Hyperliquid's error list does not
  document it. Idempotency really rests on planning from positions read fresh, which holds; do not rely on the dedupe.

## Lifecycles

Order (every HL order but resting closes and stops is an IOC): planned (Executioner.plan, from the venue's actual positions) → venue check
(`venue_order`: skip, or raise a reduction to the minimum) → gate PASS/BLOCK, the day count reserved and a ticket written before anything
goes → id recorded (testnet `own`, mainnet `record_sent`, fsync'd) → sent → filled (size and price confirmed) | refused | unconfirmed
(never resent: the owned id reconciles it) | unsent (batch only, proven by the exchange's clock past `expiresAfter`) | skipped.
Crash at any step: the next pass plans from positions again. A send that timed out but landed shows in positions; its id explains the fill
(testnet `check_owned`, mainnet SENT). Restart mid-pass: same hour, same ids for a scheduled pass; limit and flatten passes carry the minute.
There is no persisted per-order state; the reconcile agent is adding in-flight records.

Pass: lock (stack_exec.state_lock, an OS lock; mainnet its own LOCK and singleton "mainnet") → watch (limits, confirmed on a second read)
→ flatten at once, or build → cycle → journal → last_run.json. Two loops on one PC: singleton plus state_lock. Two machines: ARMED's host,
host-tagged ids, and the foreign-fills HALT (after the fact, within one pass).

Arm/disarm: `arm` writes ARMED (durable, host recorded); `disarm` moves it aside (an atomic rename). A torn ARMED reads from .bak; neither
readable reads as {}, which is not armed (fail closed). The signer checks armed and host on every action.

Flatten: FLATTEN file or a trip → stops cancelled first (mainnet) → reduce-only closes for every held coin, tagged with the minute →
FLATTEN INCOMPLETE lists what is left (dust under the minimum excepted) → retried every limit pass. The gate never blocks a reduction except
for format or a duplicate id; margin and HALT checks apply to openings only.

## Circuit breakers and invariants (coordinator's additions)

1. Child-order state machine. APEX has no Open/PendingCancel state for its own orders: every perp order is an IOC, and its Fill is
   terminal. Orders that do rest: the testnet's resting closes (cancelled at the start of each trading pass, before the account is read,
   with a second read when a mismatch could be a late fill) and the exchange stops (placed and seen resting before the old one is cancelled).
   Late fills reconcile by identity, not order: `check_owned` replays the fills under owned ids since `at_ms`, keyed by coin:tid. The batch
   look-up treats "canceled with part filled and no fill seen" as unconfirmed, never as refused. Gap: no persisted
   PendingNew/Sent/Terminal record per order; the reconcile agent's work covers it.
2. Breakers present: the fat-finger price band (100 bp from the decision mid, openings, signed price checked in batches); size per order
   (gate 40 % of equity except the hedge, Executioner max_order_frac 0.5, or 1.5 for the stacks); per-cycle (200) and per-day (1,200)
   counts; the soft day loss in the gate (half the day limit); drawdown and day halts, confirmed on a second read and sticky; margin ceilings.
   Missing: a per-minute order rate (M4) and a stale-book cutoff (M1). A book-vs-account mismatch halts the testnet copy (`check_owned` →
   REFUSED). Mainnet halts only on foreign fills and has no expected-vs-actual position check after a pass; that belongs in reconcile.py.
   Every fix proposed here is stricter than today and ships off or in shadow, as RULES.md asks.
3. Idempotency: see L4 and L10. Every Hyperliquid order path in apex/live and apex/desk carries a client id. Ids are deterministic per
   cycle, coin and leg, except sweep and resting closes (random, reduce-only). No path resends an order within a pass except a batch leg
   proven unsent.
4. Clock domains: the batch expiry is proven on the exchange's clock (good). Mixed: the foreign-fills cutoff (L3); the batch fills window
   (PC nonce less 60 s, safe: a miss reads as unconfirmed); the testnet fee look-up (PC less 5 s, a record only); day boundaries and the gate's
   UTC day (PC clock); the lock heartbeat (file mtime against wall time, one machine).

## Tests run
`tests/test_oms_review.py`: 6 passed, 11 xfailed. I ran every test file that imports a changed module (73 files): 1,548 passed, 9 skipped,
11 xfailed, and 25 failed plus 15 errors. Those 40 are identical with my changes stashed. They need the `deploy/` folder, which this
worktree does not have (test_deploy_server, test_installers, test_service_topology, test_hl_tick, three in test_mainnet*), plus two in
test_tape_io.
