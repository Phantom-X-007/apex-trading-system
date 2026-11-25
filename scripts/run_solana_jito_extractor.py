"""CLI runner for Wave 25.3 Solana Jito Atomic Bundle & Bubloo Velocity Extractor (Dry-Run)."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fund.solana_jito_bubloo_extractor import run_solana_jito_extractor_scan


def main() -> int:
    ap = argparse.ArgumentParser(description="APEX Solana Jito Atomic Bundle & Bubloo Extractor (Dry-Run)")
    ap.add_argument("--borrow-usdc", type=float, default=2000.0, help="Kamino 0-bp flash-borrow size in USDC")
    args = ap.parse_args()

    res = run_solana_jito_extractor_scan(ROOT, borrow_usdc=args.borrow_usdc, write=True, live=False)
    jt = res["jito_tip_floor"]
    cnt = res["counts"]
    print(
        f"[Solana Jito/Jupiter | SOL=${res['sol_usd']}] "
        f"Jito p50=${jt.get('p50_usd')} p95=${jt.get('p95_usd')} ($0 revert burn) | "
        f"quoted={cnt['jupiter_cycles_quoted']} exec={cnt['executable_atomic_bundles']} | "
        f"bubloo_ladders={cnt['bubloo_extraction_ladders']}"
    )
    for c in res.get("jupiter_atomic_cycles") or []:
        flag = "EXEC" if c["executable_now"] else "QUOT"
        print(
            f"  [{flag}] {c['symbol']:5s} {c['leg1_dexes'].split(',')[0]:8s}->{c['leg2_dexes'].split(',')[0]:8s} | "
            f"in=${c['borrow_usdc']:,.0f} out=${c['end_usdc']:,.2f} ({c['gross_roundtrip_bp']:+6.2f}bp) | "
            f"tip=${c['jito_tip_usd']:.4f} net=${c['net_profit_usd']:+.4f}"
        )
    for l in (res.get("bubloo_extraction_ladders") or [])[:5]:
        print(
            f"  [LADDER] {l['symbol']:10s} ({l['dex']:14s}) entry=${l['entry_notional_usd']:,.0f} "
            f"liq=${l['liquidity_usd']:,.0f} ({l['vol_liq_ratio']}x) risk={l['cabal_risk_score']}/100 | "
            f"TP1 +15% (40%) -> TP2 +35% (35%) -> Trail -8% (25%) | SL -12%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
