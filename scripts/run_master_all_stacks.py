"""Continuous Paper-Shadow Master All-Stacks Executor CLI.

Runs one unified tick (default) or a continuous 15-minute paper-only daemon (`--loop`):
  python scripts/run_master_all_stacks.py
  python scripts/run_master_all_stacks.py --loop --interval-min 15

Strictly PAPER_SHADOW_ONLY (`LIVE_ORDER_CAPABLE = False`): zero live exchange orders,
zero private keys, never touches live mainnet or testnet trading loops.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund.master_all_stacks_executor import run_master_all_stacks_tick


def _run_once(offline: bool) -> dict:
    res = run_master_all_stacks_tick(ROOT, run_live_network_scan=not offline)
    # Wave 25 Parallel Extraction Engines (all strictly DRY_RUN / READ_ONLY, zero keys, zero live orders)
    w25_status = {}
    if not offline:
        for name, fn_call in (
            ("hyperlend_keeper", lambda: __import__("apex.fund.hyperlend_liquidation_indexer", fromlist=["run_hyperlend_liquidation_scan"]).run_hyperlend_liquidation_scan(ROOT, write=True, live=False, lookback_chunks=4)),
            ("xarb_engine", lambda: __import__("apex.fund.cross_venue_funding_arb_engine", fromlist=["run_xarb_engine_tick"]).run_xarb_engine_tick(ROOT, write=True, live=False)),
            ("solana_jito", lambda: __import__("apex.fund.solana_jito_bubloo_extractor", fromlist=["run_solana_jito_extractor_scan"]).run_solana_jito_extractor_scan(ROOT, write=True, live=False)),
            ("concentrated_router", lambda: __import__("apex.fund.multi_venue_router", fromlist=["save_routing_plan"]).save_routing_plan(ROOT, __import__("apex.fund.multi_venue_router", fromlist=["build_multi_venue_routing_plan"]).build_multi_venue_routing_plan(root=ROOT, mode="concentrated_max_profit"), filename="concentrated_plan.json")),
            ("max_profit_blueprint", lambda: __import__("apex.fund.max_profit_live_blueprint", fromlist=["build_max_profit_live_blueprint"]).build_max_profit_live_blueprint(ROOT, write=True, live=False)),
        ):
            try:
                _r = fn_call()
                w25_status[name] = "ok"
            except Exception as exc:
                w25_status[name] = f"err:{type(exc).__name__}"
    summary = {
        "tick_number": res["tick_number"],
        "as_of_utc": res["as_of_utc"],
        "execution_mode": res["execution_mode"],
        "live_order_capable": res["live_order_capable"],
        "engines_active": f"{res['engines_active']}/{res['engines_total']}",
        "live_edge_signals": res["live_edge_signals_count"],
        "router_tickets": res["router_tickets_count"],
        "router_notional_usd": res["router_planned_notional_usd"],
        "wave25_engines": w25_status,
        "tiers": [
            {
                "tier": t["tier_id"],
                "nav_usd": t["nav_usd"],
                "obs_ret_pct": t["observed_return_pct"],
                "target": t["target_annual_cagr"],
            }
            for t in res["ambition_tiers"]
        ],
        "snapshot_sha16": res["snapshot_sha256"][:16],
    }
    print(json.dumps(summary, indent=2), flush=True)
    return summary


def main() -> int:
    if sys.stdout is None or sys.stderr is None:
        log_dir = ROOT / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_dir / "master_all_stacks.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or log_fh
        sys.stderr = sys.stderr or log_fh

    ap = argparse.ArgumentParser(description="APEX Master All-Stacks Paper-Shadow Meta-Executor")
    ap.add_argument("--loop", action="store_true", help="Run continuously in paper-shadow loop mode")
    ap.add_argument("--interval-min", type=float, default=15.0, help="Minutes between ticks in --loop mode")
    ap.add_argument("--offline", action="store_true", help="Use cached on-disk edge scan (no network calls)")
    args = ap.parse_args()

    if not args.loop:
        _run_once(offline=args.offline)
        return 0

    from apex import singleton
    _loop_lock = singleton.hold_or_exit("master_all_stacks")
    sleep_s = max(60.0, float(args.interval_min) * 60.0)
    cycle_i = 0
    try:
        while True:
            try:
                _run_once(offline=args.offline)
                # Tick stack_omni's paper twin hourly (every 4th 15-min cycle; strictly paper, never testnet!)
                if cycle_i % 4 == 0:
                    from apex.live import stack_exec as se
                    se.hourly(omni=True, env={})
            except Exception as exc:
                print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}), file=sys.stderr, flush=True)
            cycle_i += 1
            time.sleep(sleep_s)
    finally:
        _loop_lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
