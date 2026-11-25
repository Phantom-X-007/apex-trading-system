"""CLI runner for Wave 25.1 HyperLend / HyperEVM Health-Factor Liquidation Indexer (Dry-Run)."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund.hyperlend_liquidation_indexer import run_hyperlend_liquidation_scan


def main() -> int:
    ap = argparse.ArgumentParser(description="APEX HyperLend Health-Factor Liquidation Indexer (Dry-Run)")
    ap.add_argument("--chunks", type=int, default=8, help="900-block eth_getLogs lookback chunks")
    ap.add_argument("--watch", action="store_true", help="Continuous sub-second dry-run polling loop")
    ap.add_argument("--interval-ms", type=int, default=2000, help="Watch poll interval in ms")
    args = ap.parse_args()

    while True:
        res = run_hyperlend_liquidation_scan(ROOT, write=True, live=False, lookback_chunks=args.chunks)
        ch = res["chain"]
        cnt = res["counts"]
        print(
            f"[HyperLend #{ch['head_block']} | {ch['gas_gwei']} gwei] "
            f"cached={cnt['cached_borrowers_total']} (+{cnt['newly_discovered']}) | "
            f"active_debt={cnt['active_debt_positions']} (${cnt['total_monitored_debt_usd']:,.0f}) | "
            f"LIQ_NOW={cnt['liquidatable_now']} (${cnt['instant_liq_net_profit_usd']:,.2f}) | "
            f"CRIT_HF<=1.08={cnt['critical_watch_hf_le_108']} (${cnt['critical_staged_net_profit_usd']:,.2f})"
        )
        for row in (res.get("closest_to_liquidation") or [])[:8]:
            print(
                f"  {row['tier']:16s} {row['borrower_masked']} | "
                f"col=${row['collateral_usd']:10,.0f} debt=${row['debt_usd']:10,.0f} | "
                f"HF={row['health_factor']:.4f} drop={row['drop_to_liq_pct']:5.1f}% | "
                f"est_net=${row['est_net_profit_usd']:,.2f}"
            )
        if not args.watch:
            break
        time.sleep(max(0.5, args.interval_ms / 1000.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
