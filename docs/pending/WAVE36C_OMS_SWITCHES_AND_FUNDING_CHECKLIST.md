# Wave 36-C: pre-funding gate and the 21-switch audit (pending owner review)

**Status:** pending recommendation, not a registration and not an approval. `docs/HL_EDGE.md`, `apex/trials.py`, `apex/live/oms_switches.py`, every other `apex/live/*` file and `docs/AGENT_HANDOFF.md` were left untouched. Nothing here places an order, arms mainnet, moves money or changes a switch. Every change below that touches a switch is a Lane B PR the owner approves.

- **Engine:** `apex/live_funding_readiness_verifier.py` (schema `apex.live_funding_readiness.v1`, `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE = False`). Tests: `tests/test_wave36c_live_funding_readiness_verifier.py`.
- **How it reads the switches:** `ast.parse` on the source text of `apex/live/oms_switches.py`. It never imports `apex.live`, so `tests/test_live_reachability.py` stays clean.
- **Run it:** `python -m apex.live_funding_readiness_verifier --run-security-audit` (add `--state-dir <state>` on the owner host, `--json` for the sealed snapshot, `--oms-table` for the table below). Exit code 0 only when the $10k to $30k gate is ready for owner review; 2 otherwise.

## 1. Bottom line

**13 Tier 1, 4 Tier 2, 4 Keep OFF.** All 21 switches are OFF today (`0/21`), so nothing below is enabled yet.

| Stage | What it is | Verdict the gate can give today | Why |
|---|---|---|---|
| 1 | Zero-collateral atomic, gas only | **Can go to the owner first.** Needs a clean 7/7 security audit and the operational isolation facts. | It moves no Hyperliquid account funds, so the stale dry run, the OMS switches and the testnet loops do not gate it. Per-module evidence (private RPC, gas reserve, executor seal, disarmed soak) still comes from `apex.zero_collateral_golive_readiness` (Wave 35-F). |
| 2 | Delta-neutral yield, $10k to $30k | **`RESEARCH_ONLY_NOT_LAUNCHABLE`.** | Per the AGENTS.md money-path map, the cross-venue, T-bill, sUSDe and Pendle rails are `PAPER_SHADOW_ONLY`. The only live-capable neutral piece, the HYPE spot-and-short sleeve in `mainnet.py`, needs `MAINNET_SPOT_HEDGE` (not in `oms_switches.py`, so off) plus a `hedge_share`. |
| 3 | Funded Hyperliquid core, $10k to $30k | **`BLOCKED_BY_FAILED_CHECK`** once evidence is on hand. | The dry run (`state/mainnet/dry_run.json`) is reported 68+ hours old and previously failed; 24 hours or less and `ok = true` is required. Also: Tier 1 and Tier 2 are 0/17 ON, and explicit owner arming at the exact cap is outstanding. |

The gate never says "go". The best verdict is `READY_FOR_OWNER_REVIEW`, and the report carries `authorizes_capital = false`.

## 2. Funding sequence, with the gate check behind each step

