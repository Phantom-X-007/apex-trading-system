## Wiring for the Rust core (owned by the main agent: apex/research_jobs.py, apex/flow_mm.py)

New files: `rust/apex-core/**`, `apex/core_bridge.py`, `apex/rust_build.py`, `tests/test_core_bridge.py`, `docs/RUST_CORE.md`. None of them is a trial: there is no new rule, control or bar, so the trial count does not change.

The build job writes only:
- `rust/apex-core/target/`, which is git-ignored;
- the user-site (or venv) package `apex_core`;
- `reports/rust_build.json`.

It places no order, reads no key and touches no `state/` file.

### 1. The research job `rust_build`

Add to `RESEARCH` in `apex/research_jobs.py`:

```python
    "rust_build": (["-m", "apex.rust_build"], None),                              # builds rust/apex-core (cargo + maturin), installs apex_core, checks Rust == Python
```

and to `LONG` (the first build downloads and compiles every crate; later builds take about a minute):

```python
LONG = {..., "rust_build": 3600}
```

Queue line: `rust_build`. It exits with status 0 only when the module imports and `python -m apex.core_bridge bench` reports `identical: 1.0` on the PC.

If the MSVC build tools are missing, the log says to install "Build Tools for Visual Studio" with the "Desktop development with C++" workload and changes nothing.

### 2. Optional: use the kernels in flow_mm (and so in xyz_mm)

These two edits to `apex/flow_mm.py` make the HL_EDGE 97 and 102 runs use Rust when it is built. They give the same numbers: tests/test_core_bridge.py checks fills, P&L, fees, markouts and the random control's draws bit for bit. Without the module, or with `APEX_RUST_CORE=0`, the bridge calls these same Python functions.

In `snapshots()`:
```python
    out["depth_imb"] = _depth_imbalance(book, ts)
```
becomes
```python
    from .core_bridge import depth_imbalance
    out["depth_imb"] = depth_imbalance(book, ts)
```

In `run()`:
```python
            res = simulate(snap, tr, pred, model.threshold if model else 0.0, rng, mk, tk)
```
becomes
```python
            from .core_bridge import flow_mm_simulate
            res = flow_mm_simulate(snap, tr, pred, model.threshold if model else 0.0, rng, mk, tk)
```

On a synthetic coin-day, these were the times:
- the depth feature: 12 s down to 0.02 s;
- the fill loop: 1 s down to 0.03 s.

The depth feature is most of each coin-day in xyz_mm, which is 73 markets x 15 days x 2 fee schedules. The real saving on the PC is not yet measured; reading the tape files stays in pandas. After this wiring, `LONG["xyz_mm"]` can stay as it is until a timed run shows the new figure.

`apex/maker_exec.py` can use `core_bridge.maker_simulate` in `run()` the same way. The gain there is small (about 3x per order), because the report row stays in Python, so it is not worth a change to a registered study on its own.
