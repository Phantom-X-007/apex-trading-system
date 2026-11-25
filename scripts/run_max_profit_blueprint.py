"""CLI runner for Wave 26 Unified Maxed-Out Live Profit Master Blueprint."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund.max_profit_live_blueprint import build_max_profit_live_blueprint


def main() -> int:
    bp = build_max_profit_live_blueprint(ROOT, write=True, live=False)
    s = bp["summary"]
    print("================================================================================")
    print("APEX MAXED-OUT LIVE PROFIT MASTER STACK — ALL 12 ENGINES GROUPED (WAVE 26)")
    print("================================================================================")
    print(
        f"Engines: {s['total_master_engines']} grouped | "
        f"Testnet Live={s['live_testnet_active']} | Paper/Scanner Live={s['live_paper_or_scanner_active']} | "
        f"Dry-Run Ready for Keys={s['dry_run_ready_for_keys']} | "
        f"XArb Est=${s['live_xarb_monthly_est_usd']}/mo | Vault=${s['live_extracted_vault_usd']} | "
        f"HyperLend Debt=${s['hyperlend_monitored_debt_usd']:,.0f}"
    )
    for g in bp["groups"]:
        print(f"\n--- {g['tier_title']} ---")
        for e in g["engines"]:
            print(f"  #{e['rank']:2d} [{e['status']:20s}] {e['name']}")
            print(f"      Edge : {e['expected_edge']}")
            print(f"      Live : {e['live_proof']}")
    print("\n--- Combined Realistic Return Forecast (Capital + Zero-Capital Flashloan/MEV) ---")
    for r in bp["capital_return_matrix"]:
        print(
            f"  ${float(r['capital_usd']):>10,.0f} | "
            f"Cons={r['conservative_ann_pct']:6.1f}% (${float(r['conservative_monthly_usd']):>8,.0f}/mo) | "
            f"Base={r['base_ann_pct']:6.1f}% (${float(r['base_monthly_usd']):>8,.0f}/mo) | "
            f"MaxProp={r['max_prop_ann_pct']:7.1f}% (${float(r['max_prop_monthly_usd']):>8,.0f}/mo) | "
            f"MEV share={r['flashloan_share_of_base_pct']:.0f}%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
