# Binance spot / Hyperliquid perp pair executor: design note

Status: built 2026-11-26, Lane A, **testnet only**. Production orders are refused in code: `apex/carry_exec/gate.py` holds
`LIVE_ORDER_CAPABLE = False`, so no code path reaches `api.binance.com` or `api.hyperliquid.xyz` with an order. Section 9 sets out the
owner's promotion step. Nothing here has placed a real order, and no key has been read or stored.

Route: long Binance spot `<COIN>USDT` and short Hyperliquid perp `<COIN>`, in equal base quantity. This is research D's CC_BX sleeve:
about $17-21 a day per $100k (docs/research/PRODUCTION_PLAN.md section 2, #2). Today it exists only as the paper book
`apex/fund/carry_forward_book.py`. That book decides **what** to hold. This executor decides **how** to get there without leaving a leg
unhedged.

Code: `apex/carry_exec/` (`engine.py` the pure core, `binance_spot.py`, `hl_perp.py`, `executor.py`, `sim.py`, `gate.py`), CLI
`scripts/run_bn_hl_pair.py`, tests `tests/test_carry_exec_*.py`.

## 1. Units, clocks, valuation

- **Money and sizes are exact `Decimal`.** Sizes are rounded to each venue's own step: Binance `LOT_SIZE.stepSize` from `exchangeInfo`;
  Hyperliquid `10^-szDecimals` from `meta`, checked against ccxt's `amount_to_precision` before signing (a disagreement refuses the
  order). Binance prices are rounded to `PRICE_FILTER.tickSize`, always away from the aggressive side, so a limit never exceeds its band.
  Hyperliquid prices are set by the shared HL order path (ccxt, five significant figures).
- **FX** (docs/pending/hl_vs_cex_usdc_usdt_basis.md). Binance legs are quoted in USDT and valued in USDC at the live Binance `USDCUSDT`
  mid `x` (USDT per USDC): `value_usdc = qty x bn_mid / x`. Caps and clip sizes are in USDC. `x` is read with the books in the same
  pass. It is refused (no openings) when missing, older than `max_fx_age_ms`, outside 0.95..1.05, or moved more than
  `fx_max_jump_bp` from the last pass. The basis check is `(hl_mid / (bn_mid / x) - 1) x 1e4`, the carry book's `basis_bp`. On the
  Binance testnet, which may not list USDCUSDT, `fx_fixed` may stand in for the book. Production refuses `fx_fixed`.
- **The hedge is equal base quantity, not equal value** (carry book "Hedge"). HL perps track the USDT number, so equal quantity is
  price-neutral, and the ~12 bp USDC/USDT gap is FX exposure, reported, not traded away.
- **Three clocks, never mixed** (GROUND_TRUTH 0.2):
  - Venue time: Binance `serverTime` (`GET /api/v3/time`); HL `l2Book.time` and the `clearinghouseState.time` used for expiry proofs.
  - Receipt time: a monotonic ms stamp on every book; freshness is judged on it.
  - Wall time: journal stamps and the legging timer only, which must survive a restart.
- **Binance requests** are stamped `wall + offset`, with the offset measured from `serverTime` at start-up and every
  `time_sync_every_s`. An offset beyond `max_clock_offset_ms` blocks openings.

## 2. Pair states

Per coin. The status is derived from the book's confirmed fills and the target, so a restart recomputes it rather than trusting a
stored label.

| State | Meaning | Leaves by |
|---|---|---|
| FLAT | spot 0, perp 0 | target > 0 and openings allowed: ENTERING |
| ENTERING | hedged, below target by more than the band | reaches the band: HELD; target 0 / FLATTEN: EXITING |
| HELD | hedged, inside the band | target change / FLATTEN: ENTERING or EXITING; fee drift, cap or leverage trim: REBALANCING |
| REBALANCING | a repair clip (fee-in-base drift) or a trim (cap lowered, HL leverage past `lev_trim`) | hedged and in band: HELD |
| EXITING | hedged, above target (0 when exiting) | flat: FLAT |
| BROKEN | unhedged beyond dust past `max_legging_ms`, or the hedge leg refused `max_hedge_attempts` times | the excess leg is unwound: whatever the position then is |

A clip is the unit of work: one **lead** IOC on one venue, then **hedge** IOCs on the other until the pair is hedged again. It is
OPEN (buy spot / sell perp), CLOSE (sell spot / buy perp, reduce-only) or REPAIR (no clip was open: fee drift or a restart).

## 3. Invariants

Each is checked by `engine.check_invariants` after every outcome, in the simulator and in the property tests.

