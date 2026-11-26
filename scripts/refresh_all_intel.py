"""Refresh the paper-only institutional summary from saved, sample or public inputs."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.intel_aggregator import MAX_NOW_MS, aggregate_institutional_intel, canonical_json  # noqa: E402
from scripts.run_portfolio_multi_exec import write_atomic  # noqa: E402

SNAPSHOT_FILES = {
    "ops_sentinel": "ops_sentinel.json",
    "telemetry_spine": "telemetry_spine.json",
    "oev_oracle": "oev_oracle.json",
    "multi_exec": "portfolio_multi_exec.json",
    "vol_surface": "vol_surface.json",
    "tca_report": "tca_report.json",
    "portfolio_risk": "portfolio_risk.json",
    "onchain_flow": "onchain_flow.json",
    "tenant_entitlements": "tenant_entitlements_snapshot.json",
    "catalog_manifest": "catalog_manifest.json",
}


def _invalid_number(_value):
    raise ValueError("snapshot quantities must be decimal strings or integers")


def _unique_keys(pairs):
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise ValueError("duplicate JSON key")
        doc[key] = value
    return doc


def load_snapshots(state_dir: Path) -> dict:
    """Read known files only. Keep unreadable files distinct from absent ones."""
    snapshots = {}
    for name, filename in SNAPSHOT_FILES.items():
        try:
            snapshots[name] = json.loads(
                (state_dir / filename).read_text(encoding="utf-8"), parse_float=_invalid_number,
                parse_constant=_invalid_number, object_pairs_hook=_unique_keys,
            )
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            snapshots[name] = None
    return snapshots


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000


def _sample_hl(*, json, **_kwargs) -> list:
    coin, context = {
        None: ("BTC", {"funding": "0.0046", "markPx": "50000", "oraclePx": "50000", "openInterest": "40"}),
        "xyz": ("xyz:XYZ100", {"markPx": "101", "oraclePx": "100", "openInterest": "12000"}),
        "io": ("io:SAMPLE", {"openInterest": "0"}),
        "para": ("para:SAMPLE", {"openInterest": "0"}),
    }[json.get("dex")]
    return [{"universe": [{"name": coin}]}, [context]]


def _sample_cex(url, **_kwargs):
    return {
        "premiumIndex": [{"symbol": "BTCUSDT", "lastFundingRate": "0.001", "markPrice": "50010"}],
        "fundingInfo": [],
        "bookTicker": {"symbol": "USDCUSDT", "bidPrice": "0.9999", "askPrice": "1.0001"},
    }[url.rsplit("/", 1)[-1]]


class _SampleResponse:
    """The response interface used by the sentinel's injected transport."""

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _sample_vol(now_ms):
    from apex import vol_surface_engine as vol

    quotes = [
        vol.OptionQuote("BTC", "offline-sample", now_ms + days * 86_400_000, Decimal(strike), side,
                        None, None, Decimal(iv), Decimal(oi), ts_ms=now_ms)
        for days, strike, side, iv, oi in (
            (30, 85, "put", "0.65", 220), (30, 100, "put", "0.55", 90),
            (30, 100, "call", "0.55", 80), (30, 112, "call", "0.52", 180),
            (60, 100, "put", "0.57", 60), (60, 100, "call", "0.57", 65),
        )
    ]
    return vol.build_vol_surface_snapshot(
        {"BTC": Decimal(100)}, quotes, now_ms, {"BTC": Decimal("0.48")}, Decimal(100_000),
        vol.VolSurfaceConfig(hedge_ratio=Decimal("0.10")),
    )


def _sample_crossing(now_ms, telemetry, oracle):
    from scripts import run_portfolio_multi_exec as multi

    venues, budgets, exposures = multi.paper_account_model()
    intents, _, _ = multi.translate_arb_plan(multi.plan_arb(telemetry, now_ms=now_ms))
    mm, core = multi.demo_cross_intents(intents)
    return multi.run_multi_exec_cycle(
        now_ms=now_ms, isolation=multi.DEMO_ISOLATION, telemetry_snapshot=telemetry,
        oev_snapshot=oracle, venue_states=venues, sleeve_budgets=budgets, sleeve_exposures=exposures,
        mm_intents=mm, core_intents=core, fee_bp_by_venue=multi.PAPER_FEE_BP, demo_simulation=True,
    )


