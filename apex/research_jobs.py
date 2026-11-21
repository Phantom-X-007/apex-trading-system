"""The research queue: the Control Center's "research_queue" job runs this, which runs each queued research module in turn.

state/app/research_queue.txt, one entry a line:   NAME                 the module's development run
                                                   NAME holdout READING the module's locked period for one reading, once
Only the modules in RESEARCH run, with the arguments written here; anything else in the queue is reported and dropped. Each run's output
goes to reports/research/NAME_<time>.log; the queue keeps what has not run yet. This file is read afresh at every run, so a new study is
added here without restarting the Control Center. Research only: none of these places an order.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

QUEUE = Path("state/app/research_queue.txt")
LOGS = Path("reports/research")
RESEARCH = {
    "flow_mm": (["-m", "apex.flow_mm"], None),                                      # HL_EDGE 97, cluster 265
    "perp_ohlcv": (["-m", "apex.data.perp_ohlcv"], None),                           # data for 98
    "factor_zoo": (["-m", "apex.factor_zoo"], ["--open-holdout"]),                  # HL_EDGE 98, cluster 266
    "move_fade": (["-m", "apex.move_fade", "run"], ["--open-holdout"]),             # HL_EDGE 99, cluster 267
    "lvn_reject": (["-m", "apex.lvn_reject", "run"], ["--open-holdout"]),           # cluster 268 (no reading name)
    "hl_inflow": (["-m", "apex.hl_inflow", "run"], ["--open-holdout"]),             # cluster 269
    "venues_bybit": (["-m", "apex.venues", "bybit"], None),                         # data for HL_EDGE 100
    "venues_okx": (["-m", "apex.venues", "okx"], None),
    "venues_mt5": (["-m", "apex.venues", "mt5"], None),                             # the PC's MetaTrader 5 terminal, read only
    "cross_venue": (["-m", "apex.cross_venue", "run"], ["--open-holdout"]),         # HL_EDGE 100, cluster 270
    "per_market": (["-m", "apex.per_market", "run"], None),                         # HL_EDGE 100, cluster 271
    "corr_map": (["-m", "apex.corr_map"], None),                                    # every stream's correlation (a measurement)
    "xyz_mm": (["-m", "apex.xyz_mm"], None),                                        # HL_EDGE 102, cluster 274
    "oracle_lead": (["-m", "apex.oracle_lead"], None),                              # HL_EDGE 103, cluster 275 (needs 10 days of ctx)
    "dex_twins": (["-m", "apex.dex_twins"], None),                                  # HL_EDGE 104, cluster 276 (full-rate io/para quotes)
    "leg_exits": (["-m", "apex.leg_exits"], None),                                  # HL_EDGE 105, cluster 277
    "exit_suite": (["-m", "apex.leg_exits", "suite"], None),                        # HL_EDGE 106, cluster 279
    "exit_learn": (["-m", "apex.exit_learn"], None),                                # HL_EDGE 107, cluster 280
    "vwap_ema": (["-m", "apex.vwap_ema"], ["--open-holdout"]),                         # HL_EDGE 106, cluster 278
    "idea_mill_propagation": (["-m", "apex.idea_mill", "--lens", "propagation", "--per-lens", "12", "--notes", "state/ideas/notes_20261120.md"], None),
    "cap_switch_download": (["-m", "apex.cap_switch", "download"], None),          # data for HL_EDGE 111
    "cap_switch": (["-m", "apex.cap_switch", "run"], ["--open-holdout"]),           # HL_EDGE 111, cluster 282
    "copy_vet": (["-m", "apex.copy_book", "vet"], None),
    "pit_audit": (["-m", "apex.pit_audit"], None),                                   # APEX 2.0: point-in-time audit of research loaders (prints, writes nothing)                            # HL_EDGE 113: the copy book's weekly vet (network reads, ~20 min)
    "outcome_basis": (["-m", "apex.outcome_basis", "run"], ["--open-holdout"]),      # HL_EDGE 114, cluster 285
    "delist_peers": (["-m", "apex.rule_events", "run"], ["--open-holdout"]),         # HL_EDGE 115, cluster 286
    "delist_peers_count": (["-m", "apex.rule_events", "count"], None),               # event days by period only, reads no return
    "funding_exits": (["-m", "apex.cross_venue", "exits"], ["--open-holdout"]),      # HL_EDGE 116, cluster 287 (opens only after 270 passes)
    "meme_perps": (["-m", "apex.meme_perps", "run"], ["--open-holdout"]),            # HL_EDGE 117, cluster 288
    "vol_premium": (["-m", "apex.vol_premium", "run"], ["--open-holdout"]),          # HL_EDGE 118, cluster 289: a PROXY (Black-Scholes at BVOL)
    "cap_study": (["-m", "apex.cap_study", "run"], ["--open-holdout"]),              # HL_EDGE 119: the mainnet per-coin cap, 25 % to 3 %
    "hour_season_autopsy": (["-m", "apex.hour_season", "--dev-only"], None),     # cluster 241 after the 4h/1h funding fix (autopsy 2026-11-20): development only
    "factor_loop": (["-m", "apex.factor_loop"], ["--open-holdout"]),                 # HL_EDGE 120: a model writes factor formulas, cluster 266's harness scores them
    "data_contracts": (["-m", "apex.data_contracts"], None),                         # every recorder's holes, clock domain and duplicates; writes reports/data_contracts_<date>.md
    "futures_delist": (["-m", "apex.futures_delist", "run"], ["--open-holdout"]),    # HL_EDGE 140, cluster 310: short into Binance's compulsory close of a USD-M perp; "futures_delist holdout futures_delist" opens 2025-01..2026-09 once
    "shock_cross": (["-m", "apex.shock_cross", "run"], ["--open-holdout"]),          # HL_EDGE 141, cluster 311: after a -2.5 % BTC hour, long the alts that held, short those that broke, 12 h; "shock_cross holdout shock_cross" opens 2024..y2026 once
    "futures_delist_fetch": (["-m", "apex.futures_delist", "fetch"], None),         # data for futures_delist: catalogs 161 and 49, the notice bodies, hourly archive months (network)
    "futures_delist_count": (["-m", "apex.futures_delist", "count"], None),         # events by period and the premise checks, reads no return
    "shock_cross_count": (["-m", "apex.shock_cross", "count"], None),               # shock hours by period and median universe, reads no return
    "fade_cross_only": (["-m", "apex.fade_cross_only", "run"], ["--open-holdout"]),      # HL_EDGE 133, cluster 304: weekend fade on the pilot's cross-margin builder markets, forward weekends from 2026-11-29
    "fade_residual": (["-m", "apex.fade_residual", "run"], ["--open-holdout"]),          # HL_EDGE 134, cluster 305: weekend fade on the move net of BTC's beta, forward weekends from 2026-11-29
    "fade_index_hedged": (["-m", "apex.fade_index_hedged", "run"], ["--open-holdout"]),  # HL_EDGE 135, cluster 306: stress-sized fade, US-stock net hedged in XYZ100 instead of the 0.10 cap, forward
    "dispersion_rev": (["-m", "apex.dispersion_rev", "run"], ["--open-holdout"]),        # HL_EDGE 136, cluster 307: one-day reversal of the 30 largest Binance perps on high-dispersion days
    "hl_capacity": (["-m", "apex.hl_capacity"], None),                               # HL_EDGE capacity: cost of building the carry book at $10k-$10m from the recorded books; no trial
    "carry_timing": (["-m", "apex.carry_timing", "run"], ["--open-holdout"]),        # HL_EDGE 132, cluster 303: live carry as seven 1/7 weekday tranches vs Monday; "carry_timing holdout carry_timing" opens cap_study's holdout dates once
    "rust_build": (["-m", "apex.rust_build"], None),                              # builds rust/apex-core (cargo + maturin), installs apex_core, checks Rust == Python
    "stress_committee": (["-m", "apex.stress_committee", "run"], []),                 # risk committee replay of stack_core (docs/RISK_COMMITTEE_2026-11-20.md); no trial
    "stress_committee_quick": (["-m", "apex.stress_committee", "run", "--quick"], []),  # the same without the 2020-23 replays and cluster 230's 54 rebuilds
    "nautilus_stage_a": (["-m", "apex.nautilus_trial.stage_a", "run", "--minutes", "10"], None),   # Nautilus trial A: testnet market data, Nautilus vs hl_recorder (no keys)
    "nautilus_stage_b": (["-m", "apex.nautilus_trial.stage_b", "run"], None),                      # Nautilus trial B: weekend fade backtest parity (no network)
    "event_blacklist": (["-m", "apex.event_blacklist", "run"], ["--open-holdout"]),   # HL_EDGE <n>: carry_cap's longs suspended 14 days after tag/delist, leverage-cut or Upbit-listing events
    "peak_skip": (["-m", "apex.peak_skip", "run"], ["--open-holdout"]),               # HL_EDGE <n>: exit_peak's model as an entry filter on broad's three sleeves
    "xyz_mom": (["-m", "apex.xyz_mom", "run"], ["--open-holdout"]),                   # HL_EDGE <n>: 111 reversed; "run" is a build check only, the holdout is the test
    "holiday_fade": (["-m", "apex.holiday_fade", "run"], ["--open-holdout"]),         # HL_EDGE <n>: forward only; the verdict refuses until 15 closures (about Q4 2028)
    "rebalance_clock": (["-m", "apex.rebalance_clock", "run"], ["--open-holdout"]),      # autopsy_new idea 6: cluster 241's hours as an order timer; holdout 2026
    "statarb_band": (["-m", "apex.statarb_band", "run"], ["--open-holdout"]),            # idea 7: cluster 87's glide with cluster 190's band; holdout 2025-01 to 2026-09
    "lockup_short": (["-m", "apex.lockup_short", "run"], ["--open-holdout"]),            # idea 8: xyz IPO lockup expiries; forward reading at 10 closed events
    "lockup_short_count": (["-m", "apex.lockup_short", "count"], None),                  # idea 8: events by period from dates only, reads no price
    "vol_band_matched": (["-m", "apex.vol_band_matched", "run"], ["--open-holdout"]),    # idea 9: 249's scaler at matched risk; forward reading at 26 weeks (from 2027-05-22)
    "crowd_gate_download": (["-m", "apex.crowd_gate", "download"], None),                # idea 10 data: cluster 39's wallets' fills (network, appends)
    "crowd_gate": (["-m", "apex.crowd_gate", "run"], ["--open-holdout"]),                # idea 10: large wallets' net position gates bayes_band's BTC/ETH legs; forward at 12 weeks (from 2027-02-13)
    "idea_mill_breed": (["-m", "apex.idea_mill", "--from", "state/ideas/20261120T064239Z.json", "--breed", "20", "--notes", "state/ideas/notes_20261120b.md"], None),
    "idea_mill": (["-m", "apex.idea_mill", "--per-lens", "5", "--notes", "state/ideas/notes_20261120.md"], None),   # hypotheses only: no trial until registered
}
TIMEOUT_S = 3 * 3600
LONG = {"xyz_mm": 12 * 3600, "futures_delist_fetch": 8 * 3600, "rust_build": 2 * 3600, "stress_committee": 4 * 3600, "idea_mill": 4 * 3600, "idea_mill_breed": 4 * 3600, "cap_switch_download": 8 * 3600, "copy_vet": 3600}              # 73 markets x 15 days x two fee schedules: timed out at 3 h on 2026-11-19 (9 days of the first pass)


def command(entry: str) -> Optional[List[str]]:
    parts = entry.split()
    if not parts or parts[0] not in RESEARCH:
        return None
    base, hold = RESEARCH[parts[0]]
    if len(parts) == 1:
        return [sys.executable, *base]
    if parts[1] == "holdout" and hold:
        if parts[0] == "lvn_reject" and len(parts) == 2:
            return [sys.executable, *base, *hold]
        if len(parts) == 3 and parts[2].replace("_", "").isalnum():
            return [sys.executable, *base, *hold, parts[2]]
    return None


def _queued() -> list:
    return [ln.strip() for ln in QUEUE.read_text(encoding="utf-8").splitlines() if ln.strip()] if QUEUE.exists() else []


def main() -> int:
    """Runs the queue from the top until it is empty. The file is read again before each study and after it, so entries added while a
    study runs are run too and never lost (2026-11-20: five were queued during an 8-hour download and the old rewrite dropped them)."""
    LOGS.mkdir(parents=True, exist_ok=True)
    if not _queued():
        print("research queue is empty")
        return 0
    done = 0
    while True:
        now = _queued()
        if not now or done >= 200:                                   # 200: a queue that refills itself cannot run forever
            break
        e = now[0]
        cmd = command(e)
        if cmd is None:
            print(f"refused: {e!r} is not a known study or form")
        else:
            log = LOGS / f"{e.replace(' ', '_')}_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.log"
            print(f"running {e}: {' '.join(cmd[1:])} -> {log}", flush=True)
            t0 = time.time()
            with open(log, "w", encoding="utf-8") as f:
                try:
                    rc = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, timeout=LONG.get(e.split()[0], TIMEOUT_S)).returncode
                except subprocess.TimeoutExpired:
                    rc = "timeout"
            print(f"  done in {time.time() - t0:.0f} s, exit {rc}", flush=True)
        after = _queued()
        if e in after:
            after.remove(e)
        QUEUE.write_text("".join(x + "\n" for x in after), encoding="utf-8")
        done += 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