- **I1, hedge band.** Imbalance `imb = spot + perp`: base units, positive means excess spot. The pair is *hedged* when
  `|imb| < max(step_bn, step_hl)` or `|imb| x px_usdc <= dust_usdc`. Outside a clip it must be hedged. Inside a clip,
  `|imb| <= clip qty + one coarse lot + dust_usdc / px`, because a clip may start from a dust residual the last one left. The auto lead
  then picks the leg that shrinks that residual, and the hedge clears it with the clip. `dust_usdc` is at least 1.5x both venues' minimum order (HL $10, Binance `minNotional / x`), so
  any imbalance that is not dust can be traded on either venue. A coin whose coarse lot is worth more than `dust_usdc` is refused.
- **I2, one unhedged clip.** At most one pair that is unhedged, or has an order whose outcome is unknown, adds exposure at any time.
  "Adding" is judged by what the orders do, not by the clip's kind: a pending Binance buy or HL sell (a REPAIR or CLOSE neutralize buy
  counts), or an unhedged pair inside an OPEN clip (or outside any clip). While one pair is open-risk, no other pair opens or adds
  exposure, and the pair with the unknown outcome sends nothing until its lookup lands. Every other pair keeps only its *risk-driven*
  reductions: FLATTEN, RED/BLACK margin defense, the funding stop, HL leverage past `lev_trim`, and the excess leg of an unhedged pair (a
  Binance sell or a reduce-only HL buy). Ordinary target exits, band rebalances and cap trims wait for the lookup. A non-BLACK close
  beside an unknown leads on the venue of the unknown order (HL when both are stuck; BLACK always leads on HL), never on the healthy
  venue first, so a lead that sticks too leaves its pair hedged; it waits if that venue refuses the size. One lookup stuck UNKNOWN
  through a venue outage thus never freezes the book's risk defence (W62 A-1). More than one open-risk pair with at most one adding is
  not a breach; the pass reports it as `open_risk` (count, coins, adding) in the status. Clips run synchronously, one at a time.
- **I3, no short spot.** A spot sell is at most `min(book spot, Binance free - baseline)`, floored to the step. The executor never sells
  inventory it did not buy, and never more than the venue shows free.
- **I4, perp short only.** Perp sells open or add to the short and are never reduce-only. Perp buys are always reduce-only, so the perp
  can never flip long.
- **I5, reductions never blocked.** HALT, FLATTEN, caps, stale targets, reconcile mismatches and rate budgets block *openings* only.
  Unwinds and closing clips go, with the reserve of the Binance rate budget kept for them.
