# Wiring: alloc_shadow in scripts/fund_tick.py (owned by the shocks agent)

One step, shadow only, isolated like the others. Put it after the `stack` passes (so the legs it reads, the sleeves' target files, are this hour's) and after `estate` (bayes_band's daily file):

```python
        def alloc_shadow():
            from apex.fund import alloc_shadow                       # APEX 2.0: clone guard and account net cap on paper shares, writes state/fund/alloc_shadow.json only
            return alloc_shadow.tick()
        isolated("alloc_shadow", alloc_shadow)
```

`tick()` returns its record (a dict), as the other steps return their summaries. It reads the sleeve targets and daily files and writes `alloc_shadow.json` and `alloc_shadow_log.json` under state/fund/. It sends no order and changes no limit, share or signal. A missing input leaves that book out (named in `no_legs` and `notes`) and never raises for it.

Forward score: `python -m apex.fund.alloc_shadow score`. Registration: docs/pending/alloc_shadow.md.
