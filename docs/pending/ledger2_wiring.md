# Wiring: ESTATE_LEDGER task 34 (bayes_band in the forward ledger, ADL estimate, reminders)

Nothing here is switched on by the code that was merged. Each item names the exact change for a file this agent does not own.

## 1. bayes_band in the forward ledger (OFF until someone runs step c)

What changed: `apex/fund/ledger_verify.py` (standard library only) reads a new line kind, `"registry"`, that can only ADD a book; `apex/fund/ledger.py` can write one
(`registry_change`) and can write the targets file the new book reads (`write_band_targets`). Old chains verify exactly as before; the tests in tests/test_ledger.py
(`test_task34_*`) build both an old and a new chain.

How earlier registry changes were done: there were none to copy. `git log -p` on both files shows a single commit ("base"), and the running chain has only a genesis and hour
lines. The one rule the code already states for code changes is that a changed code hash is recorded, not blocked: every hour line carries `code_hash()`, and the verifier
prints "The code that sets the targets changed at lines ...". This work follows that rule: the registry line carries the code hashes of its moment (the verifier refuses one that
does not), `CODE` gained `apex/fund/estate_shadow.py` and `apex/bayes_v2.py` (the files bayes_band's legs come from), so the first hour lines after this merge show a changed code
hash for every book. That is expected and verifies. No line already written is touched.

Steps, in order, for the main agent and the owner:

a. In `scripts/fund_tick.py`, just before the `ledger` step above, add (isolated, writes one small file, reads the hourly bars the estate step already keeps):

```python
        def ledger_band_targets():                                     # task 34: bayes_band's legs at unit weight, for the ledger's band book
            from apex.fund import ledger
            b = ledger.write_band_targets()
            return {"legs": len(b["legs"]), "as_of": b["as_of"]}
        isolated("ledger_band_targets", ledger_band_targets)
```

b. Fill in the band. `ledger.BAYES_BAND_BOOK["band"]` has `annual` and `vol` as None on purpose, and `registry_change` refuses a spec that still has None: they must be copied from
the registered bayes_band record (cluster 231, unit weight, 20 coins; the record says Sharpe 1.07 on 2020-23 and 1.02 on 2026 at a 40 % per-coin vol target, but the book's own annual
return and volatility were not found in the files this worktree has). `registered` is set to 2026-11-09 (forward start); `rule` copies full_stack_b's (26 weeks, Sharpe above 0.5, drawdown
under 25 %): the owner to confirm, since the registry text says only "verdict at 26 weeks". `audit_range` is a placeholder pair of None; set it or delete it.

c. Once, by hand, after (a) has run at least one hour so the targets file exists, and after (b):

```
python -c "from apex.fund import ledger; print(ledger.registry_change('state/ledger', {'bayes_band': ledger.BAYES_BAND_BOOK}, 'task 34: bayes_band joins the forward ledger'))"
python apex/fund/ledger_verify.py state/ledger
```

It refuses while the ledger does not verify, writes one line, stamps it, and the next hourly line sets bayes_band's first targets from the file. The book starts at that line with
$10,000 and no positions; nothing before it counts for it. Keep the newest hash the verifier prints, as the ledger's own docs say. A second book is a second call; an existing
book can never be changed by a registry line (the verifier fails it).

`hl_status`: no change needed, `health()` already runs `lv.replay`, which now understands registry lines.

## 2. ADL estimate: the hl_status call to add (alert only)

`apex/adl.py` is read only (two public `clearinghouseState` reads, no key, no order). Its formula and bands are UNVERIFIED and the docs link is a placeholder (`adl.ADL_DOCS_URL`):
check them against Hyperliquid's page before anyone treats a score as more than a prompt to look. In `apex/hl_status.py` `check()`, add one more part to the list that starts
`for part in (lambda: step_lines(...), ...` (next to `lambda: mainnet_lines(now)`):

```python
                 lambda: adl_lines(),
```

with, beside the other imports in `check()` (or at the top of the file): `from .adl import adl_lines`. `adl_lines()` reads the public address from `HL_MAINNET_ADDRESS` (no key),
returns `([], [])` when it is not set, returns a line and no problem when the account cannot be read, and raises a problem only for a position in the top band (score at or above
`adl.ADL_HIGH`). Per-hour cost: two info calls (weight 4); the mainnet runner already reads the same state, so if you would rather not add calls, read `state/mainnet/readiness.json`
instead and call `adl.estimate` on it: that file does not hold unrealised PnL or position value, so a separate read is needed as written.
The margin check itself (`apex/live/mainnet.py`) is not touched; `adl.status_line(rows)` is the one-line text for any status page.

## 3. Reminders

- **2027-01-04 (or the first Monday the tape holds 8 weeks, `data/hl/tape` bbo hour files / 24 >= 56): Throne `hft_wrapper` test.** BLOCKED until then. It needs the recorded tape
  (trades, bbo, depth) to score an HFT wrapper's decisions; with fewer than 8 weeks the sample of decision times is too small to read. When due: register it in docs/pending/
  throne_hft_wrapper.md (what it tests, the rule as the wrapper has it in INTAFACED, a random-timing control, the bar, a forward holdout, one cluster) and check `apex.maker_46_243.tape_ready`
  for the coin coverage first. The wrapper's source is only inside the INTAFACED repo (`apex/bot_rules.py` line 91 says so), so it has to be copied in before a test can be written.
- **Maker 46/243** (docs/pending/maker_46_243.md): re-run `apex.maker_46_243.tape_ready` on the same date; a verdict is only read once it says ready.

## 4. A recorder change worth making (maker 46/243)

`hl_recorder.top_coins` tapes the 30 most traded perps, whatever the book holds, and the top 80 builder markets. Cluster 243 trades the 20 estate lab coins
(`estate_shadow.LAB_COINS`): INJ, ARB, UNI, NEAR, AAVE, DOT, TRX, XLM, BCH and others may not be in the top 30 on a quiet day. In `apex/hl_recorder.py` `top_coins`, extend `held` with
`estate_shadow.LAB_COINS` (names as Hyperliquid lists them). Not done here because it changes what a running recorder subscribes to.
