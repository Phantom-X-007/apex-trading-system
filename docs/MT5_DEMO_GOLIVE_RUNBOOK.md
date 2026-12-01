# MT5 demo go-live runbook (IC Markets DEMO only)

Scope: V1 ROC-reset, the S1-S3 session desk and `cfd_triple_swap`, on an **IC Markets MT5 demo account**. Owner decision 2026-11-28 (`docs/APEX_MASTER_STRATEGY.md`, section 14C decision 2): demo trading allowed, **live MT5 stays read-only**, and any live MT5 order needs a separate owner go.

This file holds **no credential, no login number and no server password**, and none may be added. Registrations: `docs/pending/roc_reset_v1.md`, `docs/pending/cfd_triple_swap_mt5_demo.md`.

## What exists and what does not

| Piece | State |
|---|---|
| `apex/mt5_demo_desk.py` | The demo gate, the three causal scorers, the local-data backtest, the order-instruction **record** builder, the snapshot. Paper/shadow only. No MetaTrader5, ccxt or network import. |
| `mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set` | The parameter sheet (36 keys). `tests/test_wave41b_mt5_demo_desk.py` fails if it drifts from the module. |
| `mt5/APEX_Demo_ROC_Session_TripleSwap.mq5` | **The Expert Advisor (Wave 42-D).** One executor for the preset: every one of the 36 preset keys is an `input` of the same name and default. **DEMO ONLY**, signal-only by default (`DryRunSignalJournalOnly=true`). `tests/test_wave42d_mt5_ea_parity.py` fails on any drift from the preset, the module or the tester config. |
| `mt5/tester/apex_demo_parity_week.ini` | The Strategy Tester config for the parity week (same keys as `mt5/tester/parity_week.ini`). |
| `GoldSAR.mq5` | A different, unrelated EA with different inputs. Never load this preset into it. |

The EA is the MQL5 twin of the Python module, not a copy of its numbers: it reproduces the module's rules in `double` precision (the module is exact `Decimal`). At every start it runs known-answer tables generated from the module (clock and daylight-time edges, the demo-gate verdicts on 33 server names, the client-id hash, lot sizing, the carry leg economics, V1 features and cell counts) and **refuses to start** (`SELFTEST_FAILED`) unless its own MQL5 code reproduces them. The same tables are re-derived from the Python module in `tests/test_wave42d_mt5_ea_parity.py`.

## Live MT5 is hard-blocked, in five places

1. `validate_mt5_demo_account()` in `apex/mt5_demo_desk.py` raises `Mt5LiveAccountBlockedError` unless the descriptor says DEMO three independent ways: `trade_mode` exactly `"DEMO"` (or the raw enum `0`, never a bool or float), `is_demo` exactly `True`, and an ASCII server name that contains `demo` and none of `live`, `real`, `contest`, `prod`. A missing field, a conflicting `is_live`/`is_real` flag, padding, control characters or look-alike letters all refuse. `APEX_MT5_ALLOW_LIVE` is **not read** by the desk.
2. `build_demo_order_instruction()` calls that gate first and also requires an IC Markets demo server, an open risk gate, lots on the lot step, a protective stop on the correct side and on the tick, and magic `22041`. It returns a data record with `transport: "NONE"`.
3. `apex/execution/brokers.py` `MT5Broker.open_block_reason()` refuses to open on a non-demo account. It carries an owner-only override (`APEX_MT5_ALLOW_LIVE=1`); do not set it for this desk.
4. The preset's `DemoOnlyGuard=true` and `LiveAccountHardBlock=true`: the EA refuses to start if either is false, and it has **no** `AllowLive` input or any other escape hatch.
5. The EA's own gate, `VerifyDemoOnlyAccount()`, in `OnInit`, on every tick and timer event, and twice inside the single function that can send an order (the second time immediately before `Buy`/`Sell`). It needs all of: `DemoOnlyGuard` and `LiveAccountHardBlock` true; `AccountInfoInteger(ACCOUNT_TRADE_MODE) == ACCOUNT_TRADE_MODE_DEMO` (`ACCOUNT_TRADE_MODE_REAL`, `ACCOUNT_TRADE_MODE_CONTEST` and anything else refuse); a server name that is plain ASCII, contains `demo` and none of `live`, `real`, `contest`, `prod`; and an IC Markets demo server name (`ICMarketsSC-Demo`, `ICMarketsEU-Demo02` and so on) whenever an order may be sent, or whenever `RequireICMarketsDemoServer` is true (the default). Any refusal logs a critical line, writes a `REFUSED_NOT_DEMO` journal record, calls `ExpertRemove()` and, in `OnInit`, returns `INIT_FAILED`. The tester gets no exemption.

