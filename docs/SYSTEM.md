# APEX: the unified system (2026-11-04)

Everything from the estate, in one system. See it all with `python -m apex.system`. The full part list and evidence live in `apex/registry.py`.

## How it fits together

```
Public market data (Hyperliquid)
   |-- Strategist: crypto book holdings -------------> Risk Officer --> Executioner --> paper / Hyperliquid testnet
   |-- Shadow book: every Throne strategy, no capital, scored forward
   |-- Analyst: Grok, no capital, scored forward
   |-- Owner's live calls: no capital, scored forward
Registry: capital follows evidence. Operator controls and circuit breaker sit above the desk. Every cycle goes in a hash-chained trace.
```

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
8. **Test exactly what runs.** Wall-clock reads and a reward:risk gate that blocks its own trades stayed hidden until the strategies were run bar by bar.

## Promotion rule

Shadow to funded needs a pre-registered forward result net of costs (shadow: 100+ trades, 8+ weeks, t >= 2.7), then the owner's decision, recorded in the registry. Paper to real money needs a book that passes the gates net of real venue costs, plus a new mainnet venue class, which does not exist today.

## Open

- Paper run needs an always-on host: most hourly cycles have been missed.
- Hourly desk task not installed (`scripts/install_desk_task.ps1`). Until then the desk and shadow book only run by hand.
- `XAI_API_KEY` and testnet keys are not set, so Grok and signed testnet orders have not been run for real.
- Untested: Throne on forex and gold, its smart exit manager, its LSTM and HFT strategies as wired there, and MiroFish.
- 2026 one-minute holdout remains locked: nothing has passed development to earn it.