1. **Before any money (no wallet funded).** Run the gate with `--run-security-audit`. Needs C02 (7/7 PASS, 0 violations) and C01 (16 core files present and parseable; record the printed `core_manifest_sha256` and pin it with `expected_core_manifest_sha256` so later drift fails C01).
2. **Stage 1, gas only.** Provision gas-only wallets and private RPCs on their own hosts. The gate needs C05 (APEX never pays a builder fee, reads no customer orders, shares no keys, host or state directory). The owner approves each module and its gas budget; failed transactions can still burn gas, so the gas reserve is the worst case.
3. **Before the first funded Hyperliquid dollar (Stage 3, first dollar).** C03 (`state/mainnet/ARMED` absent), C04 (APEX unified-mode account and Intafaced standard-mode builder address are different), C06 (stack_testnet, fast_watch, quiet_alert, twin_exec fresh and healthy; twin book matches the venue), C07 (dry run 24 hours or less, `ok`, not preview, at least one order, zero failed, zero held back, cap matches config), C08 (`cap_usd` at most 30,000; `max_dd` at most 10 %; `max_day` at most 3 %; `exch_stops` on; `NET_XYZ_CAP` 0.10; weekend fade default Step 1 = 25 % of scored size), C09 (the file still holds exactly the 21 switches, no runtime import) and C10 (**all 13 Tier 1 ON**).
4. **Staged deposits.** `TRANSFER_ADJUST` must already be ON before the first deposit step, or every deposit and withdrawal moves the risk baseline wrongly. A `cap_usd` change disarms the loop (`GROUND_TRUTH` section 4), so each cap step is a fresh owner arming at the new figure.
5. **The $10k to $30k step (Stage 3, scale).** Everything above plus C11 (**all 4 Tier 2 ON**). If the plan skips a small first step and arms at $10k or more straight away, Tier 1 and Tier 2 are both needed at first arm; the report shows both gates (`first_funded_dollar_verdict` and `funded_stage_3_10k_30k_verdict`).
6. **Stage 2.** Not launchable; needs a Lane B live execution path, compliant venue accounts and owner and counsel decisions first.

## 3. The 21 switches (generated from the verifier's catalog)

Scope says where the switch has effect. "Runbook sign-off" is the column in `docs/TUESDAY_GO_LIVE_RUNBOOK.md` section 2.1. "Drill" is the go-live drill that fails if the switch stays off.

