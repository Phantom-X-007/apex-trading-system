## `llm_desk`: a daily LLM call per top coin, scored forward against a random call (provisional cluster, registered 2026-11-20 before any call exists)

For the main agent to merge into docs/HL_EDGE.md and raise the trial count. Code: `apex/llm_desk.py`, tests `tests/test_llm_desk.py`. Written in the cloud, which has no data and no network, so no call has been made and nothing here has been run against real prices.

**What was done before.** Cluster 36 (the committee, `apex/fund/committee.py`) scores LLM roles on 1, 4 and 24 hour calls and is its own set of trials; it is not read or changed here. `apex/fwd_desk.py` scores forward sources (wallet, model, learner, declared, fresh, vault) on one grid. The plan's line for TradingAgents is: "daily calls join fwd_desk as a forward-scored source, never as the trader." This is that source. It is one model (the idea mill's abliteration model) giving one daily call per coin, not a role set, so it adds no committee roles.

**What it tests.** Whether a model given a compact factual brief per coin, once a day, calls the direction over the next 1 to 7 days better than a random call that abstains as often as it does.

**The rule** (`apex/llm_desk.py`, every number a named constant there):
- **When.** Once a day, recorded between 01:00 and 04:00 UTC (`RECORD_FROM_H`, `RECORD_TO_H`). A day missed is skipped, never filled in later.
- **Who.** The 10 most traded Binance USDT perps by mean quote volume over the 30 days to the last finished day, stablecoins out.
- **Brief** (numbers and event types only, no free text, nothing after the last finished day): that coin's last 30 daily returns in percent, its daily funding in basis points, its open-interest change over 7 and 30 days if daily open interest is cached, and its events from `state/shocks` in the last 7 days (type, size, unit, hours ago). It holds no position, return of ours, key or holdout.
- **Reply.** One JSON object: `call` (long, short or flat), `confidence` (0 to 1), `reason` (one line, at most 200 characters). Validated strictly: exactly those three keys, lower-case call, a real number for confidence, a single-line reason; one code fence round the object is tolerated and nothing else. A bad reply or a network error is recorded as `invalid` and **not retried**.
- **Record.** Appended to `state/llm_desk/calls.jsonl` with `recorded_at`, the day of data it saw (`asof`) and the entry close, before any later bar exists. Append-only, each line carries the hash of the one before it (`chain_ok`), one line per coin and day.
- **Control.** Drawn in the same line at record time: flat where the model is flat, otherwise long or short by the first byte of SHA-256 of the coin and day. It abstains exactly as often as the model.
- **Score.** At 1, 3 and 7 days after `asof`, on the daily close: the signed return of each directional call and of its control; the paired figure is the model's less the control's, so cost cancels (the model's mean net of 13 bp is shown beside it). Flat calls earn nothing and are not in the paired figure. For 3 and 7 days only calls at least that many days apart count, so one move is not counted twice. The call is one hour older than its entry price (the 00:00 close), a move the model never saw; it is the same for the control.
- **It never trades and nothing reads it as a signal.** No order, size, limit or weight exists in the module; its only readers are its own score and fwd_desk's.

**The bar** (forward only; no backtest, because the model has read the past): per coin and horizon, after **60 directional non-overlapping calls**, the paired mean above 0 with **t of 2 or more**. At 1 day that is about 60 trading days of calls for a coin the model rarely passes on; at 3 and 7 days it is 6 and 14 months.

**One cluster.** All coins and horizons are one cluster, the model and its prompt one trial. A re-worded prompt or a different model is a new trial. The per-coin, per-horizon table is 30 looks at t 2, which by chance alone will show about one clearing cell (30 times 0.023); the score file reports `cells_clearing` of `cells_total` so a single cell is read against that. The verdict that counts is the pooled one: the paired figure over all coins at 1 day, one test; the main agent should read cells as descriptive until that pooled figure clears 2.

**The holdout.** There is none to lock: every call is forward. The record is the evidence and the chain is its audit.

**Known weaknesses.** The model may remember prices; this scores only calls made before the outcome, which is the point. The brief carries funding and returns the model may overweight. A model that is flat on most days will have few directional calls and a long road to 60. Open interest and shocks are optional inputs and absent until their recorders exist on the PC. Daily bars are Binance's archive, which lags, so the 1-day outcome appears two to three days after the call.

**Passing changes nothing traded.** A pass earns a paper registration and a read by the owner. One cluster.