A risk reduction (close, HALT, FLATTEN) is never blocked by the broker adapter, and the EA's closes never pass through the risk gate or the dry-run switch. The EA can only close positions carrying its own magic `22041` and its own `APEXD-` comment.

## Step by step

1. **Open the demo account (owner).** Create an IC Markets MT5 *demo* account in **USD**, on a **hedging** account type. Choose the server whose name contains `Demo`. Do not log this terminal into a live account.
2. **Keep the secret out of the repo.** Let the terminal store its own login, or use the OS secret store. Nothing goes into the repo, `.set`, `.env` or chat.
3. **Install MT5 and log in.** Confirm the account shows as Demo in the terminal (Toolbox, Trade tab / Account). Note the exact server string. Verify it in the terminal itself; do not assume it.
4. **Export the contract facts** for `US500 USTEC DE40 XAUUSD XAGUSD EURUSD USDJPY GBPUSD` and any carry symbols: contract size, tick size, volume min/step/max, `SYMBOL_SWAP_LONG/SHORT`, swap mode and per-side commission (the registration lists the units). Keep the file under `state/mt5_demo/` (git-ignored). Never type these from memory.
5. **Record the account observation.** Write `state/mt5_demo/account.json` with only `{"trade_mode": "DEMO", "is_demo": true, "server": "<server>"}`. No login, no balance.
6. **Take a snapshot and verify it.**
   ```
   python -m apex.mt5_demo_desk snapshot --state-dir state --out state/mt5_demo/snapshot.json
   python -m apex.mt5_demo_desk verify state/mt5_demo/snapshot.json
   ```
   Expect `account_gate.status = DEMO_VERIFIED` and `VERIFIED`. A live or ambiguous descriptor gives `BLOCKED_NOT_DEMO` with a reason code. Stop if you see that.
7. **Preset.** `mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set` is UTF-16 with a BOM, as the terminal writes sets. Values: `MaxRiskPerTradePct=0.50`, `MaxDailyLossPct=2.00`, `MaxDrawdownPct=8.00`, `MagicNumber=22041`, `LotStep=0.01`. It is loaded into `APEX_Demo_ROC_Session_TripleSwap.mq5` only (next section). The EA also has five EA-only inputs the preset does not carry, so their defaults apply: `RequireICMarketsDemoServer=true`, `DryRunSignalJournalOnly=true`, `CommissionUsdPerLotPerSide=3.50`, `SessionSideCostBp=10`, `SessionFinancingAnnualPct=5.5`. Replace the commission and cost figures with the demo account's own after step 4.
8. **Pre-flight before the first demo order** (all must hold):
   - snapshot verified and `DEMO_VERIFIED`; `state/mt5_demo/HALT` absent;
   - `evaluate_desk_risk_gate()` allows entries (loss under 2.00% of day-start equity, drawdown under 8.00% of peak);
   - the instruction record has a stop, lots on the contract's lot step, magic `22041` and a deterministic client id (`sha256(strategy|day|symbol|side)`), so a retry is the same id;
   - a quote older than 30 s, a rollover term older than 24 h, or a carry entry outside the 15-minute window is refused, not guessed.