| # | Switch | Recommendation | Scope | Guards against | Friction if ON | Level | Drill | Runbook sign-off |
|---|---|---|---|---|---|---|---|---|
| 1 | `FRESH_MID` | Tier 1: ON before the first funded dollar | MAINNET | Orders priced from an allMids read about 2 minutes old in a long pass; a close can miss its fill band after a fall of more than 0.5 percent. | One extra allMids read (weight 2 of 1,200 a minute) every 2 to 8 orders. If no new price can be read an opening is skipped and retried next pass, never a loss; a close keeps the old price as today. | LOW | DR6 | ON |
| 2 | `EXIT_BAND` | Tier 1: ON before the first funded dollar | MAINNET | A drawdown flatten or operator FLATTEN that fills nothing when market makers pull quotes past 50 bp. | Only a flatten's reduce-only closes widen, 0.5 then 2 then 5 percent, one step per 15 minutes in which under half of the open gross closed. Up to 5 percent slippage on that notional is the price of getting flat. Openings and every other reduction keep the 0.5 percent band. | LOW | DR6 | ON |
| 3 | `FUNDING_STOP_BY_LEVERAGE` | Tier 1: ON before the first funded dollar | MAINNET_AND_TESTNET | Funding bleed at 3x to 5x carry: the 1x funding stop drains k times the equity at k times carry (about 5 percent a day at 5x with no stop firing). | The stop threshold is divided by the pass's carry multiplier (never below 1x), so every covered leg, unlevered ones included, stops earlier than in the 1x backtest. Expect more funding-stop exits in noisy funding weeks; watch the stop-out count for the first two weeks. | MEDIUM | DR7 | ON |
| 4 | `TRANSFER_ADJUST` | Tier 1: ON before the first funded dollar | MAINNET | A withdrawal read as a trading loss (a 3 percent withdrawal flattens the book) and a deposit masking a real loss. | One extra ledger read per pass; a sticky trip is never cleared. It must be ON before the first deposit step of a staged funding plan, or each step moves the risk baseline the wrong way. | LOW | DR3, DR4 | ON |
| 5 | `FOREIGN_WATERMARK` | Tier 1: ON before the first funded dollar | MAINNET | Foreign fills unseen after a PC outage longer than the 6 hour look-back, and a read error silently treated as no fills. | Fails closed: when fills are unreadable the pass holds (limits only, no new openings). Applies the measured PC clock skew, so clock sync must be healthy or the watermark is wrong. | LOW | DR5 | ON |
| 6 | `MARGIN_INCLUDE_ORDER` | Tier 1: ON before the first funded dollar | MAINNET_AND_TESTNET | The margin ceiling checked before adding the order's own margin, so the last order of a pass can breach the 80 percent ceiling. | An opening whose own margin would pass the ceiling is skipped as a margin skip and retried at the next full pass; a book built right up to the ceiling may leave its last order unsent. Reductions are never blocked. | LOW | n/a | owner call |
| 7 | `SUBMIN_VENUE_SKIP` | Tier 1: ON before the first funded dollar | MAINNET | A sub-$10 opening after venue rounding counted as a failed order, which fails dry runs and readiness at small caps. | None on capital: that order was never sendable. It removes false failure counts, which matters for any small staged pilot. | NONE | n/a | owner call |
| 8 | `FOREIGN_HALT_REDUCE` | Tier 1: ON before the first funded dollar | MAINNET | Two armed machines running the same pass and HALT then freezing the book doubled. | Runs an only-reduce pass after a foreign-fill HALT: reductions only, it never opens. It cannot fire with one armed host. | NONE | DR5 | ON |
| 9 | `STAGGER_FULL_PASS` | Keep OFF | MULTI_HOST | Two armed hosts running their hourly full pass in the same minute. | Delays this host's hourly pass by a deterministic 0 to 19 minutes after the :25 start, so targets act on older prices than the registered timing, with no benefit while one host is armed. Use it only while two armed hosts must coexist; the better fix is to disarm one first. | MEDIUM | n/a | owner call |
| 10 | `OWNED_RETRY` | Keep OFF | TESTNET_ONLY | Late-listed testnet fills making save_owned refuse and mark a pass unsnapshotted. | Testnet only: zero mainnet capital effect. ON adds up to three 2 second waits on a mismatched pass. Changing it needs a restart of the active testnet twin, so do it only at a planned restart or the 24 hour soak clock resets. | LOW | n/a | testnet only |
| 11 | `PRUNE_ACCOUNTED_FILLS` | Keep OFF | TESTNET_ONLY | owned.json on the testnet copy growing past 5,000 fill ids. | Testnet housekeeping: zero mainnet capital effect. It changes the testnet state file's contents, so leave it OFF until a planned testnet restart. | LOW | n/a | owner call |
| 12 | `TESTNET_HALT_PER_ORDER` | Keep OFF | TESTNET_ONLY | The testnet copy not checking HALT before each opening order, as mainnet does. | Testnet only: zero mainnet capital effect. It closes a testnet-to-mainnet parity gap that this gate reports; there is no capital reason to hurry, so take it at the next planned testnet restart. | LOW | n/a | testnet only |
| 13 | `CYCLE_ID_SUFFIX` | Tier 2: ON before the 10k to 30k step | MAINNET | A second intended pass in the same UTC hour (late start, partial retry, handoff, readmit) reusing the hour's cycle id and client order ids, so the venue drops the repeats and the book stalls short of target. | Changes how client order ids are formed. The failure it fixes is a missed order (the safe side); a mistake in it could double-send (the risk side). Prove no duplicate cloid across a testnet soak, then turn it ON before the $10k to $30k step. | MEDIUM | n/a | owner call |
| 14 | `TURNOVER_ALLOW_EXITS` | Tier 1: ON before the first funded dollar | MAINNET_AND_TESTNET | A turnover hold blocking due exits such as the weekend fade exit and the funding stop. | Only lets due exits through on a non-paused hold and keeps the hold reason. It never opens anything. | NONE | n/a | owner call |
| 15 | `FLATTEN_WITHOUT_HYPE` | Tier 1: ON before the first funded dollar | MAINNET | FLATTEN or an unhedged halt blocked with no HYPE price when HYPE is missing from the mid feed. | None: it only matters for a book that holds no spot HYPE. | NONE | DR6 | ON |
| 16 | `BAK_TRIP_STICKY` | Tier 1: ON before the first funded dollar | MAINNET_AND_TESTNET | A trip written to risk.json.bak but not yet to risk.json (crash or locked replace) read as untripped. | Fails toward flat, never toward open. After a trip the reset must leave risk.json.bak untripped as well, or a hand-edited risk.json alone can still read as tripped. | LOW | DR3 | ON |
| 17 | `DAY_STOP_ACROSS_GAP` | Tier 1: ON before the first funded dollar | MAINNET_AND_TESTNET | A loss taken while the PC is off (about 13:00 to 01:30 UTC most nights) never judged against the 3 percent day stop; 6 percent in 12.5 hours did not trip. | More trips after PC-off nights: a 3 percent loss spread over a gap now flattens and holds flat until the owner resets, the same limit that already applies inside an uninterrupted day. An always-on host removes most of it. Needs TRANSFER_ADJUST ON, or a withdrawal made during the gap trips the book. | MEDIUM | DR3 | ON |
| 18 | `CARRY_NET_CAPS` | Tier 2: ON before the 10k to 30k step | MAINNET_AND_TESTNET | Carry net dollar and net alt exposure left uncapped (net -0.56 at 5x). | Changes target weights: clamps carry net dollar and net alts to 0.25 each before the margin fit, so the carry sleeve holds less than the registered uncapped book and its return can fall. Compare held weights and P&L on the testnet twin first, then turn it ON before the $10k to $30k step. | MEDIUM | DR7 | ON |
| 19 | `STEPPED_REENTRY` | Tier 2: ON before the 10k to 30k step | MAINNET_AND_TESTNET | A flat book held flat indefinitely under the turnover cap after a flatten or cold start. | Scales the first move to 95 percent of the turnover cap, so a re-entry takes several passes and exposure lags the signal after a flatten. It only shrinks moves; it never adds exposure beyond the targets. | MEDIUM | n/a | owner call |
| 20 | `CANONICAL_SPOT_ONLY` | Tier 2: ON before the 10k to 30k step | MAINNET_AND_TESTNET | A non-canonical or depegged spot pair picked as the spot leg (XMR1 fell 99.86 percent on 2026-11-20). | Changes the spot-perp data universe: non-canonical pairs and pairs beyond 5 percent spot-perp basis are dropped, so a legitimate high-volume non-canonical pair is lost. Compare the filtered pair list with the unfiltered one for a week, then turn it ON before the $10k to $30k step. | LOW | DR7 | ON |
| 21 | `PARTIAL_ACCOUNT_READ` | Tier 1: ON before the first funded dollar | MAINNET | One failed side read (approved agents, builder dex, spot outside a unified account) blocking the owner's FLATTEN, leaving a 20 percent fall untripped. | While a side read fails the pass holds (limits only, nothing opens) and the owner is told; builder-dex positions are closed at the next pass that reads them. Fails toward not opening. | LOW | DR6 | ON |