def offline_snapshots(now_ms: int) -> dict:
    """Run all ten producers using in-memory synthetic inputs and no network."""
    from apex import data_catalog, onchain_flow_engine as onchain, oev_oracle_engine as oev
    from apex import ops_sentinel, tca_microstructure as tca, telemetry_spine
    from apex.app import tenant_entitlements as tenants
    from apex.fund import portfolio_risk_engine as portfolio

    telemetry = telemetry_spine.build_snapshot(get=_sample_cex, post=lambda url, **kw: _sample_hl(**kw),
                                               now_ms=now_ms, include_bybit=False)
    ops = ops_sentinel.run_sentinel(
        post=lambda url, **kw: _SampleResponse(_sample_hl(**kw)),
        ledger_dir=None, recon_path=None, now_ms=now_ms,
    )
    quotes = [{**row, "ts_ms": max(0, row["ts_ms"])} for row in oev.sample_quotes(now_ms)]
    oracle = oev.build_oev_snapshot(quotes, oev.sample_positions(), now_ms)

    onchain_inputs = onchain.offline_sample_inputs()
    for key in ("stablecoins", "reserves", "cohorts", "protocols"):
        onchain_inputs[key] = [replace(item, ts_ms=max(0, now_ms - 60_000)) for item in onchain_inputs[key]]
    onchain_inputs["now_ms"] = now_ms
    accounts, returns = portfolio.offline_sample_inputs()

    fill_ms = max(0, now_ms - 60_000)
    maker = tca.ExecutionFill(
        "sample-fill", "sample-order", "hyperliquid", "BTC", "prop_mm", "buy",
        Decimal(2), Decimal(50_001), Decimal(50_000), Decimal(50_000),
        Decimal("0.25"), True, fill_ms, fill_ms, {30: Decimal(49_966)},
    )
    cross = replace(maker, fill_id="sample-cross", order_id="sample-cross-order",
                    exec_px=Decimal(50_000), fee_usd=Decimal(0), is_internal_cross=True)
    theme = tenants.WhiteLabelTheme("APEX Offline", "sample", "#112233", "#223344", "#334455")
    license_sample = tenants.TenantLicense(
        "offline-demo", "Synthetic License", tenants.LicenseTier.PROP_DESK, "ACTIVE", 5, 3,
        (), (), ("hyperliquid",), theme,
    )

    with tempfile.TemporaryDirectory(prefix="apex-intel-catalog-") as empty_catalog:
        manifest = data_catalog.build_manifest(Path(empty_catalog))
    manifest["root"] = "offline-sample"
    when = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=now_ms)
    manifest["generated_utc"] = when.isoformat(timespec="milliseconds")
    return {
        "ops_sentinel": ops,
        "telemetry_spine": telemetry,
        "oev_oracle": oracle,
        "multi_exec": _sample_crossing(now_ms, telemetry, oracle),
        "vol_surface": _sample_vol(now_ms),
        "tca_report": tca.build_tca_report([maker, cross], [], now_ms),
        "portfolio_risk": portfolio.build_portfolio_risk_snapshot(accounts, returns, now_ms),
        "onchain_flow": onchain.build_onchain_flow_snapshot(**onchain_inputs),
        "tenant_entitlements": tenants.build_viewer_snapshot([license_sample], now_ms),
        "catalog_manifest": manifest,
    }


def _public_ops() -> dict:
    from apex import ops_sentinel

    report = ops_sentinel.run_sentinel(ledger_dir=None, recon_path=None)
    if all(any(error.startswith(check + ":") for error in report["errors"])
           for check in ("funding_cap", "hip3_oracle")):
        raise ValueError("sentinel public feeds unavailable")
    return report


def _public_telemetry() -> dict:
    from apex import telemetry_spine

    return telemetry_spine.build_snapshot()


def _public_oracle() -> dict:
    from apex import oev_oracle_engine as oev

    quotes, errors = oev.fetch_hyperliquid_quotes(clock=_wall_ms)
    if not quotes:
        raise ValueError("oracle public feeds unavailable")
    return oev.build_oev_snapshot(quotes, [], _wall_ms(), errors=errors)


def refresh_public(snapshots: dict) -> None:
    """Refresh public producers independently, preserving failure as invalid evidence."""
    for name, generator in (
        ("ops_sentinel", _public_ops), ("telemetry_spine", _public_telemetry), ("oev_oracle", _public_oracle),
    ):
        try:
            snapshots[name] = generator()
        except Exception:
            # Upstream public calls and imports can fail independently. Exception
            # details can include paths and request metadata, so omit them.
            snapshots[name] = None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("state"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline-only", action="store_true", help="run synthetic generators without network")
    mode.add_argument("--live-public", action="store_true", help="refresh public feeds and read other saved snapshots")
    parser.add_argument("--out", type=Path, help="summary path (default: STATE_DIR/intel_summary.json)")
    parser.add_argument("--now-ms", type=int, help="evaluation watermark, defaulting to this machine's clock")
    args = parser.parse_args(argv)
    now_ms = args.now_ms
    if now_ms is not None and not 0 <= now_ms <= MAX_NOW_MS:
        parser.error("--now-ms must be a supported nonnegative epoch millisecond")

    if args.offline_only:
        input_mode = "offline-sample"
        now_ms = _wall_ms() if now_ms is None else now_ms
        snapshots = offline_snapshots(now_ms)
    else:
        input_mode = "saved"
        snapshots = load_snapshots(args.state_dir)
        if args.live_public:
            input_mode = "live-public"
            refresh_public(snapshots)
        now_ms = _wall_ms() if now_ms is None else now_ms
    summary = aggregate_institutional_intel(snapshots, now_ms=now_ms, input_mode=input_mode)
    out = args.out if args.out is not None else args.state_dir / "intel_summary.json"
    write_atomic(out, canonical_json(summary) + "\n")

    counts = {status: 0 for status in ("OK", "WARN", "CRIT", "MISSING", "INVALID")}
    for row in summary["upstreams"].values():
        counts[row["status"]] += 1
    print(f"APEX institutional intel | {input_mode} | {summary['defcon']} | risk {summary['risk_score']}/100")
    print(f"Advisory posture | {summary['recommended_posture']}")
    print("Upstreams | " + " ".join(f"{key}={value}" for key, value in counts.items()))
    print("Compound alerts | " + (", ".join(summary["compound_alerts"]) or "none"))
    print(f"Ranked opportunities | {len(summary['opportunities'])} | sha12 {summary['snapshot_sha256'][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
