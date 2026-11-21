## Wiring for the NautilusTrader trial and options_ql (owned by the main agent: apex/research_jobs.py; the guide agent: apex/app/controls.py)

This is an engineering trial, not a research trial: no hypothesis about returns is tested, so no HL_EDGE cluster and no change to the trial
count. Stage B prints the weekend fade's P&L in both engines over 2026-01-01 to 2026-06-30 (weekend_fade's development months) only to compare
the engines; it is not new evidence for cluster 62.

**Package path.** The brief asked for `apex/venues/nautilus/`. That cannot be imported: `apex/venues.py` is a module, so Python never treats
`apex.venues` as a package (`import apex.venues.nautilus` fails with "'apex.venues' is not a package"). The trial is in `apex/nautilus_trial/`.
To move it under `apex/venues/`, venues.py would have to become `apex/venues/__init__.py`, and `python -m apex.venues bybit` would then need
a `__main__.py`. Not done here.

### 1. Install job (apex/app/controls.py, next to `qr_support`)

```python
    "optional_engines": {"title": "Install NautilusTrader and QuantLib (trial packages)", "level": CAUTION,
                         "desc": "python -m pip install --only-binary :all: -c requirements.lock -r requirements-optional.txt: NautilusTrader 1.231.0 (about 113 MB) and QuantLib 1.44 from PyPI as ready-made Windows wheels, for the Nautilus trial (docs/NAUTILUS_TRIAL.md) and apex/options_ql.py. The lock keeps every package APEX already pins where it is; nothing that runs today imports these.",
                         "cmd": lambda: [_python(), "-m", "pip", "install", "--only-binary", ":all:", "-c", str(D.ROOT / "requirements.lock"), "-r", str(D.ROOT / "requirements-optional.txt")]},
```

If pip reports a conflict with the lock (Nautilus needs pyarrow>=25 and pandas>=2.3.3), nothing is installed. Update the lock through "APEX
Install Packages.bat" first; do not drop `-c`.

### 2. Research jobs (apex/research_jobs.py, `RESEARCH`)

```python
    "nautilus_stage_a": (["-m", "apex.nautilus_trial.stage_a", "run", "--minutes", "10"], None),   # Nautilus trial A: testnet market data, Nautilus vs hl_recorder (no keys)
    "nautilus_stage_b": (["-m", "apex.nautilus_trial.stage_b", "run"], None),                      # Nautilus trial B: weekend fade backtest parity (no network)
```

`LONG` needs nothing: A takes about 13 minutes (10 recording, warm-up and the Nautilus shutdown), B a minute or two. Queue lines:
`nautilus_stage_a`, `nautilus_stage_b`. Without the packages each exits 2 with a line naming the install job. A needs
api.hyperliquid-testnet.xyz reachable (blocked from the cloud here, so A has not been run anywhere yet).

### 3. Stage C (not a research job, and not wired)

`python -m apex.nautilus_trial.stage_c run` is OFF until the owner creates `state/testnet/NAUTILUS_TRIAL` AND the process has HL_TESTNET_ADDRESS
and HL_TESTNET_KEY. It does not belong in the research queue, because that queue runs under the Control Center, which does not have the keys.
Run it by hand in the PowerShell window that has the variables, between :25 and :45 past the hour. `... stage_c status` shows what the gate sees.

### 4. vol_premium

`--pricer ql` is a new optional flag; the queue entry `vol_premium` is unchanged and stays on the proxy. A separate finding for the
vol_premium owner: with the proxy, a day with no volatility (no BVOL reading, the first day of the stale stress, and the control's first 30
days while realised volatility warms up) prices both options at intrinsic and books the whole straddle payoff as a loss, not NaN as the
docstring says (`sigma > 0` is False for NaN, so `bs_call` returns `max(S - K, 0)`). The fix, which changes the registered numbers, so it is
the main agent's call: in `bs_call`, return NaN where sigma is NaN (`np.where(np.isnan(sig), np.nan, ...)`). `--pricer ql` already does.
