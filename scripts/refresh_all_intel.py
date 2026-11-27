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
    "sor_plan": "sor_plan.json",
    "liq_squeeze_radar": "liq_squeeze_radar.json",
    "sql_workbench": "sql_workbench.json",
    "prediction_arb": "prediction_arb.json",
    "prime_admin": "prime_admin.json",
    "alpha_combiner": "alpha_combiner.json",
    "regime_detector": "regime_detector.json",
    "compliance_surveillance": "compliance_surveillance.json",
    "treasury_yield": "treasury_yield.json",
    "funding_basis": "funding_basis.json",
    "mm_quoting": "mm_quoting.json",
    "margin_tier": "margin_tier.json",
    "factor_hedge": "factor_hedge.json",
    "venue_sla": "venue_sla.json",
    "counterparty_credit": "counterparty_credit.json",
    "options_hedger": "options_hedger.json",
    # Wave 12-16 zero-capital extraction engines
    "zero_cap_orchestrator": "zero_cap_meta_orchestrator.json",
    "multichain_venue_scorer": "multichain_mev_venues.json",
    "felix_cdp_watcher": "felix_cdp_watcher.json",
    "quiet_day_yield": "quiet_day_yield_extractors.json",
    "sui_ptb_engine": "sui_ptb_engine.json",
    "firepit_preliq_evc": "firepit_preliq_evc.json",
}

_FLOAT_ALLOWED_SNAPSHOTS = frozenset({"sql_workbench"})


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
                (state_dir / filename).read_text(encoding="utf-8"),
                parse_float=float if name in _FLOAT_ALLOWED_SNAPSHOTS else _invalid_number,
                parse_constant=_invalid_number,
                object_pairs_hook=_unique_keys,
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


