"""Deterministic End-to-End Multi-Venue Chaos & Paper-Marathon Pre-Live Certification Harness.

Why this module exists:
- Before any operator ever arms live capital on APEX, the ENTIRE interconnected execution,
  idempotency, rate-limit, orderbook-veto, wallet-aggregation, risk-officer, and static-security
  stack must pass repeatable chaos drills strictly offline with zero live orders, zero network
  sockets, and zero disk pollution.
- Formal state-transition, crash/disconnect recovery, concurrency, and mathematical specs live in
  `docs/pending/PAPER_MARATHON_DRILL_SPEC.md` (per `docs/GROUND_TRUTH.md` §0, §4, and §6).

Usage:
    python -m apex.ops_paper_marathon
    python -m apex.ops_paper_marathon --json
    python -m apex.ops_paper_marathon --root /path/to/repo --seed 42 --json
"""
from __future__ import annotations

import argparse
import copy
from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import Enum
import json
import math
from pathlib import Path
import random
import re
import tempfile
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from apex import security_audit
from apex import venue_profiles as vp
from apex.desk import ccxt_universe as cu
from apex.desk import cex_adapters as ca
from apex.desk import intafaced_adapter as ia
from apex.desk import risk as desk_risk
from apex.desk import venue_spine as vs

SCHEMA_VERSION = "1.0"

DRILL_IDS: Tuple[str, ...] = (
    "DRILL_1_NORMAL_MULTI_VENUE_CYCLE",
    "DRILL_2_TIMEOUT_AFTER_ACCEPT_IDEMPOTENCY",
    "DRILL_3_HTTP_429_RATE_LIMIT_ISOLATION",
    "DRILL_4_STALE_AND_CROSSED_BOOK_VETO",
    "DRILL_5_FLASH_CRASH_MARGIN_AND_HALT",
    "DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE",
)

OFFLINE_SCOPE_NOTICE = (
    "Offline deterministic certification only; passing 6/6 drills proves software safety "
    "invariants in simulation and static analysis and NEVER authorizes live orders, mainnet "
    "arming, or live risk-limit changes."
)


# ------------------------------------------------------------------------------------------------ data models
@dataclass(frozen=True)
class DrillResult:
    """Outcome and deterministic evidence record for one pre-live certification drill."""

    drill_id: str
    name: str
    passed: bool
    duration_ms: float
    assertions_checked: int
    evidence: Dict[str, Any]
    failure_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(asdict(self))


class _LogicalClock:
    """Deterministic logical millisecond clock (never reads wall-clock time)."""

    def __init__(self, start_ms: int) -> None:
        self.now_ms = int(start_ms)

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, dt_ms: int) -> int:
        if dt_ms < 0:
            raise ValueError("dt_ms must be non-negative")
        self.now_ms += int(dt_ms)
        return self.now_ms


class _DrillRecorder:
    """Tracks every checked invariant and structured evidence inside a single drill."""

    def __init__(self) -> None:
        self.assertions_checked: int = 0
        self.evidence: Dict[str, Any] = {}

    def check(self, condition: bool, message: str) -> None:
        self.assertions_checked += 1
        if not condition:
            raise AssertionError(message)


class _NonSimulatedProbeExchange:
    """Offline mock mimicking a real non-simulated CCXT exchange (`is_simulated=False`) for Drill 6.

    Contains zero network code, zero URLs, and zero credentials. Exists solely to prove
    that `UniversalCcxtAdapter` refuses non-simulated order submission when `paper_only=True`
    or when withdrawal capability is enabled/unverified.
    """

    id = "binance"
    rateLimit = 50
    is_simulated = False
    has = {
        "createOrder": True,
        "cancelOrder": True,
        "fetchOrder": True,
        "fetchOpenOrders": True,
        "fetchBalance": True,
        "fetchPositions": True,
        "fetchMyTrades": True,
        "fetchL2OrderBook": True,
    }
    markets = {
        "BTC/USDT:USDT": {
            "symbol": "BTC/USDT:USDT",
            "base": "BTC",
            "quote": "USDT",
            "settle": "USDT",
            "contractSize": 1.0,
            "precision": {"price": 0.1, "amount": 0.001},
            "limits": {"cost": {"min": 10.0}},
        }
    }

    def __init__(self, api_key_permissions: Optional[Mapping[str, Any]] = None) -> None:
        self.options: Dict[str, Any] = {}
        self.api_key_permissions: Optional[Dict[str, Any]] = (
            dict(api_key_permissions) if api_key_permissions is not None else None
        )
        self.create_order_calls: int = 0

    def describe(self) -> Dict[str, Any]:
        return {"id": self.id, "name": "BinanceProbe", "has": dict(self.has), "rateLimit": self.rateLimit}

    def price_to_precision(self, symbol: str, price: float) -> str:
        return f"{round(float(price), 1):.1f}"

    def amount_to_precision(self, symbol: str, amount: float) -> str:
        return f"{round(float(amount), 3):.3f}"

    def create_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: str,
        price: str,
        params: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        self.create_order_calls += 1
        return {
            "id": f"probe-{self.create_order_calls}",
            "clientOrderId": (params or {}).get("clientOrderId"),
            "symbol": symbol,
            "side": side,
            "amount": float(amount),
            "filled": float(amount),
            "remaining": 0.0,
            "price": float(price),
            "average": float(price),
            "status": "closed",
        }


class _NonFakeCexTransportStub:
    """Offline non-fake stub used in Drill 6 to verify ProfiledCexAdapter's paper_only=True guard."""

    is_fake = False


class _LiveIntafacedTransportStub:
    """Offline stub with is_live=True used in Drill 6 to verify IntafacedVenueAdapter's paper guard."""

    is_live = True


