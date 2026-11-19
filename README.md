# APEX

APEX is the owner's algorithmic trading system on Hyperliquid. It records the market, scores a set of rules forward on paper, runs a
copy of the chosen book on the Hyperliquid testnet, and is prepared for a small real-money pilot that only the owner can arm. It runs on
the owner's Windows PC today; a server deployment for Tokyo is prepared (`deploy/`) but has not been built.

**Running it day to day: [`docs/RUNBOOK.md`](docs/RUNBOOK.md)** (daily checks, what each alert means, power cuts, restoring onto a new PC,
moving to the server, the owner token). Everything there is done by double-clicking a file in this folder or from the Control Center.

## The files you double-click

| File | What it does |
|---|---|
| `APEX Control Center.bat` | Opens the dashboard and controls (http://127.0.0.1:8765), [docs/CONTROL_CENTER.md](docs/CONTROL_CENTER.md) |
| `APEX Install Tasks.bat` | Once, and after moving the folder or reinstalling Python: makes APEX start by itself after a restart, keeps the PC awake on mains power and its clock right |
| `APEX Install Packages.bat` | On a new PC, or when the package list changed: installs the exact package versions APEX was tested with (`requirements.lock`) |
| `APEX Mainnet.bat` | The real-money loop. Runs only when armed in the Control Center; never started automatically |
| `deploy\pc_handover.bat` | Once the server runs APEX: makes the PC stop trading the testnet account, so one account never has two machines |

## Where things are

- `apex/`: the code. `scripts/`: the hourly ticks, the keepalive and the installers. `deploy/`: the server ([deploy/README.md](deploy/README.md)).
- `state/` (not in git): every book's state, the forward ledger and the app's settings. Copied off the PC daily by `scripts/evidence_backup.py`.
- `data/` (not in git): the recorded market tape. `logs/`, `reports/` (not in git): logs and daily reports.
- Design and evidence: [docs/SYSTEM.md](docs/SYSTEM.md), [docs/HL_EDGE.md](docs/HL_EDGE.md), [docs/ARCHITECTURE_REVIEW.md](docs/ARCHITECTURE_REVIEW.md),
  [docs/PROJECT_AUDIT_2026-11-12.md](docs/PROJECT_AUDIT_2026-11-12.md). Agent workflow: [AGENTS.md](AGENTS.md), [docs/AGENT_HANDOFF.md](docs/AGENT_HANDOFF.md).
- The original MT5 research stack (gold EAs, walk-forward and overfitting gates) is still in `apex/` with its design in
  [docs/BLUEPRINT.md](docs/BLUEPRINT.md); it is not what runs day to day.

## For developers

```
python -m pip install -r requirements.lock      # the versions the tests pass with; optional: pip install .[research] for statsmodels
python -m pytest -q
python scripts/make_lock.py --write             # after changing a dependency, in the environment the full suite passed in
python scripts/check_lock_wheels.py             # then, with internet, before shipping it: a wheel for the PC and the server image
```
