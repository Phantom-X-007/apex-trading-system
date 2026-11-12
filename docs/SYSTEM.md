# APEX: the unified system (2026-11-04)

Current operational and rule-audit baseline: [2026-11-12 project audit](PROJECT_AUDIT_2026-11-12.md).
The plan and open items below describe the original 2026-11-04 snapshot; use the
current audit for task installation, active services, evidence gaps and build priorities.

Everything from the estate, in one system. See it all with `python -m apex.system`. The full part list and evidence live in `apex/registry.py`.

## How it fits together

```
Public market data (Hyperliquid)
   |-- Pods: xs_carry, xs_mom, ts_trend --> CIO (risk budgets) --> Constructor (one netted book) --> Risk Officer --> Executioner --> paper / Hyperliquid testnet
   |-- Shadow, no capital, scored forward: macro book on real perps, Throne strategies, owner's calls
   |-- Committee, no authority, scored forward: technical, positioning, macro and event analysts; bull and bear; coded consensus; daily memo
Registry: capital follows evidence. Operator controls and circuit breaker sit above the fund. Every cycle goes in a hash-chained trace.
```

The plan, research and test results are in `docs/FUND_PLAN.md`. Run one cycle with `python scripts/fund_tick.py`; see it with `python scripts/fund_status.py`.

## What came from where

| Source | What APEX uses |
|---|---|
| Throne OS | Single execution entry point, risk gate, decision traces, circuit breaker, regime detector, 7 strategies running in shadow |
| Unified platform | Operator controls and manual overrides, in `live/control.py` |
| PLUG X INTA | Market-making kill-switch design, in `micro/mm.py` |
| QUANT-DASH | VPIN and order-book features, in `micro/features.py` |
| crypto-bot LSTM, CNN, ML search | Tested as signals and as filters. Real but too small to pay costs |
| Gemini bot, polymarket-bot | The lesson on LLM signals. Grok gets a fair forward test on the same terms |
| INTAFACED agentic trading spec | The rule that models advise and deterministic code holds authority. Read only |
| Owner's trading method | Layering, ICT/SMC and the call logger, all tested or set up for scoring |

## What the evidence has taught the system

1. **Cost decides short-horizon trading.** A 13 bp round trip takes 0.13–0.25 R from a trade with a 50–100 bp stop. Every 1-minute and 15-minute system tested loses to this.
2. **Breadth and slow horizons are where edge has survived:** trend, carry and momentum across many markets, rebalanced daily or weekly.
3. **Combining does not rescue a signal that cannot pay its costs.** Cluster 32: agreement between strategies, APEX trend, two ML models and partial exits; 14 variants, none passes.
4. **More confirmation layers do not make an edge.** Throne's strategies have up to 8 layers each and still sit close to their random-direction control after costs.
5. **Layering into winners lowers Sharpe** against the same trades without layers.
6. **Venue decides whether an edge is real.** The ETF book's Sharpe falls from 1.00 on futures to 0.22 on CFDs.
7. **Edges decay.** Major-coin funding carry went from about +10 %/yr in 2024 to about 0 in 2026.
8. **Agents do not create edge by existing.** Published agent results are mostly short backtests that can leak what the model remembers, and live contests show LLMs over-trading into fees. Here they get narrow jobs and no authority.
9. **A venue can list the market and still not fit the book.** Cross-asset perps exist on Hyperliquid, but thinner breadth, no yield on cash and funding took the book from Sharpe 1.00 to 0.62 (cluster 33).
10. **Test exactly what runs.** Wall-clock reads and a reward:risk gate that blocks its own trades stayed hidden until the strategies were run bar by bar.

## Promotion rule

Shadow to funded needs a pre-registered forward result net of costs (shadow: 100+ trades, 8+ weeks, t >= 2.7), then the owner's decision, recorded in the registry. Paper to real money needs a book that passes the gates net of real venue costs, plus a new mainnet venue class, which does not exist today.

## Open

- Venues are Hyperliquid and OKX only (owner, 2026-11-04). OKX is not reachable from this connection: every okx.com host resolves to the Internet Positif filter, with a certificate for internetpositif.id. TLS checks stay on, so nothing here has tested or used OKX, and the fund runs on Hyperliquid data only.
- Paper run needs an always-on host: most hourly cycles have been missed.
- Hourly fund task not installed (`scripts/install_fund_task.ps1`). Until then the fund and its shadows only run by hand.
- Committee off until `APEX_COMMITTEE_PROVIDER` is set. No LLM call has been made for real: the Claude and Grok clients are tested against fakes only.
- Signed testnet orders have been sent hourly since 2026-11-09 (stack_max's testnet copy, demo money): slippage averages about 6 bp against 2 bp assumed on paper. Maker-first execution was replayed on the tape and loses to adverse selection (reports/maker_exec_251), so orders stay at the taker price.
- The testnet copy, the five-minute limit watch and the outcome trade feed are session loops. `scripts/keepalive.ps1` restarts any that stopped; `scripts/install_keepalive_task.ps1` (the owner runs it) makes that automatic at logon and every 15 minutes.
- The scored full_stack books count the weekend fade at full size; the order runners hold it at the stress-tested size (about a quarter). `python -m apex.hl_scoreboard` shows both, and the runner's figure is the one to quote.
- Untested: Throne on forex and gold, its smart exit manager, its LSTM and HFT strategies as wired there, MiroFish, Binance traditional-market perps, copying Hyperliquid wallets.
- 2026 one-minute holdout remains locked: nothing has passed development to earn it.