def _sample_wave7_11_snapshots(now_ms: int, manifest: dict, temp_dir: Path) -> dict:
    """Build synthetic, fresh-as-of-now_ms snapshots for all Wave 7-11 engines."""
    from apex import (
        alpha_combiner_engine as alpha_comb,
        compliance_surveillance as compliance,
        counterparty_credit_engine as cpty,
        factor_hedge_engine as factor_hedge,
        funding_basis_engine as funding_basis,
        liq_squeeze_radar as liq_radar,
        margin_tier_engine as margin_tier,
        mm_quoting_engine as mm_quote,
        options_hedger_engine as opt_hedge,
        prediction_arb_engine as pred_arb,
        regime_detector_engine as regime_det,
        treasury_yield_engine as treasury,
        venue_sla_engine as venue_sla,
    )
    from apex.execution import sor_planner as sor
    from apex.fund import prime_admin_suite as prime_admin

    hour_ms = 3_600_000
    day_ms = 86_400_000

    sor_order = sor.ParentOrder("sample-parent", "BTC", "buy", Decimal(2))
    sor_books = [
        sor.VenueQuoteBook(
            venue, "BTC", ((Decimal(bid), Decimal(3)),), ((Decimal(ask), Decimal(3)),),
            now_ms, Decimal(fee), Decimal(1), Decimal("0.001"), Decimal(1), Decimal(10),
        )
        for venue, bid, ask, fee in (
            ("hyperliquid", 49_999, 50_001, "4.5"),
            ("intafaced", 49_996, 50_004, "7"),
            ("binance", 49_995, 50_005, "5"),
        )
    ]
    liq_markets = [
        liq_radar.PerpMarketState(
            "BTC", "hyperliquid", Decimal(96_000), Decimal(500_000_000), Decimal(800_000_000),
            Decimal("-0.0011"), Decimal("-0.0006"), ts_ms=now_ms,
        ),
        liq_radar.PerpMarketState(
            "ETH", "binance", Decimal(3500), Decimal(200_000_000), Decimal(300_000_000),
            Decimal("0.001"), Decimal("0.0004"), ts_ms=now_ms,
        ),
    ]

    ac_in = alpha_comb.offline_sample_inputs()
    ac_shift = now_ms - alpha_comb.SAMPLE_NOW_MS
    ac_signals = [replace(sig, ts_ms=max(0, sig.ts_ms + ac_shift)) for sig in ac_in["signals"]]
    ac_sig_hist = [{**row, "ts_ms": max(0, row["ts_ms"] + ac_shift)} for row in ac_in["signal_history"]]
    ac_ret_hist = [
        {
            **row,
            "signal_ts_ms": max(0, row["signal_ts_ms"] + ac_shift),
            "realized_ts_ms": max(0, row["realized_ts_ms"] + ac_shift),
        }
        for row in ac_in["forward_return_history"]
    ]

    rd_in = regime_det.offline_sample_inputs()
    rd_shift = now_ms - regime_det.SAMPLE_NOW_MS
    rd_frames = [
        {**frame, "close_ts_ms": max(0, frame["close_ts_ms"] + rd_shift)}
        for frame in rd_in["return_frames"]
    ]

    comp_policy = compliance.FundMandatePolicy("sample-fund", ("FROZEN",), (), Decimal("0.25"), Decimal(1), Decimal(2))
    comp_proposal = compliance.ProposedOrder(
        "sample-proposal", "hyperliquid", "FROZEN", "buy", Decimal(100),
        False, "sample-prop", "sample-mm", max(0, now_ms - 10_000),
    )
    comp_fills = [
        compliance.OrderLifecycleEvent(
            f"sample-fill-{side}", f"sample-order-{side}", "hyperliquid", "BTC",
            f"sample-prop-{side}", "sample-mm", side, "FILL", Decimal(1), Decimal(100), now_ms,
        )
        for side in ("buy", "sell")
    ]

    treasury_venues = [
        treasury.YieldVenue("cash", "Custody cash reserve", "USDC", "T0_INSTANT", "900000", "0", 0, 0, 100, 0, 0, ts_ms=now_ms),
        treasury.YieldVenue("bills", "Tokenized bills", "USYC", "T24_DAY", "50000", "4.5", 5, 20, 40, 86400, 2, ts_ms=now_ms),
        treasury.YieldVenue("lending", "USDC lending", "USDC", "T1_HOURS", "50000", "8", 50, 65, 25, 3600, 3, ts_ms=now_ms),
        treasury.YieldVenue("carry", "Stablecoin carry", "USDE", "T7_LOCKED", "0", "12", 120, 75, 20, 604800, 4, ts_ms=now_ms),
    ]

    fb_quotes = [
        funding_basis.VenueFundingQuote(
            venue, "BTC", cadence, Decimal(rate), Decimal(mark), Decimal(100), Decimal(100),
            Decimal(5_000_000), Decimal(100_000), Decimal(2), Decimal(5), Decimal(3), Decimal("0.2"),
            max(0, now_ms - ago * hour_ms), maturity,
        )
        for venue, cadence, rate, mark, ago, maturity in (
            ("hyperliquid", 1, "0.00018", "101", 1, None),
            ("hyperliquid", 1, "0.00020", "101", 0, None),
            ("binance", 8, "0.00078", "100.2", 8, None),
            ("binance", 8, "0.00080", "100.2", 0, None),
            ("binance", 8, "0", "103", 0, now_ms + 30 * day_ms),
        )
    ]

    mm_book = mm_quote.PublicBookState(
        "BTC", "OFFLINE", Decimal("99.95"), Decimal("100.05"), Decimal(60_000), Decimal(50_000),
        Decimal(".01"), Decimal(".01"), Decimal(100), Decimal(".25"), now_ms, oracle_timestamp_ms=now_ms,
    )
    mm_market = mm_quote._MarketFrame(
        book=mm_book,
        inventory=mm_quote.InventoryState(Decimal(2), Decimal(100), Decimal(5000), Decimal(".75")),
        trades=(mm_quote.PublicTradeBar("BTC", "OFFLINE", now_ms, Decimal(16_000), Decimal(14_000)),),
    )

    fh_step = min(hour_ms, now_ms // 3) if now_ms >= 3 else 0
    fh_epoch = now_ms - 3 * fh_step
    fh_assets, fh_factors = [], []
    for i, (market, carry) in enumerate(((1, 1), (-1, 1), (1, -1), (-1, -1))):
        ts = fh_epoch + i * fh_step
        fh_factors.append(factor_hedge.FactorReturnBar(
            ts, {"BTC_MARKET": Decimal(market) / 100, "FUNDING_CARRY": Decimal(carry) / 1000},
        ))
        fh_assets.append(factor_hedge.AssetReturnBar(ts, {"DEMO": Decimal(2 * market + carry) / 100}))
    fh_positions = [factor_hedge.PositionExposure("DEMO", Decimal(10_000), "sample")]
    fh_hedges = [factor_hedge.HedgeInstrument(
        "BTC-HEDGE", "PAPER", {"BTC_MARKET": Decimal(1), "FUNDING_CARRY": Decimal(0)},
        Decimal(5), Decimal(2), Decimal(30_000), Decimal(30_000), Decimal(10),
    )]

    sla_samples = [
        venue_sla.VenueProbeSample(venue, now_ms, 50, 30, ack, 80, 15, 0, 100, 0, usage, True)
        for venue, ack, usage in (("alpha", 75, 22), ("bravo", 820, 64), ("charlie", 1900, 93))
    ]

    cpty_rows = [
        cpty.CounterpartyTelemetry(
            "Sample stressed CEX", "CEX_CUSTODIAL", 20000, "0.95", 40, 28, 47,
            180, True, 1, 90, now_ms,
        ),
        cpty.CounterpartyTelemetry(
            "Sample self custody", "SELF_CUSTODY_ONCHAIN", 0, "1.10", 100, 0, 0,
            0, False, 5, 0, now_ms,
        ),
        cpty.CounterpartyTelemetry(
            "Sample prime broker", "PRIME_BROKER", 10000, "1.10", 100, 0, 0,
            0, False, 5, 0, now_ms,
        ),
    ]

    seen = max(0, now_ms - 1_000)
    opt_legs = [
        opt_hedge.OptionPositionLeg(
            leg_id, underlying, kind, Decimal(strike), now_ms + hours * hour_ms,
            Decimal(contracts), Decimal(1), Decimal(iv), Decimal(spot),
            Decimal("0.04"), Decimal("0.02"), Decimal(mark), seen,
        )
        for leg_id, underlying, kind, strike, hours, contracts, iv, spot, mark in (
            ("btc-20260103-c100000-short", "BTC", opt_hedge.CALL, "100000", 20, "-5", "0.55", "100000", "1060"),
            ("btc-20260130-p90000-long", "BTC", opt_hedge.PUT, "90000", 668, "3", "0.62", "100000", "1650"),
            ("btc-20260130-c110000-short", "BTC", opt_hedge.CALL, "110000", 668, "-4", "0.58", "100000", "2950"),
            ("eth-20260109-p3900-short", "ETH", opt_hedge.PUT, "3900", 164, "-50", "0.70", "4000", "95"),
        )
    ]
    opt_perps = [opt_hedge.PerpDeltaLeg("btc-perp-hedge", "BTC", Decimal("2"), Decimal("100020"), seen)]
    opt_insts = [
        opt_hedge.HedgeInstrument("BTC", Decimal("0.001"), Decimal("4.5"), Decimal("2"), Decimal("100020"), seen),
        opt_hedge.HedgeInstrument("ETH", Decimal("0.01"), Decimal("4.5"), Decimal("2"), Decimal("4001"), seen),
    ]

    result = {
        "sor_plan": sor.build_sor_plan([sor_order], sor_books, now_ms),
        "liq_squeeze_radar": liq_radar.build_liq_squeeze_snapshot(liq_markets, now_ms),
        "prediction_arb": pred_arb._offline_sample(now_ms=now_ms),
        "prime_admin": prime_admin.build_prime_admin_snapshot(**prime_admin.offline_sample(now_ms)),
        "alpha_combiner": alpha_comb.build_alpha_combiner_snapshot(
            ac_signals, ac_in["vol_by_asset"], ac_in["current_weights"], ac_in["defcon_level"], now_ms,
            signal_history=ac_sig_hist, forward_return_history=ac_ret_hist,
        ),
        "regime_detector": regime_det.build_regime_snapshot(
            rd_frames, now_ms=now_ms,
            funding_dispersion_bp=rd_in["funding_dispersion_bp"],
            spread_mult=rd_in["spread_mult"],
        ),
        "compliance_surveillance": compliance.build_compliance_snapshot(
            comp_policy, Decimal(10_000), {}, {}, [comp_proposal], comp_fills, now_ms,
        ),
        "treasury_yield": treasury.build_treasury_yield_snapshot(treasury_venues, now_ms, {"USDE": "2"}),
        "funding_basis": funding_basis.build_funding_basis_snapshot(fb_quotes, now_ms=now_ms),
        "mm_quoting": mm_quote.build_mm_quoting_snapshot([mm_market], now_ms=now_ms),
        "margin_tier": margin_tier._sample(now_ms),
        "factor_hedge": factor_hedge.build_factor_hedge_snapshot(
            fh_assets, fh_factors, fh_positions, fh_hedges, now_ms=now_ms,
        ),
        "venue_sla": venue_sla.build_venue_sla_snapshot(sla_samples, now_ms=now_ms),
        "counterparty_credit": cpty.build_counterparty_credit_snapshot(
            cpty_rows, now_ms=now_ms, total_fund_nav_usd=100000, defcon="DEFCON_2_SEVERE",
        ),
        "options_hedger": opt_hedge.build_options_hedger_snapshot(opt_legs, opt_perps, opt_insts, now_ms=now_ms),
    }

    # Skip DuckDB SQL workbench gracefully if duckdb / sql_workbench is unavailable in a minimal env.
    try:
        from apex import sql_workbench

        manifest_path = temp_dir / "catalog_manifest.json"
        manifest_path.write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        result["sql_workbench"] = sql_workbench.build_workbench_snapshot(None, manifest_path, now_ms)
    except (ImportError, OSError, ValueError):
        pass

    return result


def _sample_wave12_16_zero_cap_snapshots(now_ms: int) -> dict:
    """Build synthetic, fresh-as-of-now_ms snapshots for all 6 Wave 12-16 zero-capital engines."""
    from apex import (
        felix_cdp_liquidation_watcher as felix_cdp,
        firepit_preliq_evc_engine as firepit_evc,
        multichain_mev_venue_scorer as multichain_scorer,
        quiet_day_yield_extractors as quiet_day,
        sui_ptb_zero_contract_engine as sui_ptb,
        zero_cap_meta_orchestrator as zero_cap_orch,
    )

    return {
        "zero_cap_orchestrator": zero_cap_orch.run_meta_orchestrator(
            **zero_cap_orch.build_offline_sample_inputs(now_ms=now_ms),
        ),
        "multichain_venue_scorer": multichain_scorer.build_venue_scoring_snapshot(now_ms=now_ms),
        "felix_cdp_watcher": felix_cdp.build_offline_watcher_report(now_ms=now_ms),
        "quiet_day_yield": quiet_day.evaluate_quiet_day_suite(
            quiet_day.sample_quiet_day_snapshot(now_ms=now_ms),
            now_ms=now_ms,
        ),
        "sui_ptb_engine": sui_ptb.evaluate_sui_ptb_suite(
            sui_ptb.build_offline_sample_snapshot(now_ms=now_ms),
            now_ms=now_ms,
        ),
        "firepit_preliq_evc": firepit_evc.evaluate_hidden_gems_suite(
            firepit_evc.sample_hidden_gems_snapshot(now_ms=now_ms),
            now_ms=now_ms,
        ),
    }


def offline_snapshots(now_ms: int) -> dict:
    """Run all institutional producers using in-memory synthetic inputs and no network."""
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
        catalog_dir = Path(empty_catalog)
        manifest = data_catalog.build_manifest(catalog_dir)
        manifest["root"] = "offline-sample"
        when = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=now_ms)
        manifest["generated_utc"] = when.isoformat(timespec="milliseconds")
        wave7_11 = _sample_wave7_11_snapshots(now_ms, manifest, catalog_dir)
    snapshots = {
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
    snapshots.update(wave7_11)
    snapshots.update(_sample_wave12_16_zero_cap_snapshots(now_ms))
    return snapshots


def write_snapshots_atomic(state_dir: Path, snapshots: dict) -> list[str]:
    """Atomically persist all generated engine snapshots into state_dir."""
    from apex.vol_surface_engine import snapshot_json as vol_snapshot_json

    written = []
    for name, filename in SNAPSHOT_FILES.items():
        if name not in snapshots or snapshots[name] is None:
            continue
        doc = snapshots[name]
        if name == "vol_surface":
            wire = vol_snapshot_json(doc)
        else:
            wire = canonical_json(doc, ensure_ascii=name != "tenant_entitlements")
        write_atomic(state_dir / filename, wire + "\n")
        written.append(filename)
    return written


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
    mode.add_argument("--offline-only", "--sample", dest="offline_only", action="store_true",
                      help="run synthetic generators without network")
    mode.add_argument("--live-public", action="store_true", help="refresh public feeds and read other saved snapshots")
    parser.add_argument("--out", type=Path, help="summary path (default: STATE_DIR/intel_summary.json)")
    parser.add_argument("--now-ms", type=int, help="evaluation watermark, defaulting to this machine's clock")
    parser.add_argument("--write-snapshots", action="store_true",
                        help="in --offline-only mode, also atomically write each engine snapshot to STATE_DIR")
    args = parser.parse_args(argv)
    now_ms = args.now_ms
    if now_ms is not None and not 0 <= now_ms <= MAX_NOW_MS:
        parser.error("--now-ms must be a supported nonnegative epoch millisecond")

    if args.offline_only:
        input_mode = "offline-sample"
        now_ms = _wall_ms() if now_ms is None else now_ms
        snapshots = offline_snapshots(now_ms)
        if args.write_snapshots:
            write_snapshots_atomic(args.state_dir, snapshots)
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
