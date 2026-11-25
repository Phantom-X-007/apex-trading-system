"""CLI entrypoint for the APEX Multi-Venue Cross-Exchange Execution Router (Paper-Shadow Dry-Run)."""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund.multi_venue_router import build_multi_venue_routing_plan, save_routing_plan


def main() -> int:
    plan = build_multi_venue_routing_plan(root=ROOT, capital_usd=Decimal("200000.00"))
    out = save_routing_plan(ROOT, plan)
    print(json.dumps({
        "saved": str(out),
        "execution_mode": plan["execution_mode"],
        "live_order_capable": plan["live_order_capable"],
        "tickets_count": plan["tickets_count"],
        "rejected_count": plan["rejected_count"],
        "venues_active": plan["venues_active"],
        "total_planned_notional_usd": plan["total_planned_notional_usd"],
        "total_est_execution_cost_usd": plan["total_est_execution_cost_usd"],
        "plan_sha256": plan["plan_sha256"][:16],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