## 4. The rule behind the tiers

- **Tier 1: ON before the first funded dollar.** The switch can only reduce, block, skip, reorder an exit or fix accounting; it never changes the registered signal or the target weights; it has effect on mainnet; and the drills that gate Track 2 (DR3 to DR6) need it. Turning these on at tiny size exercises the exact code path the $30,000 book will run, while a bug is cheap.
- **Tier 2: ON before the $10k to $30k step.** The switch changes what the book wants to hold, how fast it re-enters, which spot pairs feed the targets, or how client order ids are formed. Each is safe-side in intent, but each departs from the registered research book or from today's idempotency semantics, so the owner sees a measured week of its effect on the testnet twin first.
- **Keep OFF.** Testnet-only switches have zero mainnet capital effect and changing them restarts an active testnet runner, which resets the 24 hour soak clock. `STAGGER_FULL_PASS` only helps when two armed hosts coexist and otherwise delays the pass by up to 19 minutes.

### Where this differs from the runbook's sign-off column

| Switch | Runbook | This wave | Reason |
|---|---|---|---|
| `CARRY_NET_CAPS` | ON | Tier 2 | Clamps carry net dollar and alts to 0.25: changes target weights, so the carry sleeve is smaller than the registered book. Still required by DR7 before the $30k pilot. |
| `CANONICAL_SPOT_ONLY` | ON | Tier 2 | Changes the spot-perp data universe. Still required by DR7 before the $30k pilot. |
| `MARGIN_INCLUDE_ORDER` | owner call | Tier 1 | Only refuses an opening that would breach the 80 % ceiling; reductions are never blocked. |
| `SUBMIN_VENUE_SKIP` | owner call | Tier 1 | Stops a sub-$10 rounded opening counting as a failed order, which would fail dry runs at small caps. |
| `TURNOVER_ALLOW_EXITS` | owner call | Tier 1 | A turnover hold must not block the weekend fade exit or the funding stop. Exits only. |
| `CYCLE_ID_SUFFIX` | owner call | Tier 2 | Changes cloid formation. The failure it fixes is a missed order; its own failure mode would be a double send, so prove no duplicate cloid first. |
| `STEPPED_REENTRY` | owner call | Tier 2 | Slows re-entry after a flatten; exposure lags the signal. |
| `STAGGER_FULL_PASS`, `PRUNE_ACCOUNTED_FILLS` | owner call | Keep OFF | No benefit with one armed host; housekeeping that touches a testnet state file. |
| `OWNED_RETRY`, `TESTNET_HALT_PER_ORDER` | testnet only | Keep OFF | Unchanged in meaning: no mainnet capital effect. |

