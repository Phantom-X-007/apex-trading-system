
## 98. The formulaic factor libraries of Vibe-Trading on the Binance perp universe: `factor_zoo` (registered 2026-11-19, before any of it ran)

The owner asked what is worth taking from two repositories that circulate as "free quant desks":
- **Fincept-Corporation/FinceptTerminal** (AGPL-3.0): a C++/Qt desktop research terminal (news, equities, economics, a node editor),
  whose bundled strategies are QuantConnect LEAN examples for equities and options. Nothing in it is a crypto signal or something
  APEX's execution lacks, and its licence would bind anything copied from it. Nothing taken.
- **HKUDS/Vibe-Trading** (MIT): an LLM agent that writes and backtests strategies across markets, with live-trading guards. Its guards
  (reduce-only flattens, a daily order count, a persisted halt, reconcile before trading) match what apex/live/mainnet.py and
  order_gate.py already do. One it has and APEX has not: a mandate that expires and must be re-granted; left for the owner (arming
  expiring is a change to how he arms, not to trading). What it has that APEX has never tested: its factor libraries, 458 formulas
  (Kakushadze's 101 Formulaic Alphas, Guotai Junan's 191, Microsoft Qlib's Alpha158, academic price proxies). Vendored, with their
  licences, at apex/vendor/vibe_zoo (formulas and operators only; apex/factor_zoo.py refuses any file importing more than numpy,
  pandas, math and those operators, and a test checks every file).

Test: `apex/factor_zoo.py` (tests/test_factor_zoo.py). Data: daily open, high, low, close and volume of every Binance USD-M perp ever
listed (`apex/data/perp_ohlcv.py`, data/universe_ohlcv), funding from data/universe.
- Every formula this data can feed (438 of 458; the 19 needing a sector and one needing fundamentals are skipped) is a cross-sectional
  signal through cluster 57's book: the 50 most traded perps, top third long and bottom third short, same count each side,
  inverse-volatility, rebalanced every `decay_horizon` days its own metadata declares (1 to 20), costs and funding as cluster 57, at
  10 % volatility. Development 2022-03 to 2024-12; holdout 2025-01 to 2026-09, locked.
- Development bar: Sharpe above 0.75; one day late and at double cost both above 0; random signals through the same book at the same
  rebalance average 0 or below; and report()'s gates, with the deflated Sharpe at the firm's trial count plus all 438. Only a formula
  passing all of that opens its holdout, once (reports/factor_zoo_holdouts_opened.txt), where it needs Sharpe above 0.5, late and
  double cost above 0. A survivor would then need its correlation to the running sleeves measured before a paper book is proposed.
- On synthetic noise in this setup (60 coins, 2022 to 2025): the best of 436 formulas reached Sharpe 1.54 in development and none
  passed the bar; that is the size of the luck the deflated Sharpe has to remove.
- 438 trials, added to the firm-wide count when it runs.
