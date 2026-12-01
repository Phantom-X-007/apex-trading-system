"""One-shot paper run of the multi-execution orchestrator (no network, no keys, no orders).

Reads an `apex.telemetry_spine.v1` snapshot (and, optionally, an
`apex.oev_oracle.v1`-like snapshot), plans one paper cycle against a fixed
paper account model, and atomically writes the viewer-safe
`apex.portfolio_multi_exec.v1` snapshot for the Control Center HUD.

    python scripts/run_portfolio_multi_exec.py --demo-cross

The isolation addresses are non-secret placeholders. Nothing under
`state/mainnet/`, no wallet file and no private key is ever read.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.fsutil import replace_retry  # noqa: E402
from apex.fund.multi_exec_orchestrator import (  # noqa: E402
    SleeveExposure,
    demo_cross_intents,
    plan_arb,
    render_snapshot,
    run_multi_exec_cycle,
    translate_arb_plan,
)
from apex.fund.portfolio_router import (  # noqa: E402
    STANDARD_SLEEVES,
    PlaneIsolationConfig,
    SleeveBudget,
    VenueState,
)

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False

# Non-secret placeholders: distinct unified (APEX) vs standard (Intafaced builder) planes.
DEMO_ISOLATION = PlaneIsolationConfig(
    apex_trading_address="0x" + "1" * 40,
    intafaced_builder_address="0x" + "2" * 40,
)
PAPER_VENUES = ("hyperliquid", "binance", "bybit", "hyperliquid_hip3")
PAPER_FEE_BP = {
    "hyperliquid": Decimal("4.5"), "binance": Decimal("5"), "bybit": Decimal("5.5"), "hyperliquid_hip3": Decimal("9"),
}
CORRUPT = "corrupt"


def paper_account_model():
    """Fixed paper venues, budgets and flat exposures (no account is read)."""
    venues = [VenueState(name, Decimal("100000"), Decimal("0")) for name in PAPER_VENUES]
    budgets = [
        SleeveBudget(sleeve, Decimal("25000"), Decimal("10000"), Decimal("10000"), Decimal("5"), frozenset(PAPER_VENUES))
        for sleeve in STANDARD_SLEEVES
    ]
    exposures = {sleeve: SleeveExposure({}, Decimal("0")) for sleeve in STANDARD_SLEEVES}
    return venues, budgets, exposures


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant {name}")


def load_json(path: Path):
    """None when absent; the string "corrupt" when unreadable, so the cycle fails closed."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal, parse_constant=_reject_constant)
    except (OSError, ValueError):
        return CORRUPT


def write_atomic(path: Path, body: str) -> None:
    """Sibling temp file + fsync + replace; the old file survives any failure.

    The replace goes through ``apex.fsutil.replace_retry``: on Windows a reader holding the target for a moment (the Control
    Center, a 30-minute fast refresh) makes ``os.replace`` raise PermissionError, so the swap is retried briefly instead of
    failing the whole write (PR #410 review, P2). The last failure is still raised and the temp file removed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(body.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        replace_retry(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _resolve(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--telemetry", default="state/telemetry_spine.json")
    parser.add_argument("--oev", default="state/oev_oracle.json", help="optional; absent file means no OEV input")
    parser.add_argument("--out", default="state/portfolio_multi_exec.json")
    parser.add_argument("--demo-cross", action="store_true",
                        help="add deterministic paper prop_mm + hedge_fund_core samples (source=paper_simulation)")
    parser.add_argument("--now-ms", type=int, default=None, help="evaluation clock (default: this machine's clock)")
    args = parser.parse_args(argv)

    now_ms = time.time_ns() // 1_000_000 if args.now_ms is None else args.now_ms
    telemetry = load_json(_resolve(args.telemetry))
    oev = load_json(_resolve(args.oev))
    venues, budgets, exposures = paper_account_model()

    mm_intents, core_intents = [], []
    if args.demo_cross:
        arb_intents, _, _ = translate_arb_plan(plan_arb(telemetry, now_ms=now_ms))
        mm_intents, core_intents = demo_cross_intents(arb_intents)

    snapshot = run_multi_exec_cycle(
        now_ms=now_ms, isolation=DEMO_ISOLATION, telemetry_snapshot=telemetry, venue_states=venues,
        sleeve_budgets=budgets, sleeve_exposures=exposures, mm_intents=mm_intents, core_intents=core_intents,
        oev_snapshot=oev, fee_bp_by_venue=PAPER_FEE_BP, demo_simulation=bool(args.demo_cross),
    )
    out = _resolve(args.out)
    write_atomic(out, render_snapshot(snapshot))
    print(json.dumps({
        "saved": out.name,
        "schema": snapshot["schema"],
        "paper_shadow_only": snapshot["paper_shadow_only"],
        "live_order_capable": snapshot["live_order_capable"],
        "telemetry_sha12": snapshot["telemetry_sha12"],
        "kpis": snapshot["kpis"],
        "snapshot_sha256": snapshot["snapshot_sha256"][:16],
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
