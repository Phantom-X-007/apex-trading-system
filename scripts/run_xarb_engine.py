"""CLI runner for Wave 25.2 Delta-Neutral Cross-Venue Funding Arb Engine (Dry-Run)."""
from __future__ import annotations

import argparse
from decimal import Decimal
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund.cross_venue_funding_arb_engine import run_xarb_engine_tick


def main() -> int:
    ap = argparse.ArgumentParser(description="APEX Cross-Venue Delta-Neutral Funding Arb Engine (Dry-Run)")
    ap.add_argument("--capital", type=str, default="100000", help="Total split capital across HL + CEX (USD)")
    args = ap.parse_args()

    plan = run_xarb_engine_tick(ROOT, total_capital_usd=Decimal(args.capital), write=True, live=False)
    s = plan["summary"]
    cr = plan["credentials_readiness"]
    print(
        f"[XArb Dry-Run | {plan['as_of_utc']}] pairs={s['active_delta_neutral_pairs']} | "
        f"per_venue=${s['per_venue_deployed_notional_usd']} | net_delta=${s['net_portfolio_delta_usd']} | "
        f"est_daily=${s['est_daily_funding_usd']}/d (${s['est_monthly_funding_usd']}/mo = {s['est_haircutted_ann_yield_pct']}%/yr) | "
        f"keys: bybit={cr['bybit_keys_present']} binance={cr['binance_keys_present']}"
    )
    for p in plan.get("pairs") or []:
        print(
            f"  {p['symbol']:8s} {p['hl_side'].upper():5s} HL / {p['cex_side'].upper():5s} {p['cex_venue'].upper():7s} | "
            f"qty={p['matched_base_qty']:>12s} (${p['leg_notional_usd']:>9s}/leg) | "
            f"raw={p['raw_spread_ann_pct']:+7.1f}%/yr real={p['realistic_haircut_ann_pct']:5.1f}%/yr | "
            f"BE={p['breakeven_days']}d est=${p['est_daily_funding_usd']}/d"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
