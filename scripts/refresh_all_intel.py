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
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.intel_aggregator import (  # noqa: E402
    MAX_NOW_MS,
    OFFLINE_FIXTURE_ORIGIN,
    SnapshotSet,
    aggregate_institutional_intel,
    canonical_json,
)
from scripts.run_portfolio_multi_exec import write_atomic  # noqa: E402

# W35-E provenance sidecar: which saved engine files are offline fixtures, bound to the exact bytes written.
PROVENANCE_FILE = "intel_snapshot_provenance.json"
PROVENANCE_SCHEMA = "apex.intel_snapshot_provenance.v1"
LIVE_REFRESH_STATUS_FILE = "intel_live_refresh_status.json"
LIVE_REFRESH_STATUS_SCHEMA = "apex.intel_live_refresh_status.v1"
TUESDAY_GOLIVE_FILE = "tuesday_golive.json"
ORIGIN_LIVE_PUBLIC = "live_public"
ORIGIN_SAVED = "saved_producer"
# Live-public adapters in apex.live_public_feeds -> intel feed names. `venue_sla` is deliberately absent:
# its REST-only probes carry no websocket/order-path evidence, so the engine opens every circuit by
# design; scoring it would turn "order path unmeasured" into a guaranteed EXECUTION_SLA freeze.
LIVE_FEED_ADAPTERS = (
    ("vol", "vol_surface"), ("onchain", "onchain_flow"), ("tca", "tca_report"),
    ("funding_basis", "funding_basis"), ("liq_squeeze", "liq_squeeze_radar"),
    ("mm_quoting", "mm_quoting"), ("sor", "sor_plan"),
)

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
    # Wave 21 Master Strategy desk feeds
    "usd_rate_map": "usd_rate_map.json",
    "meme_shield_desk": "meme_shield_desk.json",
    "liq_oracle_desk": "liq_oracle_desk.json",
    "ground_truth_desk": "ground_truth_desk.json",
    "weather_markets": "weather_markets.json",
    # Wave 27 Solana speed stack / LaserStream relay telemetry
    "solana_speed_stack": "solana_speed_stack.json",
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


def _strict_snapshot(name: str, text: str):
    return json.loads(
        text,
        parse_float=float if name in _FLOAT_ALLOWED_SNAPSHOTS else _invalid_number,
        parse_constant=_invalid_number,
        object_pairs_hook=_unique_keys,
    )


