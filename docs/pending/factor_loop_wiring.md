## Wiring for `factor_loop` (owned by the main agent: apex/research_jobs.py, apex/trials.py, docs/HL_EDGE.md)

`apex/factor_loop.py` is research only. It calls the model through the idea mill's client and writes `reports/factor_loop.json` and, when the holdout is opened, one line in `reports/factor_loop_holdout_opened.txt`. It places no order, changes no limit and writes no state/ file. It needs the key as `idea_mill._key()` reads it (`ABLITERATION_API_KEY` or `state/app/abliteration.key`) and exits 2 if there is none.

Add to `RESEARCH` in `apex/research_jobs.py`, next to `factor_zoo`:

```python
    "factor_loop": (["-m", "apex.factor_loop"], ["--open-holdout"]),                 # HL_EDGE <n>, one cluster per round: a model writes factor formulas, cluster 266's harness scores them; "factor_loop holdout factor_loop" opens the holdout once
```

Queue lines: `factor_loop` (development; default 3 rounds of 8; add `--rounds 4 --per-round 12` at most), then, only if the report lists `passed`, `factor_loop holdout factor_loop`.

Data it reads on the PC: `data/universe_ohlcv/*.parquet` and `data/universe/*.parquet` (clusters 266's files, from `python -m apex.data.perp_ohlcv`), and `data/metrics/<SYMBOL>_1h.parquet` if present (open interest). A run is a few minutes of model calls plus up to 48 harness scores of about a minute each.

After a run, the main agent raises the trial count by `factors_scored` and the cluster count by `rounds_run` (both in the report).