If the owner prefers `CARRY_NET_CAPS` and `CANONICAL_SPOT_ONLY` ON from day one, that is also the safe side. It means the carry book differs from the registered one from the first dollar.

## 5. Friction watchlist (self-sabotage and extraction cost)

No switch weakens a Hard Line: Tier 1 only reduces, skips, accounts or lets an exit through, and Tier 2 only moves the book toward less exposure. The cost is lost edge, not added risk. Six switches carry a `MEDIUM` friction rating; watch these after turning each ON:

| Switch | What to watch |
|---|---|
| `FUNDING_STOP_BY_LEVERAGE` | Funding-stop exits per week against the weeks before; the stop fires 3x earlier at 3x carry, including on unlevered legs. |
| `DAY_STOP_ACROSS_GAP` | Trips after PC-off nights. Each trip holds flat until the owner resets. An always-on host removes most of this. Needs `TRANSFER_ADJUST`. |
| `CYCLE_ID_SUFFIX` | Zero duplicate cloids across a testnet soak; count of suffixed (`-2`, `-3`) cycles. |
| `CARRY_NET_CAPS` | Held carry weights and P&L on the twin with the cap against without it. |
| `STEPPED_REENTRY` | Passes needed to reach target after a flatten. |
| `STAGGER_FULL_PASS` | Not applicable while one host is armed (kept OFF). |

Two reset notes: after a trip, reset `risk.json.bak` as well as `risk.json` (`BAK_TRIP_STICKY` can read a stale tripped backup as tripped), and put every withdrawal behind `TRANSFER_ADJUST` before it happens.

## 6. What the gate checks

| Id | Check | Statuses it can return |
|---|---|---|
| C01 | 16 Lane B core files present, parseable, fingerprinted (`core_manifest_sha256`, line-ending neutral; optional pin) | PASS, FAIL |
| C02 | Security audit result has exactly 7 checks, all PASS, 0 violations | PASS, FAIL, UNVERIFIED |
| C03 | `state/mainnet/ARMED` absent (stat only; the file is never opened) | PASS, FAIL, UNVERIFIED |
| C04 | Unified APEX account, standard-mode builder address, addresses differ (compared in memory, never printed) | PASS, FAIL, UNVERIFIED |
| C05 | No builder fee on APEX (`CCXT_QUIET` read from source), no customer-order reads, no shared keys, host or state | PASS, FAIL, UNVERIFIED |
| C06 | Four testnet loops fresh and healthy; twin book matches venue; HALT-per-order parity gap reported | PASS, FAIL, UNVERIFIED |
| C07 | Dry run 24 hours or less, `ok`, not preview, orders at least 1, failed 0, held back 0, cap matches | PASS, FAIL, UNVERIFIED |
| C08 | `cap_usd` at most 30,000, `max_dd`, `max_day`, `exch_stops`, `NET_XYZ_CAP`, fade Step 1, `MAX_GROSS`, `MAX_COIN` | PASS, FAIL, UNVERIFIED, OWNER_ACTION |
| C09 | Exactly the 21 catalogued switches as boolean literals; no runtime import; `DAY_STOP_ACROSS_GAP` only with `TRANSFER_ADJUST` | PASS, FAIL |
| C10 | All 13 Tier 1 ON; no Keep OFF switch ON | PASS, OWNER_ACTION, UNVERIFIED |
| C11 | All 4 Tier 2 ON | PASS, OWNER_ACTION, UNVERIFIED |

