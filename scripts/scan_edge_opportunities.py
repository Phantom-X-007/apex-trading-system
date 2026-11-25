"""CLI runner for APEX Live Read-Only Cross-Venue, Prediction & Edge Opportunity Scanner (Zero Keys, Zero Orders)."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from apex.fund.live_edge_scanner import dumps_strict_json, run_live_edge_scan


def main() -> int:
    parser = argparse.ArgumentParser(description="APEX Read-Only Live Edge Scanner (Hyperliquid / Bybit / Polymarket)")
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--dry-run", action="store_true", help="Do not write state/paper/edge_scanner/latest.json")
    args = parser.parse_args()
    out = run_live_edge_scan(Path(args.root), write=not args.dry_run, live=False)
    print(dumps_strict_json({
        "as_of_utc": out["as_of_utc"],
        "sources_ok": out["sources_ok"],
        "counts": out["counts"],
        "hyperevm_rpc": out["hyperevm_rpc"],
        "total_live_signals": out["total_live_signals"],
        "top_funding": out["hyperliquid_funding_opps"][:3],
        "top_spot_perp_basis": out["hyperliquid_spot_perp_basis"][:3],
        "top_cross_arb": out["cross_venue_funding_spreads"][:3],
        "top_dislocations": out["hyperliquid_oracle_dislocations"][:3],
        "top_solana_dex_arbs": out["solana_dex_arbs"][:3],
        "top_polymarket_dutch": out["polymarket_dutch_book"][:3],
        "top_polymarket_catalysts": out["polymarket_catalysts"][:2],
        "errors": out["errors"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
