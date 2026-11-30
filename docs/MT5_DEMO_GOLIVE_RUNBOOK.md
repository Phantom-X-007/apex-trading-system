# MT5 demo go-live runbook (IC Markets DEMO only)

Scope: V1 ROC-reset, the S1-S3 session desk and `cfd_triple_swap`, on an **IC Markets MT5 demo account**. Owner decision 2026-11-28 (`docs/APEX_MASTER_STRATEGY.md`, section 14C decision 2): demo trading allowed, **live MT5 stays read-only**, and any live MT5 order needs a separate owner go.

This file holds **no credential, no login number and no server password**, and none may be added. Registrations: `docs/pending/roc_reset_v1.md`, `docs/pending/cfd_triple_swap_mt5_demo.md`.

## What exists and what does not

| Piece | State |
|---|---|
| `apex/mt5_demo_desk.py` | The demo gate, the three causal scorers, the local-data backtest, the order-instruction **record** builder, the snapshot. Paper/shadow only. No MetaTrader5, ccxt or network import. |
| `mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set` | The parameter sheet. `tests/test_wave41b_mt5_demo_desk.py` fails if it drifts from the module. |
| An EA or runner that sends orders | **Does not exist.** Nothing in this repo reads the preset or sends an order from these scorers. `GoldSAR.mq5` has different inputs, so loading this preset into it maps nothing. Wiring a demo executor is a separate, owner-approved task. |

## Live MT5 is hard-blocked, in four places

1. `validate_mt5_demo_account()` in `apex/mt5_demo_desk.py` raises `Mt5LiveAccountBlockedError` unless the descriptor says DEMO three independent ways: `trade_mode` exactly `"DEMO"` (or the raw enum `0`, never a bool or float), `is_demo` exactly `True`, and an ASCII server name that contains `demo` and none of `live`, `real`, `contest`, `prod`. A missing field, a conflicting `is_live`/`is_real` flag, padding, control characters or look-alike letters all refuse. `APEX_MT5_ALLOW_LIVE` is **not read** by the desk.
2. `build_demo_order_instruction()` calls that gate first and also requires an IC Markets demo server, an open risk gate, lots on the lot step, a protective stop on the correct side and on the tick, and magic `22041`. It returns a data record with `transport: "NONE"`.
3. `apex/execution/brokers.py` `MT5Broker.open_block_reason()` refuses to open on a non-demo account. It carries an owner-only override (`APEX_MT5_ALLOW_LIVE=1`); do not set it for this desk.
4. The preset's `DemoOnlyGuard=true` and `LiveAccountHardBlock=true` (an executor that consumes it must honour them).

A risk reduction (close, move a stop, HALT, FLATTEN) is never blocked by the broker adapter. This desk cannot hold a position, so it never has one to reduce.

## Step by step

1. **Open the demo account (owner).** Create an IC Markets MT5 *demo* account in USD. Choose the server whose name contains `Demo`. Do not log this terminal into a live account.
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
7. **Preset.** `mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set` is UTF-16 with a BOM, as the terminal writes sets. Load it only into an executor that declares these inputs (none yet). Values: `MaxRiskPerTradePct=0.50`, `MaxDailyLossPct=2.00`, `MaxDrawdownPct=8.00`, `MagicNumber=22041`, `LotStep=0.01`.
8. **Pre-flight before the first demo order** (all must hold):
   - snapshot verified and `DEMO_VERIFIED`; `state/mt5_demo/HALT` absent;
   - `evaluate_desk_risk_gate()` allows entries (loss under 2.00% of day-start equity, drawdown under 8.00% of peak);
   - the instruction record has a stop, lots on the contract's lot step, magic `22041` and a deterministic client id (`sha256(strategy|day|symbol|side)`), so a retry is the same id;
   - a quote older than 30 s, a rollover term older than 24 h, or a carry entry outside the 15-minute window is refused, not guessed.
9. **Forward collection.** Record every decision, fill, swap credit/debit and cost against the scorer's prediction. The bars are in the registrations: V1 development Sharpe above 0.75, holdout above 0.5, at least 100 trades, drawdown under 25%, positive at double cost and one session late, above the spell-matched control by 2 SD. S1/S2 positive after costs, one bar late and at double cost, above the 95th percentile of random controls. Carry: at least 100 fills, positive realised net on triple days against matched ordinary days, and positive at double cost.
10. **HALT.** Creating `state/mt5_demo/HALT` blocks new entries. A daily loss of 2.00% or a drawdown of 8.00% blocks them too. Remove HALT only after review.

## Rollover clock

`cfd_triple_swap` decides within 15 minutes **before** the 17:00 New York rollover on a Wednesday. That is **21:00 UTC in US daylight time and 22:00 UTC in standard time** (`wednesday_rollover_utc()`). On 2026-12-02 it is 22:00 UTC. The multiplier (0-7) and swap come from the terminal for that day; the scorer never assumes 3.

## Evidence at hand (2026-11-30, development window only)

Command: `python -m apex.mt5_demo_desk snapshot`. The local data is **ETF daily bars standing in for CFDs** (SPY, QQQ, GLD, SLV, FXE, 1/FXY), 2007-01-03 to 2018-12-31. Every row from 2019-01-01 is skipped unread. There is no local DE40, GBPUSD or US30 proxy.

- **V1:** 757 spells, blend Sharpe about -0.01 at the registered 10 bp a side and 10%/yr financing, against 0.75 required. Negative at double cost and one session late. **Dev bar failed.** Buy and hold of the same proxies is 0.44.
- **S1/S2:** an overnight long earns 2.7 bp (US500, GLD proxies) to 4.3 bp (QQQ) gross a night. Zero-net round-trip cost is only 0.9 to 2.5 bp after a 5.5% financing swap. S2 and always-long overnight lose at 10 bp a side. A causal S1 gate trades 117 nights and loses.
- **S3:** no Tokyo, London or US window clears t >= 2 and its own round-trip cost on the gold-hours stand-in. Raw gross per window-day: Tokyo +1.4 bp, London -0.2 bp, US -2.3 bp.
- **Triple swap:** not scoreable locally; swap terms and rollover quotes exist only in the terminal export. As an upper bound, a Wednesday-close-to-Thursday-open move has a 95th-percentile adverse size of 73 to 244 bp, so the registered 5 bp reserve does not cover an unhedged hold to the next cash open. Only the minutes-long rollover window can be priced, and that needs terminal data.

Nothing here is a promotion claim: `promotion_claim` is always `NONE`. Costs of 10 bp a side are the registered ETF stand-in; replace them with the demo account's own spread and commission after step 4.

## Troubleshooting

- `BLOCKED_NOT_DEMO` / `MT5_SERVER_NOT_IC_MARKETS`: the server is not an IC Markets demo server. Log the terminal into the right demo account; do not edit the descriptor to pass.
- `NO_ACCOUNT_OBSERVATION`: step 5 not done. The desk issues no instruction without it.
- `verify` prints `REJECTED`: the file was edited or truncated. Rebuild it.
- Rollback: delete `state/mt5_demo/account.json` and create `state/mt5_demo/HALT`. Nothing else is installed.