9. **Forward collection.** Record every decision, fill, swap credit/debit and cost against the scorer's prediction. The bars are in the registrations: V1 development Sharpe above 0.75, holdout above 0.5, at least 100 trades, drawdown under 25%, positive at double cost and one session late, above the spell-matched control by 2 SD. S1/S2 positive after costs, one bar late and at double cost, above the 95th percentile of random controls. Carry: at least 100 fills, positive realised net on triple days against matched ordinary days, and positive at double cost.
10. **HALT.** Creating `state/mt5_demo/HALT` blocks new entries in the Python desk. The EA reads its own marker, `MQL5\Files\APEX_Demo_HALT.flag` (see the EA section). A daily loss of 2.00% or a drawdown of 8.00% blocks new entries too. Remove a HALT only after review.

## The EA: compile, test, attach

All paths below are relative to the terminal's data folder (File, Open Data Folder), written `<data>`. Never copy a login, a password or a journal into the repo.

**A. Compile in MetaEditor.**
1. Copy `mt5/APEX_Demo_ROC_Session_TripleSwap.mq5` to `<data>\MQL5\Experts\APEX_Demo\`.
2. Open it in MetaEditor and press **F7** (Compile). The Toolbox, Errors tab must read **0 errors, 0 warnings**. From a command line the same compile is
   `MetaEditor64.exe /compile:"<path>\APEX_Demo_ROC_Session_TripleSwap.mq5" /inc:"<data>\MQL5" /log:"<path>\compile.log"`.
3. The result is `APEX_Demo_ROC_Session_TripleSwap.ex5` next to the source. Do not edit the source on the terminal; change the repo file and recompile.

**B. Load the preset and check the switch.**
1. For the tester, copy `mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set` to `<data>\MQL5\Profiles\Tester\`. For a chart, open the EA's Inputs tab and press Load.
2. **Verify `DryRunSignalJournalOnly=true` first**, every time, in the Inputs tab. In this mode the EA computes every decision, runs every gate and sizing rule, writes one JSON line per event to `MQL5\Files\APEX_Demo_Signals.jsonl` and sends **nothing**. Order execution is a separate owner decision (section G).
3. Check `DemoOnlyGuard=true`, `LiveAccountHardBlock=true`, `MagicNumber=22041`. There is no `AllowLive` input; the EA refuses to start if any of the four protective switches (`DemoOnlyGuard`, `LiveAccountHardBlock`, `ProtectiveStopRequired`, `RiskReductionsNeverBlocked`) is false, if the magic differs, or if a risk limit is looser than 0.50% / 2.00% / 8.00%. Limits can be tightened, never loosened.

**C. Strategy Tester (`mt5/tester/apex_demo_parity_week.ini`).**
1. The terminal must be logged into an **IC Markets demo** account (an investor password is enough: the tester never trades on the account). On any other server the EA refuses, the tester included (see the abort drill).
2. Run `terminal64.exe /config:"<repo>\mt5\tester\apex_demo_parity_week.ini"`, or set the same values in the GUI (Ctrl+R): Expert `APEX_Demo\APEX_Demo_ROC_Session_TripleSwap.ex5`, `XAUUSD`, H1, **Model: Every tick based on real ticks** (`Model=4`), 2026.02.02 to 2026.02.07, USD, deposit 100000, the preset above. The week contains one Wednesday (2026-02-04, US standard time: rollover 22:00 UTC) so the carry window is exercised.
3. Output: the EA journal `APEX_Demo_Signals.jsonl` in the tester agent's `MQL5\Files` folder (`%APPDATA%\MetaQuotes\Tester\<id>\Agent-127.0.0.1-3000\MQL5\Files\`) and the tester report. With the preset's default `DryRunSignalJournalOnly=true` it contains decisions only. To also exercise orders in the simulator, set `DryRunSignalJournalOnly=false` in the Inputs tab of a GUI run; the account must still be an IC Markets demo.
4. If the tester stops with `cannot synchronize history`, the server has no history for one symbol: remove that symbol from `V1Symbols` or `SessionSymbols` for the tester run only (the preset in the repo stays as registered).
5. Expect journal lines of these kinds: `INIT_OK`, per symbol per D1 bar a V1 decision (`NO_ENTRY`/`ENTER_LONG` with `close roc peak ma rising atr k annual_vol` and the cells firing), `S1_LONG_OVERNIGHT`/`S1_FLAT` twice a day, `S3_WINDOW_SELECTED`/`S3_WINDOW_SKIPPED` per window, `NO_CANDIDATE` or `CANDIDATE_SELECTED` on the Wednesday with every evaluated leg's swap, costs and net, `ENTRY_REFUSED` with a reason code, and `WOULD_ENTER` with the full instruction (side, lots, entry reference, protective stop, magic `22041`, client id, comment `APEXD-<12 hex>-<tag>`, risk in USD at the stop).

**D. Attach to the demo terminal (signal-only first).**
1. Log the terminal into the IC Markets demo account. Open any chart (it is only the clock host; the EA reads every symbol itself). Add the symbols of `V1Symbols` and `SessionSymbols` to Market Watch.
2. Drag `APEX_Demo\APEX_Demo_ROC_Session_TripleSwap` onto the chart, load the preset, confirm `DryRunSignalJournalOnly=true`, and enable Algo Trading.
3. The Experts tab must show `APEX-DEMO-EA 22.10 started in DRY_RUN_SIGNAL_ONLY on a verified demo account.` and the chart comment shows the mode and the risk gate. `APEX_Demo_Signals.jsonl` starts to fill.
4. Let it run for at least several sessions, including one Wednesday, and review the journal against the Python desk (step 6) before section G. A carry `skipped` reason of `SWAP_MODE_UNSUPPORTED` means the symbol's swap mode is not one the EA models (points, deposit currency, USD margin or base currency, interest); it never guesses.

**E. Reading the safeguards.**
- **HALT:** create an empty file `MQL5\Files\APEX_Demo_HALT.flag`. New entries are blocked at once; closes still work. Delete it only after review.
- **Daily loss 2.00%:** latched until the next server day. **Drawdown 8.00% of peak equity:** latched until you clear the terminal global variable `APEXD22041_DD_LATCH` (Tools, Global Variables, F3) after review; the peak is `APEXD22041_PEAK`.
- **Sizing:** every order is sized so the loss at its protective stop is at most 0.50% of equity (98% of that budget, floored to the lot step, never rounded up; `BELOW_MIN_LOT` when even the minimum lot is too large, which is common for large contracts such as silver on a small account). Used plus proposed margin stays within 20% of equity.
- **Stops:** V1 uses the registered entry reference minus 3 x ATR20 rounded down to the tick. The session desk and carry have no registered stop distance in the Python module; the EA gives them a catastrophe stop of `V1AtrStopMult` x ATR20 (D1, rounded away from price) and `TripleSwapStopBp` of price respectively. An order without a valid stop is never sent.
- **Netting accounts** and non-USD accounts refuse every order (`ACCOUNT_NOT_HEDGING`, `ACCOUNT_CCY_NOT_USD`).

**F. Abort drill: confirm the live-account hard abort without a live account.** Never log a terminal into a live account to test this.
1. Attach the EA, with its defaults, to **any demo server that is not IC Markets** (for example MetaQuotes-Demo). Expect in the Experts tab `CRITICAL REFUSAL: SERVER_NOT_IC_MARKETS_DEMO`, `ExpertRemove() function called`, and the chart loses the EA (`INIT_FAILED`). A `REFUSED_NOT_DEMO` line appears in the journal.
2. Set `DemoOnlyGuard=false`: expect `DEMO_ONLY_GUARD_FALSE` and the same abort.
3. A real or contest account reports `ACCOUNT_TRADE_MODE_REAL` or `ACCOUNT_TRADE_MODE_CONTEST` and aborts the same way; `tests/test_wave42d_mt5_ea_parity.py` proves that branch statically and the start-up self-test proves the server-name half against the Python gate (33 names, with and without the IC Markets requirement). Do not try it on a real account.

**G. Turning on demo orders (owner decision).** Only after sections C and D have been reviewed: set `DryRunSignalJournalOnly=false`. The EA then needs an IC Markets demo server on every order, an enabled Algo Trading button, a hedging USD account and an open risk gate. Each order carries a protective stop, magic `22041`, the idempotent comment `APEXD-<12 hex>-<tag>` (tags `V1T V1N SS1 S2L S2S S3U S3L S3T TSW`) and is looked up in open positions and the last 3 days of deals before it is sent, so a restart never doubles an entry. Exits: V1 at each new D1 bar (below MA200, scaled ROC stop, 63 sessions, 3-ATR trail for the trail group); S1/S2 long at the next 09:30 New York open; S2 short at 16:00 New York; S3 at its window end; the carry 5 minutes after the 17:00 New York rollover. A closed market delays a close and is retried with back-off; the protective stop stays in place.

**H. Rollback.** Remove the EA from the chart (or press Algo Trading off). Create `MQL5\Files\APEX_Demo_HALT.flag`. Nothing else is installed; the journal is a plain text file.

## Rollover clock

`cfd_triple_swap` decides within 15 minutes **before** the 17:00 New York rollover on a Wednesday. That is **21:00 UTC in US daylight time and 22:00 UTC in standard time** (`wednesday_rollover_utc()`). On 2026-12-02 it is 22:00 UTC. The multiplier (0-7) and swap come from the terminal for that day; the scorer never assumes 3. The EA reads the multiplier as 3 only when the symbol's `SYMBOL_SWAP_ROLLOVER3DAYS` is Wednesday, otherwise 1 (not elevated, no candidate).

The EA needs no timezone table: the IC Markets server clock is New York + 7 h, so 17:00 New York is 00:00 server time, and the US daylight-time rule (second Sunday of March to first Sunday of November, 02:00) only converts to UTC for the journal, the London window (UK rule) and the Tokyo window (UTC+9). In a live terminal the EA also checks that the server clock is UTC+2 or UTC+3 as expected and refuses orders if it is not (`SERVER_CLOCK_MISMATCH`).

## Evidence at hand (2026-11-30, development window only)

Command: `python -m apex.mt5_demo_desk snapshot`. The local data is **ETF daily bars standing in for CFDs** (SPY, QQQ, GLD, SLV, FXE, 1/FXY), 2007-01-03 to 2018-12-31. Every row from 2019-01-01 is skipped unread. There is no local DE40, GBPUSD or US30 proxy.

- **V1:** 757 spells, blend Sharpe about -0.01 at the registered 10 bp a side and 10%/yr financing, against 0.75 required. Negative at double cost and one session late. **Dev bar failed.** Buy and hold of the same proxies is 0.44.
- **S1/S2:** an overnight long earns 2.7 bp (US500, GLD proxies) to 4.3 bp (QQQ) gross a night. Zero-net round-trip cost is only 0.9 to 2.5 bp after a 5.5% financing swap. S2 and always-long overnight lose at 10 bp a side. A causal S1 gate trades 117 nights and loses.
- **S3:** no Tokyo, London or US window clears t >= 2 and its own round-trip cost on the gold-hours stand-in. Raw gross per window-day: Tokyo +1.4 bp, London -0.2 bp, US -2.3 bp.
- **Triple swap:** not scoreable locally; swap terms and rollover quotes exist only in the terminal export. As an upper bound, a Wednesday-close-to-Thursday-open move has a 95th-percentile adverse size of 73 to 244 bp, so the registered 5 bp reserve does not cover an unhedged hold to the next cash open. Only the minutes-long rollover window can be priced, and that needs terminal data.

Nothing here is a promotion claim: `promotion_claim` is always `NONE`. Costs of 10 bp a side are the registered ETF stand-in; replace them with the demo account's own spread and commission after step 4.

## EA smoke evidence (2026-12-01, plumbing only, no alpha claim)

Strategy Tester runs of the compiled EA on this machine's MetaQuotes-Demo terminal (build 6230, 1-minute OHLC model, investor login, nothing real traded). This server is **not** IC Markets, so the runs below prove the MQL5 mechanics, not IC Markets symbol facts, swaps or costs.

- **Default inputs:** the EA refused with `SERVER_NOT_IC_MARKETS_DEMO`, called `ExpertRemove()` and the tester stopped on `INIT_FAILED`.
- **Signal-only, relaxed server check** (`RequireICMarketsDemoServer=false`, USDJPY removed because the server had no history for it), week 2026-02-02 to 02-07: start-up self-tests passed, 117 journal lines, no order, V1 features on seven symbols, S3 windows with prior-day statistics, S1/S2 decisions from the real M30 history, and a Wednesday carry evaluation at 16:59:54 New York with `rollover_utc` 22:00 (US standard time).
- **Order path** (a throw-away copy whose IC Markets name check was bypassed and, for the carry only, a synthetic +400 USD/lot swap on EURUSD long and GBPUSD short; tester only, the repo EA is unchanged), 2025-11-10 to 2026-02-07: 38 entries, every `retcode 10009`, each with its protective stop, the registered risk sizing and the idempotent comment; V1 trail and MA200 exits; the carry pair entered 15 minutes before and closed 5 minutes after each Wednesday rollover; a shut market (silver after 16:00 New York on that server) only delayed closes, which were retried with back-off. That run also exposed and fixed three defects (no market-open check, close retries every timer tick, V1 exits not retried).

Not shown: any IC Markets behaviour, real swap or commission values, hedge-pair fills at a real broker, a live account (by design), or any profit.

## Troubleshooting

- `BLOCKED_NOT_DEMO` / `MT5_SERVER_NOT_IC_MARKETS`: the server is not an IC Markets demo server. Log the terminal into the right demo account; do not edit the descriptor to pass.
- `NO_ACCOUNT_OBSERVATION`: step 5 not done. The desk issues no instruction without it.
- `verify` prints `REJECTED`: the file was edited or truncated. Rebuild it.
- EA `SERVER_NOT_IC_MARKETS_DEMO`, `ACCOUNT_TRADE_MODE_REAL`, `SERVER_NAME_HAS_LIVE` (and the other `SERVER_NAME_*` codes): the account is not an IC Markets demo account. Log in to the right one; do not rename or patch anything.
- EA `SELFTEST_FAILED`: the compiled code does not reproduce the Python known answers (a wrong build, a changed terminal rule, or an edited source). Do not run it; recompile from the repo file and, if it persists, report the line in the journal.
- Journal `ENTRY_REFUSED` reasons: `BELOW_MIN_LOT` (budget too small for the minimum lot), `NO_PROTECTIVE_STOP`, `STOP_INSIDE_STOPS_LEVEL`, `RISK_ABOVE_PER_TRADE_CAP`, `DAILY_LOSS_CAP`, `DRAWDOWN_CAP`, `HALT`, `MARGIN_ABOVE_20_PCT_OF_EQUITY`, `DUPLICATE_CLIENT_ID` (already sent), `ACCOUNT_NOT_HEDGING`, `ACCOUNT_CCY_NOT_USD`, `SPREAD_ABOVE_REGISTERED_SIDE_COST`. `ENTRY_WAITING` with `MARKET_CLOSED`, `NO_QUOTE` or `SYMBOL_NOT_TRADABLE` is transient.
- Rollback: delete `state/mt5_demo/account.json` and create `state/mt5_demo/HALT`; remove the EA from the chart and create `MQL5\Files\APEX_Demo_HALT.flag`. Nothing else is installed.