def _text_sha256(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _load_provenance(state_dir: Path) -> dict:
    """Fixture wire digests from the sidecar; any unreadable or tampered sidecar means no fixtures."""
    try:
        doc = _strict_snapshot(PROVENANCE_FILE, (state_dir / PROVENANCE_FILE).read_text(encoding="utf-8"))
        body = {key: value for key, value in doc.items() if key != "snapshot_sha256"}
        if (doc.get("schema") != PROVENANCE_SCHEMA or doc.get("snapshot_sha256") != _text_sha256(canonical_json(body))
                or not isinstance(doc.get("feeds"), dict)):
            return {}
        return {
            name: row["wire_sha256"] for name, row in doc["feeds"].items()
            if name in SNAPSHOT_FILES and isinstance(row, dict) and row.get("origin") == OFFLINE_FIXTURE_ORIGIN
            and isinstance(row.get("wire_sha256"), str)
        }
    except (OSError, ValueError, RecursionError, AttributeError, TypeError):
        return {}


def load_snapshots(state_dir: Path) -> SnapshotSet:
    """Read known files only. Keep unreadable files distinct from absent ones.

    A file is an offline fixture only while its exact text still matches the provenance sidecar;
    a producer that later rewrites the file makes it live evidence again.
    """
    fixture_digests = _load_provenance(state_dir)
    snapshots, fixtures = {}, []
    for name, filename in SNAPSHOT_FILES.items():
        try:
            text = (state_dir / filename).read_text(encoding="utf-8")
            snapshots[name] = _strict_snapshot(name, text)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            snapshots[name] = None
            continue
        if fixture_digests.get(name) == _text_sha256(text):
            fixtures.append(name)
    return SnapshotSet(snapshots, offline_fixture_feeds=fixtures)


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


def _sample_meme_shield_desk(now_ms: int) -> dict:
    """Run deterministic Meme Shield + ShadowRunner replay and emit a stamped snapshot."""
    from apex import meme_desk as md
    from apex import meme_shield as ms
    from apex.meme_desk import shadow_runner as sr

    t0 = max(0, now_ms - 10_000)
    t1 = max(t0 + 400, now_ms - 5_000)
    t2 = max(t1 + 400, now_ms)
    s0, s1, s2 = ms.Stamp(100, t0, 0), ms.Stamp(101, t1, 0), ms.Stamp(105, t2, 0)

    clean_launch = ms.Launch(
        s0, "create-clean", "CLEAN_MEME", "clean_dev", Decimal("1000000"),
        venue="pump.fun", chain="solana", earlier_success=True,
        metadata_quality=Decimal("0.92"), socials_present=True,
    )
    clean_events = (
        ms.Authority(s0, "auth-clean", mint_live=False, freeze_live=False, lp_locked=True),
        ms.Liquidity(s0, "liq-clean", fdv=Decimal("400000"), real_liquidity=Decimal("100000")),
        ms.Buy(s0, "dev-buy-clean", "clean_dev", Decimal("40000")),
    )
    clean_view_0 = ms.ShieldSnapshot(clean_launch, s0, clean_events, complete=True)
    clean_view_1 = ms.ShieldSnapshot(clean_launch, s1, clean_events, complete=True)
    clean_view_2 = ms.ShieldSnapshot(clean_launch, s2, clean_events, complete=True)

    rug_launch = ms.Launch(
        s0, "create-rug", "KIMCHI_RUG", "rug_dev", Decimal("1000000"),
        venue="pump.fun", chain="solana", earlier_success=False,
        metadata_quality=Decimal("0.20"), socials_present=False,
    )
    rug_events = (
        ms.Authority(s0, "auth-rug", mint_live=True, freeze_live=False, lp_locked=False),
        ms.Buy(ms.Stamp(100, t0, 1), "rug-self-buy", "rug_dev", Decimal("790000")),
        ms.Liquidity(s0, "liq-rug", fdv=Decimal("21500000"), real_liquidity=Decimal("1300000")),
    )
    rug_view = ms.ShieldSnapshot(rug_launch, s2, rug_events, factory_seeds=("rug_dev",), complete=True)

    clean_report = ms.evaluate_exit_triggers(clean_view_2)
    rug_report = ms.evaluate_exit_triggers(rug_view)

    clean_mkt = clean_launch.instrument
    q_entry = sr.ExecutableQuote(
        s1, "q-entry", bid=Decimal("0.00098"), ask=Decimal("0.00100"),
        bid_depth=Decimal("5000"), ask_depth=Decimal("5000"), lot_size=Decimal("1"),
        priority_fee_sol=Decimal("0.001"), jito_tip_sol=Decimal("0.005"),
        venue_fee_fraction=Decimal("0.01"), buy_impact_fraction=Decimal("0.005"),
        sell_impact_fraction=Decimal("0.005"),
    )
    q_tp = sr.ExecutableQuote(
        s2, "q-tp", bid=Decimal("0.00220"), ask=Decimal("0.00225"),
        bid_depth=Decimal("5000"), ask_depth=Decimal("5000"), lot_size=Decimal("1"),
        priority_fee_sol=Decimal("0.001"), jito_tip_sol=Decimal("0.002"),
        venue_fee_fraction=Decimal("0.01"), buy_impact_fraction=Decimal("0.005"),
        sell_impact_fraction=Decimal("0.005"),
    )
    runner = sr.replay((
        sr.ReplayBatch(t0, (sr.MarketTick(clean_mkt, clean_view_0),)),
        sr.ReplayBatch(t1, (sr.MarketTick(clean_mkt, clean_view_1, quote=q_entry),)),
        sr.ReplayBatch(t2, (sr.MarketTick(clean_mkt, clean_view_2, quote=q_tp, graduated=True),)),
    ))
    rsum = runner.summary()
    body = {
        "schema": "apex.meme_desk.v1",
        "paper_shadow_only": md.PAPER_SHADOW_ONLY,
        "live_order_capable": md.LIVE_ORDER_CAPABLE,
        "meme_desk_live_armed": md.MEME_DESK_LIVE_ARMED,
        "now_ms": now_ms,
        "summary": {
            "net_sol": str(rsum["net_sol"].quantize(Decimal("0.000001"))),
            "control_net_sol": str(rsum["control_net_sol"].quantize(Decimal("0.000001"))),
            "matched_pairs": rsum["matched_pairs"],
            "open_positions": rsum["open_positions"],
            "pending_entries": rsum["pending_entries"],
            "missed_entries": rsum["missed_entries"],
            "consecutive_losses": rsum["consecutive_losses"],
            "killed": rsum["killed"],
            "clean_launches_passed": 1 if clean_report.allowed else 0,
            "rug_launches_blocked": 1 if not rug_report.allowed else 0,
            "factory_blacklist_count": max(1, len(runner.factory_blacklist)),
            "shield_checks_count": 12,
            "active_modules": ["M1", "M2", "M3", "M4", "M5", "M7", "M8", "M9", "M10"],
        },
        "shield_evaluations": [
            {
                "asset": clean_launch.asset,
                "venue": clean_launch.venue,
                "score": clean_report.score,
                "allowed": clean_report.allowed,
                "exit_required": clean_report.exit_required,
                "flag_count": len(clean_report.flags),
            },
            {
                "asset": rug_launch.asset,
                "venue": rug_launch.venue,
                "score": rug_report.score,
                "allowed": rug_report.allowed,
                "exit_required": rug_report.exit_required,
                "flag_count": len(rug_report.flags),
            },
        ],
    }
    body["snapshot_sha256"] = sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return body


def _sample_master_strategy_snapshots(now_ms: int) -> dict:
    """Build synthetic, fresh-as-of-now_ms snapshots for all 5 Wave 21 Master Strategy feeds."""
    from apex import weather_markets as wx
    from apex.ground_truth import thermal_and_onchain as gt
    from apex.liq_desk import cascade_and_radar as liq
    from apex.rates import usd_rate_map

    liq_frame = liq.build_offline_sample_timeline(base_now_ms=now_ms)[0]
    liq_snap = liq._canonicalize(liq.evaluate_liq_desk_snapshot(
        liq_frame["positions"],
        liq_frame["market"],
        liq_frame["now_ms"],
        oracle_states=liq_frame["oracle_states"],
        fade_side=liq_frame["fade_side"],
    ))

    gt_frame = gt.build_offline_sample_timeline(base_ts_ms=now_ms)[0]
    gt_snap = gt._canonicalize(gt.evaluate_ground_truth_snapshot(
        gt_frame["decision_ts_ms"],
        sites=gt_frame["sites"],
        thermal_observations=gt_frame["thermal_observations"],
        grid_signals=gt_frame["grid_signals"],
        unlock_inflows=gt_frame["unlock_inflows"],
        miner_snapshots=gt_frame["miner_snapshots"],
        stablecoin_mints=gt_frame["stablecoin_mints"],
        protocol_revenues=gt_frame["protocol_revenues"],
        cex_withdrawals=gt_frame["cex_withdrawals"],
    ))

    wx_frame = wx.build_offline_sample_timeline(base_ts_ms=now_ms)[0]
    wx_snap = wx._canonicalize(wx.evaluate_daily_weather_slate(
        [(wx_frame["market"], wx_frame["forecasts"])],
        wx_frame["decision_ts_ms"],
    ))

    return {
        "usd_rate_map": usd_rate_map.build_offline_sample_snapshot(now_ms=now_ms),
        "meme_shield_desk": _sample_meme_shield_desk(now_ms),
        "liq_oracle_desk": liq_snap,
        "ground_truth_desk": gt_snap,
        "weather_markets": wx_snap,
    }


def _sample_solana_speed_stack(now_ms: int) -> dict:
    """Deterministic, synthetic Solana speed-stack snapshot (apex.solana_speed_stack.v1).

    Every value is a placeholder shaped like a healthy relay: nothing here is measured. It carries no RPC URL,
    API key or wallet address and both zero-invariants (golden replay, Drift executions) hold.
    """
    body = {
        "schema": "apex.solana_speed_stack.v1",
        "paper_shadow_only": True,
        "live_order_capable": False,
        "now_ms": now_ms,
        "relay": {
            "p50_ms": "11.4",
            "p95_ms": "23.9",
            "p99_ms": "38.2",
            "peak_rss_mb": "312.5",
            "queue_depth_slope": "-0.02",
            "exact_quote_cache_hit_rate_pct": "91.7",
        },
        "thirty_min_benchmark_gate": {"verdict": "GO", "blockers": []},
        "golden_replay_mismatches": 0,
        "kamino_real_flash_fee_bps": "0.1",
        "unsigned_sim_pass_rate_pct": "97.5",
        "drift_blocked_count": 4,
        "drift_executed_count": 0,
        "rust_hot_path_status": {
            "meme_shield": "RUST_ACTIVE",
            "jito_ev": "RUST_ACTIVE",
            "hl_alo": "PYTHON_FALLBACK",
            "solana_amm": "RUST_ACTIVE",
        },
    }
    body["content_sha256"] = sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return body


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
    snapshots.update(_sample_master_strategy_snapshots(now_ms))
    snapshots["solana_speed_stack"] = _sample_solana_speed_stack(now_ms)
    # Every entry is synthetic: mark it, so a live-public roll-up never scores a sample drill as live.
    return SnapshotSet(snapshots, offline_fixture_feeds=snapshots.keys())


def _snapshot_wire(name: str, doc) -> str:
    from apex.vol_surface_engine import snapshot_json as vol_snapshot_json

    if name == "vol_surface":
        return vol_snapshot_json(doc)
    return canonical_json(doc, ensure_ascii=name != "tenant_entitlements")


def write_snapshots_atomic(state_dir: Path, snapshots: dict) -> list[str]:
    """Atomically persist all generated engine snapshots into state_dir.

    Also writes the provenance sidecar (not counted in the returned list) recording which files are
    offline fixtures, each bound to the sha256 of the exact text written.
    """
    fixtures = snapshots.offline_fixture_feeds if isinstance(snapshots, SnapshotSet) else frozenset()
    written, provenance = [], {}
    for name, filename in SNAPSHOT_FILES.items():
        if name not in snapshots or snapshots[name] is None:
            continue
        text = _snapshot_wire(name, snapshots[name]) + "\n"
        write_atomic(state_dir / filename, text)
        written.append(filename)
        provenance[name] = {"file": filename, "wire_sha256": _text_sha256(text),
                            "origin": OFFLINE_FIXTURE_ORIGIN if name in fixtures else ORIGIN_SAVED}
    if written:
        body = {"schema": PROVENANCE_SCHEMA, "paper_shadow_only": True, "live_order_capable": False,
                "feeds": provenance}
        write_atomic(state_dir / PROVENANCE_FILE,
                     canonical_json({**body, "snapshot_sha256": _text_sha256(canonical_json(body))}) + "\n")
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


def _safe_reason(exc: BaseException) -> str:
    # Exception text can carry paths, URLs or request metadata; only the type name leaves this process.
    return type(exc).__name__[:64]


def _public_feed_snapshots(*, transport, clock, timeout_s: float, status: dict) -> dict:
    """Verified live snapshots from the apex.live_public_feeds adapters, in their saved wire form."""
    from apex import live_public_feeds as lpf

    out = {}
    for feed, name in LIVE_FEED_ADAPTERS:
        try:
            result = lpf.ADAPTERS[feed](transport=transport, clock=clock, timeout_s=timeout_s)
            # Same gate as run_live_feeds() applies before it writes a file.
            if not result.valid or not lpf._snapshot_verified(feed, result.snapshot):
                status[name] = {"origin": "unavailable", "reason": "invalid_live_snapshot",
                                "error_count": len(result.errors)}
                continue
            out[name] = _strict_snapshot(name, lpf.snapshot_text(feed, result.snapshot))
            status[name] = {"origin": ORIGIN_LIVE_PUBLIC, "error_count": len(result.errors),
                            "unmeasured": list(result.unmeasured)}
        except Exception as exc:  # one adapter never stops the others
            status[name] = {"origin": "unavailable", "reason": _safe_reason(exc)}
    return out


def _public_recorder_snapshots(*, transport, clock, timeout_s: float, status: dict) -> dict:
    """R1 rate map, I2 weather and G2 ground truth through apex.live_recorders_suite (dry run, no writes)."""
    from apex import live_recorders_suite as recorders

    out = {}
    for name, record in (("usd_rate_map", recorders.record_usd_rate_map),
                         ("weather_markets", recorders.record_weather_markets),
                         ("ground_truth_desk", recorders.record_ground_truth_and_flows)):
        try:
            kwargs = {"clock": clock, "out_dir": None, "data_dir": None, "timeout_s": timeout_s, "dry_run": True}
            if transport is not None:
                kwargs["transport"] = transport
            result = record(**kwargs)
            doc = result.get("snapshot") if result.get("valid") else None
            if name == "ground_truth_desk" and isinstance(doc, dict):
                doc = doc.get("ground_truth_snapshot")
            if not isinstance(doc, dict) or not doc.get("schema"):
                codes = [str(row.get("code") or "")[:48] for row in (result.get("errors") or [])[:3]
                         if isinstance(row, dict)]
                status[name] = {"origin": "unavailable", "reason": "recorder_degraded", "codes": codes}
                continue
            out[name] = doc
            row = {"origin": ORIGIN_LIVE_PUBLIC, "error_count": len(result.get("errors") or [])}
            for key in ("skipped_counts", "skipped_unmatched_cities"):
                if result.get(key):
                    row[key] = result[key]
            status[name] = row
        except Exception as exc:
            status[name] = {"origin": "unavailable", "reason": _safe_reason(exc)}
    return out


def _venue_rest_probes(*, transport, clock, timeout_s: float) -> dict:
    """Measured public REST health per venue (diagnostic only; never scored, see LIVE_FEED_ADAPTERS)."""
    from apex import live_public_feeds as lpf

    try:
        result = lpf.fetch_venue_sla_snapshot(transport=transport, clock=clock, timeout_s=timeout_s)
        return {"status": "MEASURED", "rest_probes": result.extra.get("rest_probes", {}),
                "unmeasured": list(result.unmeasured)}
    except Exception as exc:
        return {"status": "UNAVAILABLE", "reason": _safe_reason(exc)}


def refresh_tuesday_golive(state_dir: Path, now_ms: int, *, repo_root: Path = ROOT) -> dict:
    """Read-only Tuesday go-live preflight (repo + state file audit; no network, arms nothing)."""
    from apex import tuesday_golive_preflight as golive

    snapshot = golive.build_tuesday_golive_snapshot(repo_root, now_ms=now_ms)
    if not golive.verify_tuesday_golive_snapshot(snapshot):
        raise ValueError("tuesday_golive snapshot failed self-verification")
    golive._write_snapshot_atomic(Path(state_dir) / TUESDAY_GOLIVE_FILE, snapshot)
    return {"status": "REFRESHED", "now_ms": now_ms, "verdict": snapshot["summary"]["overall_verdict"],
            "content_sha256": snapshot["content_sha256"]}


def _newest_live_ms(docs: dict) -> int:
    from apex.intel_aggregator import _FEEDS

    newest = 0
    for name, doc in docs.items():
        if isinstance(doc, dict) and name in _FEEDS and not _FEEDS[name].clock_in_summary:
            value = doc.get(_FEEDS[name].clock)
            if type(value) is int and value > newest:
                newest = value
    return newest


def refresh_live_public_parity(state_dir: Path, *, now_ms: int | None = None, timeout_s: float = 8.0,
                               transport=None, clock=None, recorder_transport=None,
                               repo_root: Path = ROOT, golive: bool = True) -> tuple[SnapshotSet, int, dict]:
    """Full live-public refresh with the same coverage as the master app.

    Order of precedence per feed: verified live public data > a saved producer file (still fails closed
    when stale or corrupt) > a fresh offline fixture marked as such (scored SIMULATED, never as live).
    The three core public producers keep their fail-closed rule: a failed refresh is INVALID evidence.
    """
    from apex import live_public_feeds as lpf

    transport = lpf.urllib_transport if transport is None else transport
    clock = _wall_ms if clock is None else clock
    status: dict = {}
    saved = load_snapshots(state_dir)
    live: dict = {}
    for name, generator in (("ops_sentinel", _public_ops), ("telemetry_spine", _public_telemetry),
                            ("oev_oracle", _public_oracle)):
        try:
            live[name] = generator()
            status[name] = {"origin": ORIGIN_LIVE_PUBLIC}
        except Exception as exc:
            live[name] = None
            status[name] = {"origin": "unavailable", "reason": _safe_reason(exc)}
    live.update(_public_feed_snapshots(transport=transport, clock=clock, timeout_s=timeout_s, status=status))
    live.update(_public_recorder_snapshots(transport=recorder_transport, clock=clock, timeout_s=timeout_s,
                                           status=status))
    venue_probes = _venue_rest_probes(transport=transport, clock=clock, timeout_s=timeout_s)

    # Like the master app: the watermark is never behind any live source, so live docs are never "future".
    final_ms = now_ms if now_ms is not None else max(_wall_ms(), _newest_live_ms(live))
    merged = offline_snapshots(final_ms)
    for name, doc in saved.items():
        if name not in saved.offline_fixture_feeds and name not in live:
            merged[name] = doc
            status.setdefault(name, {"origin": ORIGIN_SAVED})
    for name, doc in live.items():
        merged[name] = doc
    for name in merged.offline_fixture_feeds:
        status.setdefault(name, {"origin": OFFLINE_FIXTURE_ORIGIN})

    report = {"feeds": dict(sorted(status.items())), "venue_rest_probes": venue_probes}
    if golive:
        try:
            report["tuesday_golive"] = refresh_tuesday_golive(state_dir, final_ms, repo_root=repo_root)
        except Exception as exc:
            report["tuesday_golive"] = {"status": "FAILED", "reason": _safe_reason(exc)}
    return merged, final_ms, report


def _write_live_refresh_status(state_dir: Path, now_ms: int, report: dict, summary: dict) -> None:
    body = {
        "schema": LIVE_REFRESH_STATUS_SCHEMA, "paper_shadow_only": True, "live_order_capable": False,
        "now_ms": now_ms, "defcon": summary["defcon"], "risk_score": summary["risk_score"],
        "intel_summary_sha256": summary["snapshot_sha256"], **report,
    }
    write_atomic(state_dir / LIVE_REFRESH_STATUS_FILE, json.dumps(body, sort_keys=True, separators=(",", ":"),
                                                                  ensure_ascii=True, allow_nan=False,
                                                                  default=str) + "\n")


_MODES = {"saved": "saved", "live-public": "live-public", "sample": "offline-sample",
          "offline-sample": "offline-sample", "demo": "offline-sample"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("state"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline-only", "--sample", dest="offline_only", action="store_true",
                      help="run synthetic generators without network")
    mode.add_argument("--live-public", action="store_true",
                      help="refresh the three core public producers and read other saved snapshots")
    mode.add_argument("--mode", choices=sorted(_MODES),
                      help="saved | sample/demo (= --offline-only) | live-public: full live-public parity "
                           "(core producers + live_public_feeds adapters + R1/I2/G2 recorders + read-only "
                           "tuesday_golive preflight; offline fixtures shown as SIMULATED, never scored)")
    parser.add_argument("--out", type=Path, help="summary path (default: STATE_DIR/intel_summary.json)")
    parser.add_argument("--now-ms", type=int, help="evaluation watermark, defaulting to this machine's clock")
    parser.add_argument("--timeout-s", type=float, default=8.0, help="per-request timeout for --mode live-public")
    parser.add_argument("--write-snapshots", action="store_true",
                        help="in --offline-only or --mode live-public, also atomically write each engine "
                             "snapshot (and its provenance sidecar) to STATE_DIR")
    args = parser.parse_args(argv)
    now_ms = args.now_ms
    if now_ms is not None and not 0 <= now_ms <= MAX_NOW_MS:
        parser.error("--now-ms must be a supported nonnegative epoch millisecond")
    selected = _MODES[args.mode] if args.mode else None
    parity_report = None

    if args.offline_only or selected == "offline-sample":
        input_mode = "offline-sample"
        now_ms = _wall_ms() if now_ms is None else now_ms
        snapshots = offline_snapshots(now_ms)
        if args.write_snapshots:
            write_snapshots_atomic(args.state_dir, snapshots)
    elif selected == "live-public":
        input_mode = "live-public"
        snapshots, now_ms, parity_report = refresh_live_public_parity(
            args.state_dir, now_ms=now_ms, timeout_s=args.timeout_s,
        )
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
    if parity_report is not None:
        _write_live_refresh_status(args.state_dir, now_ms, parity_report, summary)

    counts = {status: 0 for status in ("OK", "WARN", "CRIT", "MISSING", "INVALID", "SIMULATED")}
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