- **I6, idempotency.** Every order carries a deterministic client id: `encode_client_id(venue, "bnhl|<env>|<tag>|<coin>|c<seq>",
  coin, "<role><attempt>")`, so `0x`+32 hex on HL and `apx-`+32 hex on Binance (both venues' alphabets).
  - The intent is fsync'd to `journal.jsonl` **before** the send.
  - An outcome that is not established is UNKNOWN. That pair sends nothing until a lookup by client id settles it. The same id is never
    resent.
  - A retry takes a new attempt number only after the previous attempt is established as terminal: DONE (filled, partly filled or
    refused) or UNSENT (proven never executable).
- **I7, caps.** An opening clip must keep the pair at or under `pair_cap_usdc`, every pair together at or under `total_cap_usdc`,
  the number of non-flat pairs at or under `max_pairs`, and HL `totalNtlPos / accountValue` at or under `lev_max_open`. All caps are
  bounded by the code's hard cap.

## 4. Ordering of one clip

1. **Pre-checks for an opening.** No HALT, FLATTEN or reduce-only mode. Targets known and fresh. Reconcile clean. Clock offset in bounds.
   FX valid. Both venues healthy. Both books fresh (receipt age at most `max_book_age_ms`). Spreads at most `max_spread_bp`, and
   `|basis|` at most `max_entry_abs_basis_bp` (carry PARAMS). Caps, leverage and Binance USDT all leave room.
2. **Size.** `min(clip_usdc, distance to target, cap room, USDT room, leverage room)`, then `depth_frac` of the depth inside each
   venue's slip band, floored to the coarse lot. It must reach `min_clip_usdc`.
3. **Lead = the less liquid leg.** That is the smaller ratio of depth inside the band to the clip size. A tie goes to HL: the slower
   venue goes first, so the hedge lands on the fast venue. Exception: a dust residual of at least one lot is carried in. Then the lead
   is the leg that shrinks it.
4. **Lead IOC at `lead_slip_bp`.** A zero fill ends the clip. Three in a row put the coin in a 60 s cooldown.
5. **Hedge IOC at `hedge_slip_bp`** for exactly the imbalance, floored to the hedge venue's step. A partial fill sends the remainder
   under the next attempt number. The window `max_legging_ms` runs from the lead intent's wall time.
6. **Past the window, after `max_hedge_attempts` refusals, or under HALT/FLATTEN: BROKEN, and unwind.** Reduce the excess leg at
   `unwind_slip_bp`: sell excess spot, or buy back excess perp reduce-only. If that venue cannot trade (stale book, down, under its
   minimum), the other venue neutralises the delta instead (`allow_neutralize`). Unwinds retry every pass and are never blocked.
7. **CLOSE clips use the same steps with both legs reducing.** Closing everything sells the spot floored to the Binance step. The
   sub-step dust stays and is reported.

The spot fee can be paid in the base asset (Binance charges a buy's commission in the asset bought unless BNB pays it). The executor
then hedges the **net** base received (`base_delta`). Any drift it leaves is repaired as a REPAIR clip. Recommendation: enable BNB fee
payment on the sub-account.

## 5. Failure modes

| Failure | What happens |
|---|---|
| **Legging:** lead filled, hedge refused or IOC empty | Hedge retried under new attempt ids until the legging window closes, then BROKEN and an unwind of the lead's fill. The imbalance never exceeds one clip (I1, I2) |
| Partial fill, either leg | The imbalance logic hedges exactly what filled. A partial lead is a smaller clip |
| **Crash after the intent, before the send** | Replay finds an intent with no outcome. Lookup: not found, then proven UNSENT once the venue's clock passes the expiry. A new attempt follows |
| **Crash after the send, before the answer was journaled** | Lookup by client id finds the fill. It is booked, never resent (test `test_crash_after_send_is_looked_up_not_resent`) |
| **Binance connection reset** (2 in 5 from the PC; servers should do better, but resets are assumed) | Any transport error on an order is UNKNOWN. Binance accepts a request only while `serverTime - timestamp <= recvWindow` (rest-api.md). So once `GET /api/v3/time` is past `timestamp + recvWindow + 1 s` and `GET /api/v3/order?origClientOrderId=` answers -2013, the order can never execute: UNSENT. Before that it stays UNKNOWN |
| Binance 5xx, -1007 | UNKNOWN ("execution status is UNKNOWN and could have been a success"), then the lookup above |
| Binance 429 / 418, -1003 / -1015 | Order: UNKNOWN and looked up. All requests stop until `Retry-After`. Openings stop at 80 % of any limit in the `X-MBX-USED-WEIGHT-*` / `X-MBX-ORDER-COUNT-*` headers; reductions may use up to 95 % |
| Binance -1013, -2010, -11xx, -1021, -1022 | Refused before the matching engine: DONE with 0 filled and the reason. -2014/-2015 (key) also marks the venue unhealthy |
| **HL timeout / lost answer** | The shared HL order path (`apex.desk.execution.send_batch`) signs every action with `expiresAfter`. It looks up by cloid (`orderStatus` plus `userFillsByTime`) and calls an order unsent only once HL's own clock is past the expiry. After a restart the same lookup runs, and the proof uses `intent wall + 15 s + 60 s offset cap + 3 s settle + 2 s` on HL's `clearinghouseState.time` |
| Disconnect of one venue mid-clip | The pair stays BROKEN and blocked until a lookup works. The other venue does nothing (I2). Openings stop on both |
| Stale book | No opening on that coin. A reduction refetches the book and goes only on a fresh one. Unwinds can fall back to the other venue (step 6) |
| Rejected order (balance, filter, margin) | DONE 0. Leads count towards the cooldown. Hedges count towards `max_hedge_attempts` |
| Clock skew | Binance offset beyond `max_clock_offset_ms`: no openings, and -1021 is a clean refusal. HL expiry proofs always read HL's clock, never ours |
| USDT/USDC FX stale, missing or jumping | No openings (fail closed). Valuation in the status file is marked stale |
| Torn journal line (power cut) | Skipped on read. A torn intent means the order was never sent, because the fsync precedes the send |
| **Reconcile mismatch** (foreign fill, manual trade, a fill the book missed) | Binance free + locked minus baseline, and HL `szi`, are compared with the book every `reconcile_every_s`. Any gap over one step (or dust) blocks openings for all pairs and is reported. FLATTEN sizes are bounded by both pictures. The executor never trades to "fix" a gap it cannot explain |
| Second executor on the same account | Refused at start by the state lock. A dedicated account is required: start refuses an HL account that already holds positions in the universe |

The **user-data stream** (WS API `userDataStream.subscribe.signature`; the REST `listenKey` endpoints were removed on 2026-02-20
according to the Binance changelog) is advisory only. Our own fills are taken from REST answers and lookups. A `executionReport` under a
client id not in the journal is a foreign order: openings stop and the owner is told.

## 6. Kill switches and caps

The switches live in the state folder `state/bn_hl_pair/<testnet|production>/`:

- `HALT`: no openings. An unhedged clip is unwound, not completed.
- `FLATTEN`: target 0 for every pair. Closing clips run one at a time, and the switch holds flat while the file exists.
- `REBASELINE`: the owner's answer to a reconcile mismatch. It is honoured only when nothing is pending and no clip is open. Whatever
  the venues hold beyond the book's own pair becomes the new baseline: foreign, never traded. The file is then removed. If the gap was
  a fill of ours that the book missed, re-baselining leaves that leg unmanaged, so read the journal first.

Caps live in `config.json` beside them (`clip_usdc`, `pair_cap_usdc`, `total_cap_usdc`, `max_pairs`):

- Testnet ceiling: `TESTNET_HARD_CAP_USDC = 20,000`.
- Production: each cap is also bounded by the owner's ARMED record and `PRODUCTION_HARD_CAP_USDC = 100,000`.

Lowering a cap below a held size makes the engine trim the pair (a reduction).

## 7. Targets

Targets come from the carry book's selection, never from a second copy of its rule.

- The executor reads `state/paper/carry_book/book_state.json` (`carry_forward_book.load_state`).
- For each `CC_BX` position: `status == "open"` gives the target `min(pair_cap_usdc, target_spot_usdc x scale)`; `"exiting"` gives 0;
  any other coin gives 0.
- A carry state older than `max_target_age_h` holds every pair: no clips, but unwinds of a broken pair still go.
- Testnet may use `--target COIN=USDC` instead, because the Binance spot testnet and HL testnet share few coins and their prices are
  unrelated. The testnet config therefore disables the basis check (`max_entry_abs_basis_bp = null`), and production refuses that.

The HL account is never topped up and nothing is transferred. Moving funds is the owner's action. Excess leverage is handled by trims.

## 8. Accounts and keys (docs/research/production/ARCHITECTURE.md section 5)

- **Binance:** a dedicated spot sub-account funded in USDT, with an Ed25519 key (`APEX_BN_ED25519_KEY_FILE`, a PEM path) or HMAC
  (`APEX_BN_API_SECRET`), and `APEX_BN_API_KEY`.
  - On testnet the names carry `TESTNET_` (`APEX_BN_TESTNET_API_KEY`, ...), so a testnet run can never pick up production keys.
  - Production start reads `GET /sapi/v1/account/apiRestrictions` and **refuses a key with `enableWithdrawals` true or without
    `ipRestrict`**.
- **HL:** a dedicated account. The executor must not share the mainnet pilot's account, whose foreign-fill check would halt on these
  fills, nor the testnet copy's account, whose start check refuses positions it does not own. The shared HL send path refuses
  `vaultAddress`, so the account is its own master address with its own agent wallet:
  - testnet: `APEX_PAIR_HL_TESTNET_ADDRESS`, `APEX_PAIR_HL_TESTNET_KEY`;
  - production: `APEX_PAIR_HL_ADDRESS`, `APEX_PAIR_HL_AGENT_KEY`.
- Keys are read from the environment at start and kept in memory only. They are never written, logged or put in an exception message.
  Every `*_PROXY` variable refuses start, and the HTTP session ignores the environment (`trust_env = False`), per ARCHITECTURE
  section 9.

## 9. Production: the owner's promotion (not done here)

Production is refused while `LIVE_ORDER_CAPABLE = False`. That flag is literally true of this build: no production host can be reached.

`gate.production_grant()` already checks everything else production needs, and the tests cover each refusal:

- `--production`;
- the production env keys;
- no proxy;
- `APEX_HOST_ID`;
- the owner's `state/bn_hl_pair/production/ARMED` record, with `by`, `at`, `host`, `cap_usdc` and `pair_cap_usdc`, no older than 7 days,
  and caps no higher than `PRODUCTION_HARD_CAP_USDC`;
- the Binance key-permission check.

Promotion is a Lane B change for the owner to approve. Recommended route: a `lane-b` PR that registers the runner as a live entry point
(`tests/test_live_reachability.py`), drops the `False` claim and flips the constant. Approve it after the testnet run below has
passed; AGENTS.md makes arming a real-money path the owner's call.

Testnet acceptance to read before promoting:

- at least 7 days;
- 0 invariant breaches in `status.json`;
- every BROKEN episode unwound within its window;
- reconcile clean;
- journal intents equal to outcomes plus pending, with no cloid seen twice.

## 10. Known limits

- The Binance spot testnet's books and the HL testnet's are thin and unrelated to mainnet, so testnet fills prove the order path,
  not the cost.
- HL fees are booked at 4.5 bp of notional (estimated). The reconcile does not yet read HL `userFills` fees.
- No USDC to USDT conversion orders: the Binance sub-account is funded in USDT.
- Hourly carry targets set the direction. The executor runs every `pass_interval_s` (20 s) to build or unwind in clips.
- One process per account. The state lock is local: two hosts on one account would not see each other's lock, and the single-writer
  rule (ARCHITECTURE section 7) applies.