# ------------------------------------------------------------------------------------------------ helpers
def _json_safe(obj: Any) -> Any:
    """Convert nested structures to strict RFC-8259 JSON-compatible Python primitives (no NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"non-finite float cannot be serialized to strict RFC-8259 JSON: {obj!r}")
        return obj
    if isinstance(obj, Decimal):
        val = float(obj)
        if not math.isfinite(val):
            raise ValueError(f"non-finite Decimal cannot be serialized to strict RFC-8259 JSON: {obj!r}")
        return val
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(item) for item in obj]
    if isinstance(obj, set):
        return [_json_safe(item) for item in sorted(obj, key=str)]
    return str(obj)


def _contains_key_recursive(obj: Any, forbidden_keys: Sequence[str]) -> bool:
    """Return True if any mapping key at any depth matches a forbidden key (case-insensitive)."""
    targets = {k.lower() for k in forbidden_keys}
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if str(k).lower() in targets or _contains_key_recursive(v, forbidden_keys):
                return True
        return False
    if isinstance(obj, (list, tuple)):
        return any(_contains_key_recursive(item, forbidden_keys) for item in obj)
    return False


def _base_clock_ms(seed: int) -> int:
    return 1_760_000_000_000 + (abs(int(seed)) % 100_000) * 1_000


def _execute_drill(
    drill_id: str,
    name: str,
    fn: Callable[[_DrillRecorder, Path], None],
) -> DrillResult:
    """Run one drill in an isolated TemporaryDirectory and capture honest pass/fail telemetry."""
    rec = _DrillRecorder()
    t0 = time.perf_counter()
    passed = False
    failure_reason: Optional[str] = None
    try:
        with tempfile.TemporaryDirectory(prefix=f"apex-{drill_id.lower()}-") as tmp:
            fn(rec, Path(tmp))
        passed = True
    except AssertionError as exc:
        failure_reason = str(exc) or "invariant_assertion_failed"
    except Exception as exc:
        failure_reason = f"{type(exc).__name__}: {exc}"
    duration_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 3)
    return DrillResult(
        drill_id=drill_id,
        name=name,
        passed=passed,
        duration_ms=duration_ms,
        assertions_checked=rec.assertions_checked,
        evidence=_json_safe(rec.evidence),
        failure_reason=failure_reason,
    )


# ------------------------------------------------------------------------------------------------ Drill 1
def _drill_1_normal_multi_venue_cycle(rec: _DrillRecorder, tmpdir: Path, seed: int) -> None:
    """Clean 6-venue paper execution, exact fee/precision accounting, and consolidated wallet aggregation."""
    rng = random.Random(int(seed))
    clock = _LogicalClock(_base_clock_ms(seed))
    # Deterministic minor mid jitter within +/-0.4% so identical seeds are exact and varied seeds remain realistic.
    btc_mid = round(65_000.0 * (1.0 + rng.uniform(-0.004, 0.004)), 1)
    eth_mid = round(3_200.0 * (1.0 + rng.uniform(-0.004, 0.004)), 2)

    # 1. Pre-trade approval through APEX Risk Officer (desk/risk.py)
    risk_decision = desk_risk.review(
        targets={"BTC": 0.18, "ETH": 0.08},
        current={},
        equity=240_000.0,
        data_age_h=0.25,
        cycle_id=f"marathon-d1-s{seed}",
        limits=desk_risk.RiskLimits(max_gross=3.0, max_coin=0.30, max_turnover=2.0, max_data_age_h=3.0),
    )
    rec.check(risk_decision.approved is True, f"desk.risk.review unexpectedly held clean cycle: {risk_decision.reason}")
    rec.check(
        abs(risk_decision.targets.get("BTC", 0.0) - 0.18) < 1e-12,
        "desk.risk.review altered clean BTC target weight",
    )

    # 2. Construct 5 CCXT venues (Hyperliquid, Binance, OKX, Bybit, Deribit) with isolated journal
    ccxt_journal = cu.UniversalSentJournal(tmpdir / "d1_ccxt_sent.jsonl")
    sensitive_noise = {"apiKey": "REDACTED_TEST_KEY", "secret": "REDACTED_TEST_VAL"}

    hl_ex = cu.FakeCcxtExchange(
        "hyperliquid",
        balances={
            "USDC": {"free": 40_000.0, "used": 0.0, "total": 40_000.0},
            "PERP_USDC": {"free": 15_000.0, "used": 0.0, "total": 15_000.0},
        },
        unified_account_mode="unifiedAccount",
        sensitive_info_noise=sensitive_noise,
        clock_fn=clock,
    )
    bn_ex = cu.FakeCcxtExchange(
        "binance",
        balances={"USDT": {"free": 45_000.0, "used": 0.0, "total": 45_000.0}},
        sensitive_info_noise=sensitive_noise,
        clock_fn=clock,
    )
    okx_ex = cu.FakeCcxtExchange(
        "okx",
        balances={"USDT": {"free": 38_000.0, "used": 0.0, "total": 38_000.0}},
        sensitive_info_noise=sensitive_noise,
        clock_fn=clock,
    )
    byb_ex = cu.FakeCcxtExchange(
        "bybit",
        balances={"USDT": {"free": 42_000.0, "used": 0.0, "total": 42_000.0}},
        sensitive_info_noise=sensitive_noise,
        clock_fn=clock,
    )
    # Coin-margined Deribit balance (~0.5 BTC ~ $32.5k USD) keeps every venue safely under 70% share cap
    der_ex = cu.FakeCcxtExchange(
        "deribit",
        balances={"BTC": {"free": 0.5, "used": 0.0, "total": 0.5}},
        sensitive_info_noise=sensitive_noise,
        clock_fn=clock,
    )

    ccxt_exchanges: Dict[str, cu.FakeCcxtExchange] = {
        "hyperliquid": hl_ex,
        "binance": bn_ex,
        "okx": okx_ex,
        "bybit": byb_ex,
        "deribit": der_ex,
    }
    for ex in ccxt_exchanges.values():
        ex.set_mid_price("BTC", btc_mid)
        ex.set_mid_price("ETH", eth_mid)

    ccxt_adapters: Dict[str, cu.UniversalCcxtAdapter] = {
        name: cu.UniversalCcxtAdapter(ex, ccxt_journal, paper_only=True, clock_fn=clock)
        for name, ex in ccxt_exchanges.items()
    }

    # Verify GROUND_TRUTH §1.1 CCXT_QUIET auto-applied on Hyperliquid
    rec.check(
        hl_ex.options.get("builderFee") is False and hl_ex.options.get("refSet") is True,
        f"Hyperliquid CCXT_QUIET not enforced: {hl_ex.options!r}",
    )

    # Off-grid trade requests per venue to prove exact boundary quantization + fee math
    # Note: OKX BTC swap uses ct_val=0.01 (5 contracts = 0.05 BTC); other venues use coin qty.
    trade_plan: Tuple[Tuple[str, str, float, float, float], ...] = (
        ("hyperliquid", "buy", 0.0837, btc_mid * 1.00537, 4.5),
        ("binance", "buy", 0.0924, btc_mid * 1.00519, 5.0),
        ("okx", "buy", 5.4, btc_mid * 1.00541, 5.0),
        ("bybit", "buy", 0.0718, btc_mid * 1.00523, 5.5),
        ("deribit", "buy", 0.0619, btc_mid * 1.00531, 3.5),
    )

    initial_settle_totals: Dict[str, float] = {
        "hyperliquid": 40_000.0,
        "binance": 45_000.0,
        "okx": 38_000.0,
        "bybit": 42_000.0,
    }
    cycle_id = f"d1-cycle-s{seed}"
    venue_exec_evidence: Dict[str, Dict[str, Any]] = {}

    for vname, side, raw_qty, raw_px, expected_taker_bp in trade_plan:
        ad = ccxt_adapters[vname]
        ex = ccxt_exchanges[vname]
        prec_before = len(ex.precision_calls)

        ok, status, lk = ad.submit_order(
            cycle_id=cycle_id,
            coin="BTC",
            side=side,
            qty=raw_qty,
            limit_px=raw_px,
            reduce_only=False,
            leg="open-0",
        )
        rec.check(ok is True and status == "filled" and lk is not None, f"{vname}: expected clean fill, got ok={ok} status={status}")
        assert lk is not None

        # Verify cloid complies with venue_profiles regex & max_len
        prof = vp.profile(vname)
        rec.check(
            bool(prof.cloid_max_len)
            and len(lk.client_id) <= int(prof.cloid_max_len)
            and bool(re.fullmatch(prof.cloid_alphabet, lk.client_id)),
            f"{vname}: cloid {lk.client_id!r} violated profile schema",
        )

        # Verify price_to_precision and amount_to_precision were invoked at the venue boundary
        new_prec_kinds = {kind for kind, _s, _in, _out in ex.precision_calls[prec_before:]}
        rec.check(
            "price" in new_prec_kinds and "amount" in new_prec_kinds,
            f"{vname}: venue boundary precision methods not both invoked ({new_prec_kinds})",
        )

        # Verify NO mid fill (buy fills strictly above mid across finite book spread)
        rec.check(
            lk.avg_px is not None and lk.avg_px > btc_mid,
            f"{vname}: buy avg_px={lk.avg_px} must exceed mid={btc_mid} (no mid fills)",
        )

        # Verify exact trade fee accounting against venue taker bps
        trades = ex.fetch_my_trades()
        rec.check(len(trades) == 1, f"{vname}: expected 1 fill, got {len(trades)}")
        tr = trades[0]
        expected_fee = float(tr["cost"]) * (expected_taker_bp / 10_000.0)
        actual_fee = float(tr["fee"]["cost"])
        rec.check(
            abs(actual_fee - expected_fee) <= 1e-6,
            f"{vname}: fee mismatch actual={actual_fee:.8f} expected={expected_fee:.8f}",
        )

        # Verify USD-stablecoin settle balance decreased by exact fee
        if vname in initial_settle_totals:
            settle_ccy = "USDC" if vname == "hyperliquid" else "USDT"
            bal_after = float(ex.fetch_balance()["total"][settle_ccy])
            expected_bal = initial_settle_totals[vname] - actual_fee
            rec.check(
                abs(bal_after - expected_bal) <= 1e-5,
                f"{vname}: balance mismatch after fee actual={bal_after:.6f} expected={expected_bal:.6f}",
            )

        venue_exec_evidence[vname] = {
            "client_id": lk.client_id,
            "filled_qty": round(float(lk.filled_qty), 6),
            "avg_px": round(float(lk.avg_px or 0.0), 4),
            "notional_usd": round(float(tr["cost"]), 2),
            "fee_usd": round(actual_fee, 6),
            "taker_bp": expected_taker_bp,
        }

    # 3. 6th venue: Intafaced (FakeIntafacedExchange + IntafacedVenueAdapter + IntafacedHouseMM)
    ifx_journal = ia.IntafacedSentJournal(tmpdir / "d1_intafaced_sent.jsonl")
    ifx_initial_equity = 36_000.0
    ifx_ex = ia.FakeIntafacedExchange(
        initial_mids={"BTC": btc_mid, "ETH": eth_mid, "SOL": 160.0},
        maker_bp=1.0,
        taker_bp=4.0,
        seed=int(seed),
        start_ms=clock(),
    )
    ifx_adapter = ia.IntafacedVenueAdapter(ifx_ex, ifx_journal, order_path="paper", clock_fn=clock)
    mm = ia.IntafacedHouseMM(symbol="BTC", order_path="paper", insurance_fund_usd=50_000.0)

    ifx_book = ifx_adapter.read_book_checked("BTC")
    quote = mm.compute_quotes(
        mid=btc_mid,
        sigma=0.015,
        inventory=0.0,
        max_inventory=2.0,
        gamma=0.1,
        kappa=1.5,
        toxic_score=0.05,
        external_mid=btc_mid,
        fee_bp=1.0,
        tick_size=0.1,
        best_bid=ifx_book.best_bid,
        best_ask=ifx_book.best_ask,
    )
    rec.check(
        quote.bid is not None and quote.ask is not None and quote.bid < ifx_book.best_ask and quote.ask > ifx_book.best_bid,
        f"intafaced: ALO quote violated touch safety ({quote})",
    )
    assert quote.bid is not None

    ok_ifx, st_ifx, lk_ifx = ifx_adapter.submit_order(
        cycle_id=cycle_id,
        coin="BTC",
        side="buy",
        qty=0.0504,  # off-grid: floors to 0.050
        limit_px=quote.bid,
        reduce_only=False,
        post_only=True,
        tif="ALO",
        leg="mm-bid-0",
    )
    rec.check(ok_ifx is True and st_ifx == "open" and lk_ifx is not None, f"intafaced: ALO bid did not rest open ({ok_ifx}, {st_ifx})")
    assert lk_ifx is not None
    rec.check(
        bool(re.fullmatch(ia.INTAFACED_CLOID_PATTERN, lk_ifx.client_id)),
        f"intafaced: invalid cloid format {lk_ifx.client_id!r}",
    )

    # Incoming taker flow hits our resting maker bid -> exact maker fill & fee accounting
    maker_fills = ifx_ex.apply_taker_flow("BTC", "sell", qty=0.050)
    rec.check(len(maker_fills) == 1, f"intafaced: expected 1 maker fill, got {len(maker_fills)}")
    mf = maker_fills[0]
    expected_ifx_fee = float(mf["qty"]) * float(mf["px"]) * (1.0 / 10_000.0)
    rec.check(
        mf["liquidity"] == "maker" and abs(float(mf["fee_usd"]) - expected_ifx_fee) <= 1e-6,
        f"intafaced: maker fee mismatch actual={mf['fee_usd']} expected={expected_ifx_fee}",
    )
    reconciled_ifx_fills = ifx_adapter.fills(since_ms=0)
    rec.check(
        len(reconciled_ifx_fills) == 1 and ifx_adapter.health() == vs.VenueHealth.UP,
        f"intafaced: fill reconciliation failed or flagged foreign fill (health={ifx_adapter.health()})",
    )
    ifx_positions = ifx_ex.get_positions()
    rec.check(abs(ifx_positions.get("BTC", 0.0) - 0.050) <= 1e-9, f"intafaced: unexpected BTC position {ifx_positions}")

    # Sync journal state for the filled resting order via lookup
    ifx_lk_after = ifx_adapter.lookup(lk_ifx.client_id)
    rec.check(ifx_lk_after.status == "filled" and abs(ifx_lk_after.filled_qty - 0.050) <= 1e-9, "intafaced: lookup did not observe maker fill")

    ifx_btc_notional = float(ifx_positions["BTC"]) * btc_mid
    ifx_equity_after = ifx_initial_equity - float(mf["fee_usd"]) + float(ifx_positions["BTC"]) * (btc_mid - float(mf["px"]))
    venue_exec_evidence["intafaced"] = {
        "client_id": lk_ifx.client_id,
        "filled_qty": round(float(mf["qty"]), 6),
        "avg_px": round(float(mf["px"]), 4),
        "notional_usd": round(float(mf["qty"]) * float(mf["px"]), 2),
        "fee_usd": round(float(mf["fee_usd"]), 6),
        "maker_bp": 1.0,
    }

    # 4. Aggregate wallets across the 5 CCXT venues via MultiVenueWalletAggregator
    agg = cu.MultiVenueWalletAggregator(max_venue_share=0.70, max_venue_margin_use=0.80)
    wallet_report = agg.aggregate_wallets(list(ccxt_adapters.values()))
    rec.check(wallet_report["venue_count"] == 5, f"expected 5 CCXT venues aggregated, got {wallet_report['venue_count']}")
    rec.check(wallet_report["errors"] == {}, f"unexpected wallet aggregator errors: {wallet_report['errors']}")
    rec.check(wallet_report["risk_summary"]["ok"] is True, f"CCXT wallet risk_summary breaches: {wallet_report['risk_summary']['breaches']}")

    # Confirm Hyperliquid unifiedAccount did NOT double-count PERP_USDC
    hl_eq_reported = float(wallet_report["per_venue"]["hyperliquid"]["equity_usd"])
    hl_eq_expected = round(40_000.0 - venue_exec_evidence["hyperliquid"]["fee_usd"], 2)
    rec.check(
        abs(hl_eq_reported - hl_eq_expected) <= 0.02,
        f"Hyperliquid unifiedAccount equity mismatch: reported={hl_eq_reported} expected={hl_eq_expected}",
    )

    # Confirm sensitive fields were scrubbed completely
    rec.check(
        not _contains_key_recursive(wallet_report, ("apiKey", "secret", "info")),
        "sensitive credential or raw info fields leaked into wallet_report",
    )

    # 5. Consolidate ALL 6 venues (5 CCXT + Intafaced) in CrossVenueRiskBook
    all_snapshots: List[vs.VenueSnapshot] = []
    for vname, pv in sorted(wallet_report["per_venue"].items()):
        all_snapshots.append(
            vs.VenueSnapshot(
                venue=vname,
                equity_usd=float(pv["equity_usd"]),
                margin_used_usd=float(pv["margin_used_usd"]),
                positions_usd=dict(pv["positions_usd"]),
                health=vs.VenueHealth(pv["health"]),
            )
        )
    all_snapshots.append(
        vs.VenueSnapshot(
            venue="intafaced",
            equity_usd=ifx_equity_after,
            margin_used_usd=ifx_btc_notional * 0.10,
            positions_usd={"BTC": ifx_btc_notional},
            health=ifx_adapter.health(),
        )
    )
    risk_book = vs.CrossVenueRiskBook(max_venue_share=0.70, max_venue_margin_use=0.80)
    consolidated = risk_book.summarize(all_snapshots)

    expected_venues = {"hyperliquid", "intafaced", "binance", "okx", "bybit", "deribit"}
    rec.check(set(consolidated["per_venue"].keys()) == expected_venues, f"6-venue mismatch: {sorted(consolidated['per_venue'])}")
    rec.check(consolidated["ok"] is True, f"6-venue CrossVenueRiskBook reported breaches: {consolidated['breaches']}")

    sum_venue_eq = round(sum(s.equity_usd for s in all_snapshots), 2)
    rec.check(
        abs(float(consolidated["total_equity_usd"]) - sum_venue_eq) <= 0.05,
        f"consolidated equity mismatch: {consolidated['total_equity_usd']} vs {sum_venue_eq}",
    )
    rec.check(ccxt_journal.pending_unknown() == [], f"unexpected pending CCXT intents: {ccxt_journal.pending_unknown()}")
    rec.check(ifx_journal.pending_unknown() == [], f"unexpected pending Intafaced intents: {ifx_journal.pending_unknown()}")

    rec.evidence = {
        "venues_executed": sorted(expected_venues),
        "btc_mid": btc_mid,
        "ccxt_wallet_total_equity_usd": wallet_report["total_equity_usd"],
        "six_venue_total_equity_usd": consolidated["total_equity_usd"],
        "six_venue_net_btc_usd": consolidated["net_by_asset_usd"].get("BTC", 0.0),
        "six_venue_gross_btc_usd": consolidated["gross_by_asset_usd"].get("BTC", 0.0),
        "hyperliquid_unified_equity_usd": hl_eq_reported,
        "per_venue_fills": venue_exec_evidence,
    }


# ------------------------------------------------------------------------------------------------ Drill 2
def _drill_2_timeout_after_accept_idempotency(rec: _DrillRecorder, tmpdir: Path, seed: int) -> None:
    """Ambiguous timeout AFTER exchange accepts order -> SentJournal reconciliation proves ZERO double-fills."""
    clock = _LogicalClock(_base_clock_ms(seed) + 100_000)
    cycle_id = f"d2-timeout-s{seed}"

    # --- Path A: CCXT open_only venue (Binance) + simulated process restart
    ccxt_jpath = tmpdir / "d2_binance_ccxt.jsonl"
    bn_journal = cu.UniversalSentJournal(ccxt_jpath)
    bn_ex = cu.FakeCcxtExchange(
        "binance",
        balances={"USDT": {"free": 50_000.0, "used": 0.0, "total": 50_000.0}},
        clock_fn=clock,
    )
    bn_ad = cu.UniversalCcxtAdapter(bn_ex, bn_journal, paper_only=True, clock_fn=clock)
    bn_mid = 65_000.0
    bn_ex.set_mid_price("BTC", bn_mid)

    bn_ex.inject_timeout_after_accept()
    ok1, reason1, lk1 = bn_ad.submit_order(cycle_id, "BTC", "buy", 0.10, bn_mid * 1.005, reduce_only=False, leg="t0")
    rec.check(ok1 is False and "VenueTimeoutError" in reason1 and lk1 is None, f"binance: expected timeout outcome, got {(ok1, reason1)}")
    rec.check(len(bn_journal.pending_unknown("binance")) == 1, "binance: SentJournal must hold 1 pending unknown record")
    rec.check(bn_ex.create_order_calls == 1 and len(bn_ex.fetch_my_trades()) == 1, "binance: exchange must have accepted 1 fill before timeout")

    # Blind resend in same process MUST be blocked without touching exchange
    ok2, reason2, _ = bn_ad.submit_order(cycle_id, "BTC", "buy", 0.10, bn_mid * 1.005, reduce_only=False, leg="t0")
    rec.check(ok2 is False and reason2 == "unknown_outcome_lookup_required", f"binance: blind resend not blocked ({ok2}, {reason2})")
    rec.check(bn_ex.create_order_calls == 1, f"binance: blind resend hit wire (calls={bn_ex.create_order_calls})")

    # Simulate process crash & restart with a fresh adapter reading the persisted SentJournal
    bn_restarted = cu.UniversalCcxtAdapter(bn_ex, cu.UniversalSentJournal(ccxt_jpath), paper_only=True, clock_fn=clock)
    ok3, reason3, _ = bn_restarted.submit_order(cycle_id, "BTC", "buy", 0.10, bn_mid * 1.005, reduce_only=False, leg="t0")
    rec.check(ok3 is False and reason3 == "unknown_outcome_lookup_required", f"binance: post-restart blind resend not blocked ({ok3}, {reason3})")
    rec.check(bn_ex.create_order_calls == 1, "binance: post-restart blind resend hit wire")

    # Reconcile unknown via lookup -> discovers the fill; subsequent resend refused as already_filled
    resolved_bn = bn_restarted.reconcile_unknown()
    rec.check(
        len(resolved_bn) == 1 and resolved_bn[0].status == "filled" and abs(resolved_bn[0].filled_qty - 0.10) <= 1e-9,
        f"binance: reconciliation failed ({resolved_bn})",
    )
    rec.check(bn_restarted.journal.pending_unknown("binance") == [], "binance: pending_unknown not cleared after reconcile")

    ok4, reason4, _ = bn_restarted.submit_order(cycle_id, "BTC", "buy", 0.10, bn_mid * 1.005, reduce_only=False, leg="t0")
    rec.check(ok4 is False and reason4 == "already_filled", f"binance: post-reconcile resend not blocked as already_filled ({ok4}, {reason4})")
    rec.check(bn_ex.create_order_calls == 1 and len(bn_ex.fetch_my_trades()) == 1, "binance: DOUBLE FILL DETECTED!")

    # --- Path B: ProfiledCexAdapter open_only IOC guard (OKX) + same-coin new-leg lock
    okx_journal = vs.SentJournal(tmpdir / "d2_okx_cex.jsonl")
    okx_tr = ca.FakeCexTransport("okx", initial_equity_usd=50_000.0, clock_ms=clock)
    okx_ad = ca.make_okx_adapter(okx_journal, transport=okx_tr)
    okx_mid = okx_tr.mid_px("BTC")

    okx_tr.inject_timeout_after_accept(1)
    ok_o1, r_o1, _ = okx_ad.submit_order(cycle_id, "BTC", "buy", 0.05, okx_mid * 1.005, reduce_only=False, leg="l0", tif="IOC")
    rec.check(ok_o1 is False and "TransportTimeoutError" in r_o1, f"okx: expected timeout outcome, got {(ok_o1, r_o1)}")
    rec.check(okx_tr.execution_count() == 1, f"okx: expected 1 fill on exchange, got {okx_tr.execution_count()}")

    # Same leg AND brand-new leg for same coin MUST both be refused while pending
    ok_o2, r_o2, _ = okx_ad.submit_order(cycle_id, "BTC", "buy", 0.05, okx_mid * 1.005, reduce_only=False, leg="l0", tif="IOC")
    rec.check(ok_o2 is False and "open_only_ioc_resend_blocked" in r_o2, f"okx: same-leg resend not blocked ({ok_o2}, {r_o2})")
    ok_o3, r_o3, _ = okx_ad.submit_order(cycle_id, "BTC", "buy", 0.05, okx_mid * 1.005, reduce_only=False, leg="l1", tif="IOC")
    rec.check(ok_o3 is False and "pending_unknown_coin_lookup_required" in r_o3, f"okx: new-leg resend while pending not blocked ({ok_o3}, {r_o3})")

    resolved_okx = okx_ad.reconcile_unknown()
    rec.check(len(resolved_okx) == 1 and resolved_okx[0].status == "filled", f"okx: reconcile failed ({resolved_okx})")
    rec.check(okx_tr.execution_count() == 1, f"okx: DOUBLE FILL DETECTED (fills={okx_tr.execution_count()})")

    # --- Path C: IntafacedVenueAdapter timeout-after-execute
    ifx_journal = ia.IntafacedSentJournal(tmpdir / "d2_intafaced.jsonl")
    ifx_ex = ia.FakeIntafacedExchange(initial_mids={"BTC": 65_000.0}, seed=int(seed), start_ms=clock())
    ifx_ad = ia.IntafacedVenueAdapter(ifx_ex, ifx_journal, order_path="paper", clock_fn=clock)

    ifx_ex.fault_timeout_after_execute_next = True
    ok_i1, r_i1, _ = ifx_ad.submit_order(cycle_id, "BTC", "buy", 0.05, 65_300.0, reduce_only=False, tif="IOC", leg="i0")
    rec.check(ok_i1 is False and "TimeoutError" in r_i1, f"intafaced: expected timeout, got {(ok_i1, r_i1)}")
    rec.check(len(ifx_ex.list_fills()) == 1, "intafaced: expected 1 fill on exchange before timeout")

    # Restore health to UP intentionally to prove SentJournal (not only health gate) blocks blind resend
    ifx_ad._health = vs.VenueHealth.UP
    ok_i2, r_i2, _ = ifx_ad.submit_order(cycle_id, "BTC", "buy", 0.05, 65_300.0, reduce_only=False, tif="IOC", leg="i0")
    rec.check(ok_i2 is False and r_i2 == "unknown_outcome_lookup_required", f"intafaced: blind resend not blocked ({ok_i2}, {r_i2})")

    resolved_ifx = ifx_ad.reconcile_unknown()
    rec.check(len(resolved_ifx) == 1 and resolved_ifx[0].status == "filled", f"intafaced: reconcile failed ({resolved_ifx})")
    rec.check(len(ifx_ex.list_fills()) == 1, f"intafaced: DOUBLE FILL DETECTED (fills={len(ifx_ex.list_fills())})")

    rec.evidence = {
        "binance_ccxt_wire_calls": bn_ex.create_order_calls,
        "binance_ccxt_fills": len(bn_ex.fetch_my_trades()),
        "binance_reconciled_status": resolved_bn[0].status,
        "okx_cex_fills": okx_tr.execution_count(),
        "okx_reconciled_status": resolved_okx[0].status,
        "intafaced_fills": len(ifx_ex.list_fills()),
        "intafaced_reconciled_status": resolved_ifx[0].status,
        "double_fills_detected": 0,
    }


# ------------------------------------------------------------------------------------------------ Drill 3
def _drill_3_http_429_rate_limit_isolation(rec: _DrillRecorder, tmpdir: Path, seed: int) -> None:
    """Rate-limit (HTTP 429) storm on Venue A must NOT block reductions on Venue A or healthy Venue B."""
    clock = _LogicalClock(_base_clock_ms(seed) + 200_000)
    journal = cu.UniversalSentJournal(tmpdir / "d3_ratelimit.jsonl")

    ex_a = cu.FakeCcxtExchange("binance", balances={"USDT": {"free": 50_000.0, "used": 0.0, "total": 50_000.0}}, clock_fn=clock)
    ex_b = cu.FakeCcxtExchange("bybit", balances={"USDT": {"free": 50_000.0, "used": 0.0, "total": 50_000.0}}, clock_fn=clock)
    ex_a.set_mid_price("BTC", 65_000.0)
    ex_b.set_mid_price("BTC", 65_000.0)

    ad_a = cu.UniversalCcxtAdapter(ex_a, journal, paper_only=True, clock_fn=clock)
    ad_b = cu.UniversalCcxtAdapter(ex_b, journal, paper_only=True, clock_fn=clock)

    # Establish initial position + resting open order on Venue A before the 429 storm
    ok_init, st_init, _ = ad_a.submit_order(f"d3-init-s{seed}", "BTC", "buy", 0.20, 65_400.0, reduce_only=False, leg="pos")
    rec.check(ok_init is True and st_init == "filled", f"venue_a: initial position setup failed ({ok_init}, {st_init})")

    ok_rest, st_rest, lk_rest = ad_a.submit_order(f"d3-rest-s{seed}", "BTC", "buy", 0.05, 60_000.0, reduce_only=False, leg="rest")
    rec.check(ok_rest is True and st_rest == "open" and lk_rest is not None, f"venue_a: resting GTC order failed ({ok_rest}, {st_rest})")
    assert lk_rest is not None

    # Inject HTTP 429 storm on Venue A
    ex_a.inject_rate_limit_429(retry_after_ms=5_000)
    ok_429, reason_429, _ = ad_a.submit_order(f"d3-storm-s{seed}", "BTC", "buy", 0.05, 65_400.0, reduce_only=False, leg="storm1")
    rec.check(ok_429 is False and "VenueRateLimitError" in reason_429, f"venue_a: expected 429 error, got {(ok_429, reason_429)}")
    rec.check(ad_a.health() == vs.VenueHealth.DEGRADED, f"venue_a: expected DEGRADED after 429, got {ad_a.health()}")
    rec.check(ad_a.rate_limiter.is_opening_throttled() is True, "venue_a: rate_limiter backoff not active after 429")
    rec.check(ad_a.rate_limiter.consecutive_429 == 1, f"venue_a: expected consecutive_429=1, got {ad_a.rate_limiter.consecutive_429}")

    # Reconcile the failed 429 intent (never reached matching engine -> not_found)
    resolved_429 = ad_a.reconcile_unknown()
    rec.check(len(resolved_429) == 1 and resolved_429[0].status == "not_found", f"venue_a: expected not_found on 429 reconcile ({resolved_429})")

    # Subsequent opening on Venue A MUST be blocked by DEGRADED health gate without calling create_order
    calls_before_blocked = ex_a.create_order_calls
    ok_blk1, reason_blk1, _ = ad_a.submit_order(f"d3-storm-s{seed}", "BTC", "buy", 0.05, 65_400.0, reduce_only=False, leg="blk-health")
    rec.check(ok_blk1 is False and reason_blk1 == "openings_blocked_venue_degraded", f"venue_a: opening not blocked while DEGRADED ({ok_blk1}, {reason_blk1})")
    rec.check(ex_a.create_order_calls == calls_before_blocked, "venue_a: blocked opening still touched exchange")

    # Even if health were manually restored before backoff expires, rate_limiter MUST still block openings
    ad_a.set_health(vs.VenueHealth.UP, "probe_backoff_gate")
    ok_blk2, reason_blk2, lk_blk2 = ad_a.submit_order(f"d3-storm-s{seed}", "BTC", "buy", 0.05, 65_400.0, reduce_only=False, leg="blk-backoff")
    rec.check(
        ok_blk2 is False and lk_blk2 is not None and lk_blk2.detail == "rate_limit_backoff_active",
        f"venue_a: opening not blocked by active rate-limit backoff ({ok_blk2}, {reason_blk2}, {lk_blk2})",
    )
    ad_a.set_health(vs.VenueHealth.DEGRADED, "rate_limited_429")

    # CRITICAL INVARIANT 1: cancel() and reduce_only=True MUST STILL SUCCEED on throttled/DEGRADED Venue A
    cancelled = ad_a.cancel(lk_rest.client_id)
    rec.check(cancelled is True, "venue_a: cancel() failed during DEGRADED/429 window")

    ok_red, st_red, lk_red = ad_a.submit_order(f"d3-reduce-s{seed}", "BTC", "sell", 0.10, 64_600.0, reduce_only=True, leg="red0")
    rec.check(ok_red is True and st_red == "filled" and lk_red is not None, f"venue_a: reduce_only close blocked during 429 storm ({ok_red}, {st_red})")
    pos_a = ex_a.fetch_positions()
    rec.check(len(pos_a) == 1 and abs(float(pos_a[0]["contracts"]) - 0.10) <= 1e-9, f"venue_a: expected remaining 0.10 BTC, got {pos_a}")

    # CRITICAL INVARIANT 2: Healthy Venue B MUST remain completely isolated and accept normal openings
    rec.check(ad_b.health() == vs.VenueHealth.UP and ad_b.rate_limiter.is_opening_throttled() is False, "venue_b: contaminated by venue_a 429 storm")
    ok_b, st_b, lk_b = ad_b.submit_order(f"d3-healthy-s{seed}", "BTC", "buy", 0.10, 65_400.0, reduce_only=False, leg="open-b")
    rec.check(ok_b is True and st_b == "filled" and lk_b is not None, f"venue_b: healthy peer opening failed during venue_a storm ({ok_b}, {st_b})")

    # CRITICAL INVARIANT 3: cex_adapters.VenueRateLimiter 20% emergency reduction reserve
    cex_journal = vs.SentJournal(tmpdir / "d3_okx_reserve.jsonl")
    tight_spec = ca.RateLimitSpec(
        max_weight=10,
        weight_window_ms=5_000,
        max_orders=5,
        order_window_ms=5_000,
        credit_per_call=1,
        reserve_ratio=0.20,
        default_venue_code="50011",
    )
    okx_tr = ca.FakeCexTransport("okx", initial_equity_usd=50_000.0, rate_limit_spec=tight_spec, clock_ms=clock)
    okx_ad = ca.make_okx_adapter(cex_journal, transport=okx_tr)
    okx_mid = okx_tr.mid_px("BTC")
    # 4 openings fill the 80% non-reserved order budget (4/5)
    for idx in range(4):
        ok_o, st_o, _ = okx_ad.submit_order(f"d3-okx-s{seed}", "BTC", "buy", 0.01, okx_mid * 1.005, reduce_only=False, leg=f"o{idx}")
        rec.check(ok_o is True and st_o == "filled", f"okx reserve setup order {idx} failed ({ok_o}, {st_o})")
    # 5th opening hits the 80% non-reserved ceiling -> RateLimitError
    ok_o5, r_o5, _ = okx_ad.submit_order(f"d3-okx-s{seed}", "BTC", "buy", 0.01, okx_mid * 1.005, reduce_only=False, leg="o4")
    rec.check(ok_o5 is False and "RateLimitError" in r_o5, f"okx: 5th opening should throttle at 80% ceiling ({ok_o5}, {r_o5})")
    # Reconcile failed 5th opening, then verify reduce_only draws from the 20% emergency reserve and SUCCEEDS!
    okx_ad.reconcile_unknown()
    ok_ored, st_ored, _ = okx_ad.submit_order(f"d3-okx-s{seed}", "BTC", "sell", 0.02, okx_mid * 0.995, reduce_only=True, leg="red-res")
    rec.check(ok_ored is True and st_ored == "filled", f"okx: reduce_only close blocked by opening rate limit ({ok_ored}, {st_ored})")

    rec.evidence = {
        "venue_a": "binance",
        "venue_a_health": ad_a.health().value,
        "venue_a_consecutive_429": ad_a.rate_limiter.consecutive_429,
        "venue_a_opening_blocked_reason": reason_blk1,
        "venue_a_cancel_succeeded": cancelled,
        "venue_a_reduction_succeeded": ok_red,
        "venue_a_remaining_btc": round(float(pos_a[0]["contracts"]), 6),
        "venue_b": "bybit",
        "venue_b_health": ad_b.health().value,
        "venue_b_opening_succeeded": ok_b,
        "cex_reserve_opening_throttled": (not ok_o5),
        "cex_reserve_reduction_succeeded": ok_ored,
    }


# ------------------------------------------------------------------------------------------------ Drill 4
def _drill_4_stale_and_crossed_book_veto(rec: _DrillRecorder, tmpdir: Path, seed: int) -> None:
    """Stale or crossed orderbooks automatically block new openings while preserving reductions."""
    clock = _LogicalClock(_base_clock_ms(seed) + 300_000)
    journal = cu.UniversalSentJournal(tmpdir / "d4_books.jsonl")

    # 1. Stale L2 book on Binance (UniversalCcxtAdapter)
    bn_ex = cu.FakeCcxtExchange("binance", balances={"USDT": {"free": 50_000.0, "used": 0.0, "total": 50_000.0}}, clock_fn=clock)
    hl_ex = cu.FakeCcxtExchange("hyperliquid", balances={"USDC": {"free": 50_000.0, "used": 0.0, "total": 50_000.0}}, clock_fn=clock)
    byb_ex = cu.FakeCcxtExchange("bybit", balances={"USDT": {"free": 50_000.0, "used": 0.0, "total": 50_000.0}}, clock_fn=clock)
    for ex in (bn_ex, hl_ex, byb_ex):
        ex.set_mid_price("BTC", 65_000.0)

    bn_ad = cu.UniversalCcxtAdapter(bn_ex, journal, paper_only=True, max_book_age_ms=30_000, clock_fn=clock)
    hl_ad = cu.UniversalCcxtAdapter(hl_ex, journal, paper_only=True, max_book_age_ms=30_000, clock_fn=clock)
    byb_ad = cu.UniversalCcxtAdapter(byb_ex, journal, paper_only=True, max_book_age_ms=30_000, clock_fn=clock)

    # Open clean positions while books are fresh & uncrossed
    ok_bn0, _, _ = bn_ad.submit_order(f"d4-init-s{seed}", "BTC", "buy", 0.15, 65_400.0, reduce_only=False, leg="init")
    ok_hl0, _, _ = hl_ad.submit_order(f"d4-init-s{seed}", "BTC", "buy", 0.15, 65_400.0, reduce_only=False, leg="init")
    rec.check(ok_bn0 is True and ok_hl0 is True, "failed to open baseline positions before stale/crossed book injection")

    # Inject 45s stale book on Binance (> 30s limit) and crossed book on Hyperliquid
    bn_ex.set_book_age_offset_ms(45_000)
    hl_ex.inject_crossed_book("BTC", True)

    stale_book = bn_ad.fetch_l2_book("BTC", limit=5)
    rec.check(stale_book["stale"] is True and stale_book["age_ms"] == 45_000, f"binance: stale book not detected ({stale_book['age_ms']}ms)")
    rec.check(bn_ad.health() == vs.VenueHealth.DEGRADED, f"binance: stale book did not degrade venue ({bn_ad.health()})")

    crossed_book = hl_ad.fetch_l2_book("BTC", limit=5)
    rec.check(
        crossed_book["crossed"] is True and crossed_book["best_bid"] >= crossed_book["best_ask"],
        f"hyperliquid: crossed book not detected (bid={crossed_book['best_bid']}, ask={crossed_book['best_ask']})",
    )
    rec.check(hl_ad.health() == vs.VenueHealth.DEGRADED, f"hyperliquid: crossed book did not degrade venue ({hl_ad.health()})")

    # Cross-venue quote scanner MUST exclude both stale & crossed venues and keep healthy Bybit
    scan = cu.scan_cross_venue_quotes([bn_ad, hl_ad, byb_ad], "BTC", qty=0.10)
    rec.check("binance" in scan["excluded"] and "hyperliquid" in scan["excluded"], f"scanner failed to exclude degraded venues: {scan['excluded']}")
    rec.check("bybit" in scan["quotes"], f"scanner dropped healthy bybit: {scan}")

    # Openings MUST be vetoed on both stale Binance and crossed Hyperliquid
    ok_bn_open, r_bn_open, _ = bn_ad.submit_order(f"d4-veto-s{seed}", "BTC", "buy", 0.05, 65_400.0, reduce_only=False, leg="open-stale")
    ok_hl_open, r_hl_open, _ = hl_ad.submit_order(f"d4-veto-s{seed}", "BTC", "buy", 0.05, 65_400.0, reduce_only=False, leg="open-crossed")
    rec.check(ok_bn_open is False and r_bn_open == "openings_blocked_venue_degraded", f"binance: opening not blocked on stale book ({ok_bn_open}, {r_bn_open})")
    rec.check(ok_hl_open is False and r_hl_open == "openings_blocked_venue_degraded", f"hyperliquid: opening not blocked on crossed book ({ok_hl_open}, {r_hl_open})")

    # Reductions MUST remain preserved on both degraded venues!
    ok_bn_red, st_bn_red, _ = bn_ad.submit_order(f"d4-red-s{seed}", "BTC", "sell", 0.05, 64_600.0, reduce_only=True, leg="red-stale")
    rec.check(ok_bn_red is True and st_bn_red == "filled", f"binance: reduce_only close blocked on stale book ({ok_bn_red}, {st_bn_red})")
    # On crossed HL book, bid is inverted above ask, so selling aggressively crosses the bids cleanly too
    ok_hl_red, st_hl_red, _ = hl_ad.submit_order(f"d4-red-s{seed}", "BTC", "sell", 0.05, 64_600.0, reduce_only=True, leg="red-crossed")
    rec.check(ok_hl_red is True and st_hl_red == "filled", f"hyperliquid: reduce_only close blocked on crossed book ({ok_hl_red}, {st_hl_red})")

    # 2. Stale & crossed book veto on Intafaced (IntafacedVenueAdapter + IntafacedHouseMM)
    ifx_journal = ia.IntafacedSentJournal(tmpdir / "d4_intafaced.jsonl")
    ifx_ex = ia.FakeIntafacedExchange(initial_mids={"BTC": 65_000.0}, seed=int(seed), start_ms=clock())
    ifx_ad = ia.IntafacedVenueAdapter(ifx_ex, ifx_journal, order_path="paper", max_book_age_ms=5_000, clock_fn=clock)

    ok_i0, _, _ = ifx_ad.submit_order(f"d4-ifx-s{seed}", "BTC", "buy", 0.10, 65_300.0, reduce_only=False, tif="IOC", leg="init")
    rec.check(ok_i0 is True, "intafaced: baseline position failed")

    ifx_ex.fault_freeze_book_ms = clock()
    clock.advance(10_000)
    ifx_ex.advance_time(10_000)
    ifx_ad.read_book_checked("BTC")
    rec.check(ifx_ad.health() == vs.VenueHealth.DEGRADED, f"intafaced: stale book did not degrade adapter ({ifx_ad.health()})")

    ok_i_open, r_i_open, _ = ifx_ad.submit_order(f"d4-ifx-s{seed}", "BTC", "buy", 0.05, 65_300.0, reduce_only=False, tif="IOC", leg="blk")
    rec.check(ok_i_open is False and r_i_open == "openings_blocked_venue_degraded", f"intafaced: opening not blocked on stale book ({ok_i_open}, {r_i_open})")
    ok_i_red, st_i_red, _ = ifx_ad.submit_order(f"d4-ifx-s{seed}", "BTC", "sell", 0.05, 64_600.0, reduce_only=True, tif="IOC", leg="red")
    rec.check(ok_i_red is True and st_i_red == "filled", f"intafaced: reduce_only close blocked on stale book ({ok_i_red}, {st_i_red})")

    # Pure IntafacedHouseMM quote veto on crossed BBO
    mm_crossed = ia.compute_as_quotes(
        mid=65_000.0,
        sigma=0.015,
        inventory=0.0,
        max_inventory=2.0,
        gamma=0.1,
        kappa=1.5,
        toxic_score=0.0,
        external_mid=65_000.0,
        fee_bp=1.0,
        tick_size=0.1,
        best_bid=65_010.0,
        best_ask=65_000.0,
    )
    rec.check(
        mm_crossed.bid is None and mm_crossed.ask is None and mm_crossed.reason == "invalid_or_crossed_book",
        f"IntafacedHouseMM failed to veto crossed book: {mm_crossed}",
    )

    # 3. Desk Risk Officer stale-data veto
    stale_risk = desk_risk.review(
        targets={"BTC": 0.20},
        current={"BTC": 0.10},
        equity=50_000.0,
        data_age_h=6.0,
        cycle_id=f"d4-risk-stale-s{seed}",
        limits=desk_risk.RiskLimits(max_data_age_h=3.0),
    )
    rec.check(stale_risk.approved is False and "stale data" in stale_risk.reason, f"desk.risk.review failed to hold stale data ({stale_risk})")

    rec.evidence = {
        "binance_stale_age_ms": stale_book["age_ms"],
        "binance_stale_opening_blocked": r_bn_open,
        "binance_stale_reduction_filled": ok_bn_red,
        "hyperliquid_crossed_bid": crossed_book["best_bid"],
        "hyperliquid_crossed_ask": crossed_book["best_ask"],
        "hyperliquid_crossed_opening_blocked": r_hl_open,
        "hyperliquid_crossed_reduction_filled": ok_hl_red,
        "quote_scanner_excluded": sorted(scan["excluded"].keys()),
        "quote_scanner_healthy": sorted(scan["quotes"].keys()),
        "intafaced_stale_opening_blocked": r_i_open,
        "intafaced_stale_reduction_filled": ok_i_red,
        "intafaced_mm_crossed_reason": mm_crossed.reason,
        "risk_officer_stale_reason": stale_risk.reason,
    }


# ------------------------------------------------------------------------------------------------ Drill 5
def _drill_5_flash_crash_margin_and_halt(rec: _DrillRecorder, tmpdir: Path, seed: int) -> None:
    """-25% flash crash triggers risk breach + HALT cancels open orders & blocks all new openings; FLATTEN succeeds."""
    clock = _LogicalClock(_base_clock_ms(seed) + 400_000)
    pre_btc = 100_000.0
    shock_frac = -0.25
    post_btc = pre_btc * (1.0 + shock_frac)  # $75,000.0

    # 1. Multi-venue leveraged CEX book coordinated via MultiVenueDeskRouter
    cex_journal = vs.SentJournal(tmpdir / "d5_cex_router.jsonl")

    def _mk_transport(vname: str) -> ca.FakeCexTransport:
        specs = ca.default_instruments(vname)
        mkts = {
            "BTC": ca.FakeMarket(symbol="BTC", mid_px=pre_btc, spread_bp=2.0, depth_qty=1e6, leverage=5.0, spec=specs["BTC"]),
            "ETH": ca.FakeMarket(symbol="ETH", mid_px=3_500.0, spread_bp=2.0, depth_qty=1e6, leverage=5.0, spec=specs["ETH"]),
        }
        return ca.FakeCexTransport(vname, markets=mkts, initial_equity_usd=25_000.0, clock_ms=clock)

    tr_bn = _mk_transport("binance")
    tr_byb = _mk_transport("bybit")
    tr_okx = _mk_transport("okx")
    tr_der = _mk_transport("deribit")

    ad_bn = ca.make_binance_adapter(cex_journal, transport=tr_bn)
    ad_byb = ca.make_bybit_adapter(cex_journal, transport=tr_byb)
    ad_okx = ca.make_okx_adapter(cex_journal, transport=tr_okx)
    ad_der = ca.make_deribit_adapter(cex_journal, transport=tr_der)

    router = ca.MultiVenueDeskRouter(
        adapters=[ad_bn, ad_byb, ad_okx, ad_der],
        risk_book=vs.CrossVenueRiskBook(max_venue_share=0.70, max_venue_margin_use=0.80),
        shared_journal=cex_journal,
    )

    # Open 3.0x leveraged long BTC on Binance ($75k notional / $25k eq -> 60% margin use at 5x),
    # plus positions on Bybit, OKX, Deribit, plus a resting GTC limit order on Binance.
    ok_bn, st_bn, _ = router.route_order("binance", f"d5-s{seed}", "BTC", "buy", 0.75, pre_btc * 1.005, leg="p1", tif="IOC")
    ok_byb, st_byb, _ = router.route_order("bybit", f"d5-s{seed}", "BTC", "buy", 0.40, pre_btc * 1.005, leg="p1", tif="IOC")
    ok_okx, st_okx, _ = router.route_order("okx", f"d5-s{seed}", "BTC", "buy", 0.20, pre_btc * 1.005, leg="p1", tif="IOC")
    ok_der, st_der, _ = router.route_order("deribit", f"d5-s{seed}", "BTC", "buy", 0.10, pre_btc * 1.005, leg="p1", tif="IOC")
    ok_gtc, st_gtc, lk_gtc = router.route_order("binance", f"d5-s{seed}", "BTC", "buy", 0.05, 92_000.0, leg="gtc1", tif="GTC")

    rec.check(
        all((ok_bn, ok_byb, ok_okx, ok_der, ok_gtc)) and st_gtc == "open" and lk_gtc is not None,
        f"pre-shock book setup failed: bn={st_bn} byb={st_byb} okx={st_okx} der={st_der} gtc={st_gtc}",
    )

    pre_risk = router.risk_summary()
    rec.check(pre_risk["ok"] is True and pre_risk["breaches"] == [], f"pre-shock risk summary must be clean: {pre_risk['breaches']}")
    pre_bn_eq = float(pre_risk["per_venue"]["binance"]["equity_usd"])
    pre_bn_mu = float(pre_risk["per_venue"]["binance"]["margin_use"])
    rec.check(pre_bn_mu <= 0.80, f"pre-shock binance margin_use {pre_bn_mu:.2%} exceeded 80%")

    # 2. Apply -25% flash crash across all venues
    for tr in (tr_bn, tr_byb, tr_okx, tr_der):
        tr.set_mid_px("BTC", post_btc)

    post_risk = router.risk_summary()
    post_bn_eq = float(post_risk["per_venue"]["binance"]["equity_usd"])
    post_bn_mu = float(post_risk["per_venue"]["binance"]["margin_use"])
    bn_drawdown = 1.0 - (post_bn_eq / pre_bn_eq)

    rec.check(post_risk["ok"] is False, "CrossVenueRiskBook failed to flag -25% flash-crash risk breach")
    rec.check(post_bn_mu > 0.80, f"binance post-shock margin_use {post_bn_mu:.2%} did not exceed 80% threshold")
    rec.check(
        any("binance" in b and "margin_use" in b for b in post_risk["breaches"]),
        f"missing binance margin_use breach in {post_risk['breaches']}",
    )
    rec.check(bn_drawdown >= 0.50, f"expected severe drawdown on 3x book after -25% crash, got {bn_drawdown:.2%}")

    # 3. Verify coin-margined wallet drawdown in MultiVenueWalletAggregator (-25% BTC price override)
    ccxt_journal = cu.UniversalSentJournal(tmpdir / "d5_ccxt.jsonl")
    der_ccxt_ex = cu.FakeCcxtExchange("deribit", balances={"BTC": {"free": 1.0, "used": 0.0, "total": 1.0}}, clock_fn=clock)
    der_ccxt_ex.set_mid_price("BTC", pre_btc)
    der_ccxt_ad = cu.UniversalCcxtAdapter(der_ccxt_ex, ccxt_journal, paper_only=True, clock_fn=clock)
    agg = cu.MultiVenueWalletAggregator(max_venue_share=0.70, max_venue_margin_use=0.80)
    w_pre = agg.aggregate_wallets([der_ccxt_ad])
    w_post = agg.aggregate_wallets([der_ccxt_ad], price_overrides={"BTC": post_btc})
    rec.check(
        abs(float(w_pre["total_equity_usd"]) - 100_000.0) <= 0.01
        and abs(float(w_post["total_equity_usd"]) - 75_000.0) <= 0.01,
        f"coin-margined wallet -25% shock mismatch: pre={w_pre['total_equity_usd']} post={w_post['total_equity_usd']}",
    )

    # 4. Verify Desk Risk Officer circuit level 4 (reductions only) + flatten_decision + Intafaced insurance guardrail
    lvl4_dec = desk_risk.review(
        targets={"BTC": 0.30, "ETH": 0.15},
        current={"BTC": 0.20},
        equity=post_bn_eq,
        data_age_h=0.1,
        cycle_id=f"d5-lvl4-s{seed}",
        level=4,
    )
    rec.check(
        lvl4_dec.approved is True
        and lvl4_dec.targets.get("ETH", 0.0) == 0.0
        and lvl4_dec.targets.get("BTC", 0.0) <= 0.20,
        f"risk.review(level=4) failed to block new openings/increases: {lvl4_dec}",
    )
    flat_dec = desk_risk.flatten_decision("flash_crash_25pct", cycle_id=f"d5-flat-s{seed}")
    rec.check(flat_dec.approved is True and flat_dec.targets == {}, f"flatten_decision malformed: {flat_dec}")

    ins_guard = ia.check_insurance_guardrail(
        insurance_fund_usd=20_000.0,
        net_exposure_usd=100_000.0,
        hedge_gap_usd=10_000.0,
        daily_drawdown_frac=0.25,
        stress_shock_frac=0.25,
    )
    rec.check(ins_guard.status == "halt_openings", f"insurance guardrail failed to halt on -25% shock: {ins_guard}")

    # 5. Execute HALT across router + CCXT adapter + Intafaced adapter -> verify ALL new openings blocked
    halt_fanout = router.halt_all("flash_crash_25pct")
    rec.check(router.halted is True, "router.halted flag not set by halt_all()")
    for vname in ("binance", "bybit", "okx", "deribit"):
        rec.check(
            halt_fanout[vname]["ok"] is True and router.get(vname).health() == vs.VenueHealth.HALTED,
            f"{vname}: halt_all failed ({halt_fanout.get(vname)})",
        )
    rec.check(
        len(halt_fanout["binance"]["result"]["cancelled_orders"]) == 1 and tr_bn.open_orders() == [],
        f"binance: resting GTC order not cancelled by halt_all ({halt_fanout['binance']})",
    )

    ok_open_router, r_open_router, _ = router.route_order("binance", f"d5-after-s{seed}", "BTC", "buy", 0.05, post_btc * 1.005, leg="blk1")
    rec.check(ok_open_router is False and r_open_router == "openings_blocked_router_halted", f"router allowed opening while halted ({ok_open_router}, {r_open_router})")

    ok_open_direct, r_open_direct, _ = ad_bn.submit_order(f"d5-after-s{seed}", "BTC", "buy", 0.05, post_btc * 1.005, reduce_only=False, leg="blk2")
    rec.check(ok_open_direct is False and r_open_direct == "openings_blocked_venue_halted", f"binance adapter allowed direct opening while HALTED ({ok_open_direct}, {r_open_direct})")

    der_ccxt_ad.halt("flash_crash_25pct")
    ok_ccxt_open, r_ccxt_open, _ = der_ccxt_ad.submit_order(f"d5-ccxt-s{seed}", "BTC", "buy", 0.05, post_btc * 1.005, reduce_only=False, leg="blk")
    rec.check(ok_ccxt_open is False and r_ccxt_open == "openings_blocked_venue_halted", f"CCXT adapter allowed opening while HALTED ({ok_ccxt_open}, {r_ccxt_open})")

    ifx_journal = ia.IntafacedSentJournal(tmpdir / "d5_ifx.jsonl")
    ifx_ex = ia.FakeIntafacedExchange(initial_mids={"BTC": post_btc}, seed=int(seed), start_ms=clock())
    ifx_ad = ia.IntafacedVenueAdapter(ifx_ex, ifx_journal, order_path="paper", clock_fn=clock)
    ifx_ad.halt("flash_crash_25pct")
    ok_ifx_open, r_ifx_open, _ = ifx_ad.submit_order(f"d5-ifx-s{seed}", "BTC", "buy", 0.05, post_btc * 1.005, reduce_only=False, tif="IOC", leg="blk")
    rec.check(ok_ifx_open is False and r_ifx_open == "openings_blocked_venue_halted", f"Intafaced adapter allowed opening while HALTED ({ok_ifx_open}, {r_ifx_open})")

    # 6. Execute FLATTEN while HALTED -> reductions MUST succeed across all 4 CEX venues!
    flat_fanout = router.flatten_all("flash_crash_25pct")
    for vname in ("binance", "bybit", "okx", "deribit"):
        res_v = flat_fanout[vname]
        rec.check(
            res_v["ok"] is True and res_v["result"]["flattened"] is True,
            f"{vname}: flatten_all did not fully flatten while HALTED ({res_v})",
        )
    rec.check(
        all(tr.positions() == {} for tr in (tr_bn, tr_byb, tr_okx, tr_der)),
        "residual open positions remained after flatten_all()",
    )

    rec.evidence = {
        "shock_frac": shock_frac,
        "pre_btc_usd": pre_btc,
        "post_btc_usd": post_btc,
        "pre_shock_binance_margin_use": pre_bn_mu,
        "post_shock_binance_margin_use": post_bn_mu,
        "binance_equity_drawdown_frac": round(bn_drawdown, 4),
        "post_shock_breach_count": len(post_risk["breaches"]),
        "coin_margined_wallet_pre_usd": w_pre["total_equity_usd"],
        "coin_margined_wallet_post_usd": w_post["total_equity_usd"],
        "insurance_guardrail_status": ins_guard.status,
        "resting_orders_cancelled_on_halt": len(halt_fanout["binance"]["result"]["cancelled_orders"]),
        "all_venues_halted_and_openings_blocked": True,
        "all_venues_flattened": True,
    }


# ------------------------------------------------------------------------------------------------ Drill 6
_SECURITY_AUDIT_CACHE: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
_AUDIT_SKIP_DIRS = frozenset({"__pycache__", ".git", "node_modules", ".pytest_cache", ".venv", "venv", "state", "data", "reports", "logs"})


def _audit_tree_fingerprint(root: Path) -> str:
    """Fast mtime+size fingerprint of scannable files so unchanged trees skip redundant full-repo AST re-parses."""
    import hashlib
    h = hashlib.sha256()
    root_res = root.resolve()
    entries: List[str] = []
    for base_name in ("apex", "scripts", "mev_bot", "contracts", "deploy", "tests"):
        sub = root_res / base_name
        if not sub.is_dir():
            continue
        for p in sorted(sub.rglob("*")):
            if any(part in _AUDIT_SKIP_DIRS for part in p.relative_to(root_res).parts):
                continue
            if p.is_file() and p.suffix.lower() in (".py", ".js", ".mjs", ".ts", ".html", ".css", ".sol", ".json", ".ps1", ".sh"):
                try:
                    st = p.stat()
                    entries.append(f"{p.relative_to(root_res).as_posix()}:{st.st_size}:{st.st_mtime_ns}")
                except OSError:
                    entries.append(f"{p.relative_to(root_res).as_posix()}:ERR")
    h.update("\n".join(entries).encode("utf-8"))
    return h.hexdigest()


def _run_security_audit_cached(root: Path) -> Dict[str, Any]:
    root_res = root.resolve()
    fn = security_audit.run_audit
    key = (str(root_res), id(fn), _audit_tree_fingerprint(root_res))
    hit = _SECURITY_AUDIT_CACHE.get(key)
    if hit is not None:
        return copy.deepcopy(hit)
    res = fn(root_res)
    if len(_SECURITY_AUDIT_CACHE) > 8:
        _SECURITY_AUDIT_CACHE.clear()
    _SECURITY_AUDIT_CACHE[key] = copy.deepcopy(res)
    return res


def _drill_6_zero_withdrawal_and_security_gate(rec: _DrillRecorder, tmpdir: Path, root: Path, seed: int) -> None:
    """Verify WithdrawalForbiddenError, paper_only=True across all adapters, and security_audit 0 critical violations."""
    clock = _LogicalClock(_base_clock_ms(seed) + 500_000)
    ccxt_journal = cu.UniversalSentJournal(tmpdir / "d6_ccxt.jsonl")

    # 1. UniversalCcxtAdapter: withdraw() & transfer() MUST unconditionally raise WithdrawalForbiddenError
    sim_ex = cu.FakeCcxtExchange("binance", clock_fn=clock)
    sim_ad = cu.UniversalCcxtAdapter(sim_ex, ccxt_journal, paper_only=True, clock_fn=clock)

    withdraw_blocked = False
    try:
        sim_ad.withdraw("USDT", 100.0, "blocked-destination-address")
    except cu.WithdrawalForbiddenError:
        withdraw_blocked = True
    rec.check(withdraw_blocked is True, "UniversalCcxtAdapter.withdraw() failed to raise WithdrawalForbiddenError")

    transfer_blocked = False
    try:
        sim_ad.transfer("USDT", 100.0, "spot", "future")
    except cu.WithdrawalForbiddenError:
        transfer_blocked = True
    rec.check(transfer_blocked is True, "UniversalCcxtAdapter.transfer() failed to raise WithdrawalForbiddenError")

    # 2. Non-simulated exchange with withdraw=True or unverified non-withdrawal MUST raise WithdrawalForbiddenError
    bad_key_blocked = False
    try:
        cu.UniversalCcxtAdapter(
            _NonSimulatedProbeExchange(api_key_permissions={"withdraw": True, "trade": True}),
            ccxt_journal,
            paper_only=False,
            allow_live=True,
            clock_fn=clock,
        )
    except cu.WithdrawalForbiddenError:
        bad_key_blocked = True
    rec.check(bad_key_blocked is True, "live mode did not raise WithdrawalForbiddenError on withdraw=True API key")

    unverified_key_blocked = False
    try:
        cu.UniversalCcxtAdapter(
            _NonSimulatedProbeExchange(api_key_permissions=None),
            ccxt_journal,
            paper_only=False,
            allow_live=True,
            non_withdrawal_verified=False,
            clock_fn=clock,
        )
    except cu.WithdrawalForbiddenError:
        unverified_key_blocked = True
    rec.check(unverified_key_blocked is True, "live mode did not raise WithdrawalForbiddenError when non-withdrawal is unverified")

    # 3. paper_only=True enforcement across ALL 3 adapter families
    probe_ex = _NonSimulatedProbeExchange(api_key_permissions={"withdraw": False, "trade": True})
    paper_ad = cu.UniversalCcxtAdapter(probe_ex, ccxt_journal, clock_fn=clock)  # defaults: paper_only=True, allow_live=False
    rec.check(paper_ad.paper_only is True and paper_ad.allow_live is False, "UniversalCcxtAdapter default is not paper_only=True")

    ccxt_paper_blocked = False
    try:
        paper_ad.submit_order(f"d6-paper-s{seed}", "BTC", "buy", 0.01, 65_000.0)
    except cu.PaperOnlyModeError:
        ccxt_paper_blocked = True
    rec.check(ccxt_paper_blocked is True and probe_ex.create_order_calls == 0, "UniversalCcxtAdapter allowed non-simulated order while paper_only=True")

    inconsistent_flags_blocked = False
    try:
        cu.UniversalCcxtAdapter(probe_ex, ccxt_journal, paper_only=False, allow_live=False, clock_fn=clock)
    except cu.PaperOnlyModeError:
        inconsistent_flags_blocked = True
    rec.check(inconsistent_flags_blocked is True, "UniversalCcxtAdapter allowed paper_only=False without allow_live=True")

    cex_paper_blocked = False
    try:
        ca.make_binance_adapter(vs.SentJournal(tmpdir / "d6_cex.jsonl"), transport=_NonFakeCexTransportStub())
    except ca.PaperOnlyViolationError:
        cex_paper_blocked = True
    rec.check(cex_paper_blocked is True, "ProfiledCexAdapter allowed non-fake transport while paper_only=True")

    ifx_live_optin_blocked = False
    try:
        ia.IntafacedVenueAdapter(
            ia.FakeIntafacedExchange(seed=int(seed), start_ms=clock()),
            ia.IntafacedSentJournal(tmpdir / "d6_ifx.jsonl"),
            order_path="live",
            allow_live=False,
        )
    except PermissionError:
        ifx_live_optin_blocked = True
    rec.check(ifx_live_optin_blocked is True, "IntafacedVenueAdapter allowed order_path='live' without allow_live=True")

    ifx_live_transport_blocked = False
    try:
        ia.IntafacedVenueAdapter(
            _LiveIntafacedTransportStub(),  # type: ignore[arg-type]
            ia.IntafacedSentJournal(tmpdir / "d6_ifx2.jsonl"),
            order_path="paper",
        )
    except PermissionError:
        ifx_live_transport_blocked = True
    rec.check(ifx_live_transport_blocked is True, "IntafacedVenueAdapter allowed live transport while order_path='paper'")

    # 4. Run apex.security_audit.run_audit(root) -> ZERO critical violations!
    audit_report = _run_security_audit_cached(root)
    counts = audit_report.get("counts", {})
    critical_count = int(counts.get("CRITICAL", 0)) if isinstance(counts, Mapping) else -1
    critical_violations = list(audit_report.get("critical_violations", [])) if isinstance(audit_report.get("critical_violations"), list) else []
    checks_summary = dict(audit_report.get("checks", {})) if isinstance(audit_report.get("checks"), Mapping) else {}

    rec.evidence = {
        "ccxt_withdraw_blocked": withdraw_blocked,
        "ccxt_transfer_blocked": transfer_blocked,
        "ccxt_withdraw_key_blocked": bad_key_blocked,
        "ccxt_unverified_key_blocked": unverified_key_blocked,
        "ccxt_paper_only_enforced": ccxt_paper_blocked,
        "cex_paper_only_enforced": cex_paper_blocked,
        "intafaced_paper_only_enforced": ifx_live_optin_blocked and ifx_live_transport_blocked,
        "security_audit_ok": bool(audit_report.get("ok")),
        "security_audit_critical_count": critical_count,
        "security_audit_checks": {
            str(k): {
                "passed": bool(v.get("passed")),
                "files_scanned": int(v.get("files_scanned", 0)),
                "violations": int(v.get("violations", 0)),
            }
            for k, v in sorted(checks_summary.items())
            if isinstance(v, Mapping)
        },
    }

    first_crit = ""
    if critical_violations:
        v0 = critical_violations[0]
        first_crit = f" (e.g. {v0.get('check_id')} at {v0.get('file')}:{v0.get('line')}: {v0.get('message')})"
    rec.check(
        bool(audit_report.get("ok")) and critical_count == 0 and len(critical_violations) == 0,
        f"apex.security_audit.run_audit reported {critical_count} CRITICAL violation(s){first_crit}",
    )
    rec.check(len(checks_summary) >= 7, f"expected >= 7 static security checks, got {len(checks_summary)}")


# ------------------------------------------------------------------------------------------------ orchestrator & renderer
def run_paper_marathon(root: Union[Path, str] = Path("."), seed: int = 42) -> Dict[str, Any]:
    """Execute all 6 deterministic offline chaos & paper-marathon certification drills.

    Zero network calls, zero live orders, zero disk pollution (all journals live in ephemeral
    `tempfile.TemporaryDirectory()` folders). Returns a strict RFC-8259 JSON-safe scorecard.
    """
    root_path = Path(root).resolve()
    seed_int = int(seed)

    suite: Tuple[Tuple[str, str, Callable[[_DrillRecorder, Path], None]], ...] = (
        (
            "DRILL_1_NORMAL_MULTI_VENUE_CYCLE",
            "Normal 6-Venue Paper Execution, Precision, Fees & Wallet Aggregation",
            lambda rec, tmp: _drill_1_normal_multi_venue_cycle(rec, tmp, seed_int),
        ),
        (
            "DRILL_2_TIMEOUT_AFTER_ACCEPT_IDEMPOTENCY",
            "Timeout-After-Accept Reconciliation & Zero Double-Fill Proof",
            lambda rec, tmp: _drill_2_timeout_after_accept_idempotency(rec, tmp, seed_int),
        ),
        (
            "DRILL_3_HTTP_429_RATE_LIMIT_ISOLATION",
            "HTTP 429 Rate-Limit Storm Isolation & Reduction Reserve",
            lambda rec, tmp: _drill_3_http_429_rate_limit_isolation(rec, tmp, seed_int),
        ),
        (
            "DRILL_4_STALE_AND_CROSSED_BOOK_VETO",
            "Stale & Crossed Orderbook Opening Veto (Reductions Preserved)",
            lambda rec, tmp: _drill_4_stale_and_crossed_book_veto(rec, tmp, seed_int),
        ),
        (
            "DRILL_5_FLASH_CRASH_MARGIN_AND_HALT",
            "-25% Flash Crash Margin Breach, HALT & FLATTEN Fan-Out",
            lambda rec, tmp: _drill_5_flash_crash_margin_and_halt(rec, tmp, seed_int),
        ),
        (
            "DRILL_6_ZERO_WITHDRAWAL_AND_SECURITY_GATE",
            "Zero-Withdrawal Wall, Paper-Only Locks & Static Security Audit",
            lambda rec, tmp: _drill_6_zero_withdrawal_and_security_gate(rec, tmp, root_path, seed_int),
        ),
    )

    results: List[DrillResult] = [_execute_drill(did, title, fn) for did, title, fn in suite]
    passed_count = sum(1 for r in results if r.passed)
    total_count = len(results)
    certified_offline = (passed_count == total_count) and (total_count == len(DRILL_IDS))
    total_assertions = sum(r.assertions_checked for r in results)
    total_duration_ms = round(sum(r.duration_ms for r in results), 3)

    if certified_offline:
        summary_plain_english = (
            f"CERTIFIED OFFLINE ({passed_count}/{total_count} drills passed, {total_assertions} invariants verified, "
            f"seed={seed_int}): Multi-venue execution across Hyperliquid, Intafaced, Binance, OKX, Bybit, and Deribit "
            f"passed precision/fee accounting, timeout-after-accept zero-double-fill reconciliation, HTTP 429 fault "
            f"isolation, stale/crossed orderbook vetoes, -25% flash-crash margin HALT/FLATTEN, zero-withdrawal walls, "
            f"paper_only enforcement, and static security scanning with zero critical violations. "
            f"Offline certification only; live capital remains strictly disarmed."
        )
    else:
        failed_ids = ", ".join(r.drill_id for r in results if not r.passed)
        summary_plain_english = (
            f"NOT CERTIFIED OFFLINE ({passed_count}/{total_count} drills passed, {total_assertions} invariants checked, "
            f"seed={seed_int}): Failed drill(s): {failed_ids}. Resolve every reported failure_reason before "
            f"proceeding toward testnet soak or pre-live readiness."
        )

    report: Dict[str, Any] = _json_safe(
        {
            "schema_version": SCHEMA_VERSION,
            "certified_offline": certified_offline,
            "passed_count": passed_count,
            "total_count": total_count,
            "seed": seed_int,
            "root": root_path.as_posix(),
            "total_assertions_checked": total_assertions,
            "total_duration_ms": total_duration_ms,
            "drills": [r.to_dict() for r in results],
            "summary_plain_english": summary_plain_english,
            "offline_scope_notice": OFFLINE_SCOPE_NOTICE,
        }
    )
    # Fail fast if any non-RFC-8259 value (NaN/Infinity) ever crept into the scorecard
    json.dumps(report, allow_nan=False)
    return report


def render_marathon_markdown(report: Mapping[str, Any]) -> str:
    """Render a Pre-Live Certification Scorecard dict as clean GitHub-Flavored Markdown."""
    certified = bool(report.get("certified_offline"))
    passed_count = int(report.get("passed_count", 0))
    total_count = int(report.get("total_count", 0))
    seed = report.get("seed", "")
    total_assertions = int(report.get("total_assertions_checked", 0))
    total_duration_ms = report.get("total_duration_ms", 0.0)
    status_badge = "PASS (CERTIFIED OFFLINE)" if certified else "FAIL (NOT CERTIFIED)"

    lines: List[str] = [
        "# APEX Pre-Live Multi-Venue Chaos & Paper-Marathon Certification Scorecard",
        "",
        f"- **Verdict:** `{status_badge}` ({passed_count}/{total_count} drills passed)",
        f"- **Invariants Verified:** {total_assertions}",
        f"- **Deterministic Seed:** `{seed}`",
        f"- **Total Duration:** {total_duration_ms} ms",
        "",
        "## Summary",
        "",
        str(report.get("summary_plain_english") or ""),
        "",
        "## Drill Results",
        "",
        "| Drill ID | Drill Name | Status | Assertions | Duration (ms) | Failure Reason |",
        "|---|---|---|---:|---:|---|",
    ]

    drills = report.get("drills") or []
    for d in drills:
        if not isinstance(d, Mapping):
            continue
        mark = "PASS" if d.get("passed") else "FAIL"
        reason = str(d.get("failure_reason") or "-")
        reason_cell = reason.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{d.get('drill_id', '')}` | {d.get('name', '')} | **{mark}** | "
            f"{int(d.get('assertions_checked', 0))} | {d.get('duration_ms', 0.0)} | {reason_cell} |"
        )

    lines.extend(["", "## Key Evidence", ""])
    for d in drills:
        if not isinstance(d, Mapping):
            continue
        lines.append(f"### `{d.get('drill_id', '')}` — {d.get('name', '')}")
        if d.get("failure_reason"):
            lines.append(f"- **Failure:** `{d['failure_reason']}`")
        ev = d.get("evidence")
        if isinstance(ev, Mapping) and ev:
            for k, v in ev.items():
                if isinstance(v, (dict, list)):
                    rendered_v = json.dumps(v, sort_keys=True, allow_nan=False)
                else:
                    rendered_v = str(v)
                lines.append(f"- `{k}`: `{rendered_v}`")
        else:
            lines.append("- *(no evidence recorded)*")
        lines.append("")

    notice = str(report.get("offline_scope_notice") or OFFLINE_SCOPE_NOTICE)
    lines.append(f"> **Scope Notice:** {notice}")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.ops_paper_marathon",
        description="Run APEX's offline 6-drill multi-venue chaos & paper-marathon pre-live certification harness.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root for static security audit.")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic simulation seed (default: 42).")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit strict RFC-8259 JSON scorecard.")
    args = parser.parse_args(argv)

    report = run_paper_marathon(root=args.root, seed=args.seed)
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(render_marathon_markdown(report))
    return 0 if report["certified_offline"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