Precedence: FAIL, then UNVERIFIED, then OWNER_ACTION, then PASS. A stage is `READY_FOR_OWNER_REVIEW` only when every required check passes. All output text comes from the verifier's catalog; telemetry contributes typed values only, and addresses, URLs and host paths are redacted as a second line of defence. Freshness windows for the loops are this gate's policy (stack_testnet 2 h, twin_exec 2 h, fast_watch 30 min, quiet_alert 15 min), not the loops' own cadence.

## 7. Measured here (read-only, this worktree)

Run from the worktree with `--run-security-audit`. This worktree has no `state/` directory, so every runtime check reads `UNVERIFIED`, which is the honest answer, not a pass.

| Check | Result | Note |
|---|---|---|
| C01 core files | PASS | 16 of 16 present and parse; manifest `64bed5532577565061106cf5931a1fd00955ea3fcfcd6b04f4dc25f50794b3ab` at commit `623d4adf`, not pinned yet |
| C02 security audit | PASS | the repository's own audit: 7 of 7 checks, 0 violations |
| C03 to C08 runtime checks | UNVERIFIED | no state directory, config, dry run or loop status on this host. C08's source constants did read correctly: `NET_XYZ_CAP` 0.10, fade Step 1 = 25 %, `MAX_GROSS` 2.0, `MAX_COIN` 0.05 |
| C09 switch structure | PASS | exactly 21 boolean switches, no runtime import, no unclassified switch |
| C10 Tier 1 | OWNER_ACTION | 0 of 13 ON |
| C11 Tier 2 | OWNER_ACTION | 0 of 4 ON |

The 68+ hour stale, previously failed dry run is **reported by the owner's task brief and was not measured here**. On the owner host, run the gate with `--state-dir` to get the measured age and reason codes (`DRY_RUN_STALE`, `DRY_RUN_NOT_OK`, ...).

## 8. Not verified by this wave

- Hyperliquid account modes, balances, approved agents, RPC reachability and gas balances. The gate takes the owner's sanitized facts for C04 and C05; it makes no network call.
- The OMS behavior itself. The tiers rest on the comments in `oms_switches.py` and the consumers' code paths read in `mainnet.py`, `hl_core_exec.py`, `stack_exec.py` and `stack_testnet.py`. The existing suites (`tests/test_oms_*.py`, `tests/test_dst_reconcile_fixes.py`, `tests/test_risk_guardrails.py`) were not re-run for this wave.
- Per-module Stage 1 launch evidence; `apex.zero_collateral_golive_readiness` owns it.

## 9. Owner decisions this leaves open

1. Approve or amend the 13 / 4 / 4 split. Enabling Tier 1 is one dedicated Lane B PR (`lane-b` label, under 300 lines, green `Fast Gate`, at most one external review); Tier 2 is a second.
2. Run a fresh dry run on the owner host at the intended cap, with approved shares, then re-run this gate with `--state-dir`.
3. Provide the sanitized isolation facts (account modes, distinct addresses, no customer-order reads, no shared keys, host or state) for C04 and C05.
4. Explicit arming at the exact cap, which this gate never does.
