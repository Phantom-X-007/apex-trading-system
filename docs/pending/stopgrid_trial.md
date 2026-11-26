# Pending trial: stop-grid ("straddle pyramid") EA, reverse-engineered from a vendor clip

This is a proposal for the main agent to merge into `docs/HL_EDGE.md` and to raise `apex/trials.py`. Agents never edit those files. Research and paper only.

## Cluster: `stopgrid-2026-11-26` (owner request: reverse-engineer and test the thenovaquant.si USTEC clip)

**Honesty about registration timing.** This cluster was registered **after** it ran, because the owner asked for the study directly. Here is how the design was fixed:

- The configuration grid (567 per stream), the costs, the controls and the statistics were fixed in code before the full sweep, in `apex/strategies/stopgrid_study.py`.
- Two sanity looks (6 configurations on 4 streams) came before the sweep. They led to three mechanical changes, and none of them selected a winner:
  - The fill-anchored trailing stop froze once a ladder was used up; it now trails the best price.
  - A perfectly hedged basket never fired its stop.
  - Stops filled at the first print of a same-millisecond sweep; they now fill at its adverse end.
- All three changes make results more conservative or remove a pathology.

**What was tested.** A two-sided stop grid with doubling lot ladders, re-anchoring and nine exit families. The spec is in [docs/research/stopgrid/SPEC.md](../research/stopgrid/SPEC.md).

**Data.**
- HL core BTC, ETH, HYPE and SOL tick tapes: 22 days.
- HL HIP-3 XYZ100 and SP500 tick tapes: 21 days.
- Binance UM BTC and ETH aggTrades: 20 days, plus 6 extreme days.
- A CFD model on the XYZ100 tick mid.
- 1-minute bars as a fidelity check only.

**Controls.**
- Flat sizing.
- Random anchor (jitter of 0.9 step).
- A frictionless rerun.
- First-passage run continuation, where a martingale gives 0.5.

**Bar.** A configuration had to clear all of these:
- walk-forward out-of-sample Sharpe > 0.5;
- DSR > 0.90 against the firm trial count;
- PBO < 0.5, with the in-sample winner's out-of-sample loss probability < 0.5;
- net profit after the venue's base costs.

**Result: FAIL, cluster closed.** Full report: [docs/research/stopgrid/REPORT.md](../research/stopgrid/REPORT.md).

- The clip's EA lost on every stream, and lost before fees on every HL stream.
- 314 of 7,938 tick-level runs were net-positive.
- Walk-forward selection lost out of sample on every venue; the one exception was SP500 at +0.02 % of the ladder.
- No variant cleared the bar, so there is no sleeve.

**Trial count.** Proposal: **+1 cluster (320 → 321)**. Inside the study, DSR was deflated by 320 + 567 per stream and by 9,959 study-wide.

**Holdouts.** None were opened. The study used all of the recorded tape, and every forward day after 2026-11-26 is untouched.

## Optional forward observation (zero capital, replay only, NOT a sleeve)

**Why.** One in-sample island showed up: the clip's own exit (TP +2 steps, no stop, 19 levels, doubling) at 4 and 8 bp steps on `xyz:XYZ100`. It returned −$15 to +$122 on HL HIP-3 over 21 days on a $20,450 ladder. It failed walk-forward and depends on growth-mode fees. The only reason to watch it is XYZ100's mild short-horizon momentum: first-passage continuation of 0.53–0.58 at 1–4 bp.

**Rule (frozen now).**
- `GridConfig(step_bp=4.0, n_levels=19, gap_steps=1, ratio=2, every=2, progression="ceil", tp_mode=TP_POS, tp_steps=2, opposite=OPP_HEDGE)`.
- The same rule at `step_bp=8.0`.
- Venue `hl_hip3` (0.9 / 0.3 bp, 0.5 bp slippage, 100 ms fill delay, 250 ms latency).
- Stream: `HL_XYZ100` (trades) built from `data/hl/tape` days **after 2026-11-26** only.

**Evaluation.** At day 28 and day 56 after 2026-11-26, following the repo's tape-lab cadence. Replay is done with `scripts/stopgrid_run.py` on the new days only.

**Kill rules.** Stop the observation at the first of these:
- Net P&L ≤ 0 at day 28.
- Walk-forward out-of-sample is not required (the rule is fixed), but the day-56 Sharpe must exceed 0.5 net and the day-56 DSR must exceed 0.90 against the then-current firm trial count.
- XYZ100 leaves growth mode (the fee becomes 9 bp taker, against a break-even per fill of 2.8–6.7 bp).
- The tick-level max drawdown exceeds 10 % of the ladder.

**What passing earns.** A further paper-shadow proposal at most, never capital (GROUND_TRUTH §5). No order path, no keys, no runner change.
