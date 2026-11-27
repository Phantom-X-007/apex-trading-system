"""Offline proofs for the fund-admin NAV / HWM fee engine and prime-broker break reconciler."""

import ast
import copy
import json
import random
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from apex.fund import prime_admin_suite as pa
from apex.fund.prime_admin_suite import (
    BookCash,
    BookPosition,
    PrimeAdminError,
    SeriesCashflow,
    ShareSeriesState,
    admin_digest_series,
    build_prime_admin_snapshot,
    compute_fund_admin_nav,
    reconcile_prime_books,
    verify_prime_admin_snapshot,
)
from apex.replay_harness import prove_causality

D = Decimal
NOW = 1_800_000_000_000
ROOT = Path(__file__).resolve().parents[1]
ADDRESS = "0x" + "ab12" * 10


def series(sid="series_std_2_20", shares="1000", prior="1000", hwm="1000", mgmt="0", perf="20", hurdle="0"):
    return ShareSeriesState(sid, "std", D(shares), D(prior), D(hwm), D(mgmt), D(perf), D(hurdle))


def nav(states, ret="0", days="30", flows=(), crystallize=True, **kw):
    return compute_fund_admin_nav(states, now_ms=NOW, period_days=D(days), gross_return_pct=D(ret),
                                  cashflows=flows, crystallize=crystallize, **kw)


def row(result, sid="series_std_2_20"):
    return next(r for r in result["series_ledger"] if r["series_id"] == sid)


def clean_books():
    pos = [BookPosition("hyperliquid", "BTC-PERP", D("2"), D("100000")),
           BookPosition("binance", "ETH", D("10"), D("3500"))]
    cash = [BookCash("okx", "USDT", D("5000.00")), BookCash("custody_cold", "USDC", D("100.00"))]
    return pos, list(pos), cash, list(cash)


def snapshot(states=None, ret=D("1"), books=None, flows=(), cfg=None, now_ms=NOW):
    books = books or clean_books()
    return build_prime_admin_snapshot(states or [series()], ret, D("30"), *books, now_ms, cashflows=flows, cfg=cfg)


# --------------------------------------------------------------------------- module boundary


def test_module_flags_and_no_live_imports():
    assert pa.PAPER_SHADOW_ONLY is True and pa.LIVE_ORDER_CAPABLE is False
    assert pa.SCHEMA == "apex.prime_admin.v1"
    tree = ast.parse(Path(pa.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any(name.startswith("apex.live") for name in imported)
    assert not imported & {"socket", "urllib", "urllib.request", "requests", "http", "http.client", "subprocess"}


# --------------------------------------------------------------------------- NAV / HWM


def test_hwm_drawdown_and_recovery_charges_fee_only_above_hwm():
    down = nav([series()], ret="-10")
    r = row(down)
    assert r["ending_nav_per_share"] == D("900.00000000")
    assert r["perf_fee_per_share"] == 0 and r["perf_fee_usd"] == D("0.00") and r["underwater"]
    assert r["new_high_water_mark_per_share"] == D("1000")

    flat = nav(down["next_states"], ret="5")
    r = row(flat)
    assert r["ending_nav_per_share"] == D("945.00000000")  # recovered but still under the HWM
    assert r["perf_fee_usd"] == D("0.00") and r["underwater"]
    assert r["new_high_water_mark_per_share"] == D("1000")

    up = nav(flat["next_states"], ret="10")
    r = row(up)
    assert r["gross_nav_per_share"] == D("1039.50000000")
    assert r["perf_fee_per_share"] == D("7.90000000")  # 20% of the 39.50 above the HWM only
    assert r["perf_fee_usd"] == D("7900.00")
    assert r["ending_nav_per_share"] == D("1031.60000000")
    assert r["new_high_water_mark_per_share"] == D("1031.60000000") and not r["underwater"]
    assert up["nav_summary"]["total_perf_fees_crystallized_usd"] == D("7900.00")


def test_hurdle_floor_and_non_crystallized_accrual():
    # 10% annual hurdle over a full ACT/365 year: floor 1100, fee 20% of 50.
    r = row(nav([series(hurdle="10")], ret="15", days="365"))
    assert r["hurdle_floor_per_share"] == D("1100.00000000")
    assert r["perf_fee_per_share"] == D("10.00000000") and r["ending_nav_per_share"] == D("1140.00000000")
    # Inside the hurdle: no fee although above the HWM.
    assert row(nav([series(hurdle="10")], ret="9", days="365"))["perf_fee_usd"] == D("0.00")

    accrued = nav([series()], ret="10", crystallize=False)
    r = row(accrued)
    assert r["perf_fee_status"] == "ACCRUED" and r["perf_fee_accrued_usd"] == D("20000.00")
    assert r["perf_fee_crystallized_usd"] == D("0.00")
    assert r["new_high_water_mark_per_share"] == D("1000")  # HWM preserved until crystallization
    assert accrued["nav_summary"]["total_perf_fees_accrued_usd"] == D("20000.00")


def test_act_365_management_fee_exactness():
    r = row(nav([series(prior="100", hwm="100", mgmt="2", perf="0")], days="31"))
    # 100 * 2% * 31/365 = 0.169863013698... -> 0.16986301 per share
    assert r["mgmt_fee_per_share"] == D("0.16986301")
    assert r["mgmt_fee_usd"] == D("169.86")
    leap = row(nav([series(prior="365", hwm="365", mgmt="1", perf="0")], days="366"))
    assert leap["mgmt_fee_per_share"] == D("3.66000000")  # ACT/365, so 366 days charge 366/365 of a year
    # Exactly half of the last 8-dp unit rounds up (half away from zero).
    tiny = row(nav([series(prior="1", hwm="1", mgmt="0.0000005", perf="0")], days="365"))
    assert tiny["mgmt_fee_per_share"] == D("0.00000001")


def test_subscription_redemption_mint_burn_and_over_redemption():
    founder = ShareSeriesState("series_founder", "founder", D("100"), D("1000"), D("1000"), D(0), D("10"))
    flows = [SeriesCashflow("series_founder", "subscription", D("10225.00")),
             SeriesCashflow("series_founder", "redemption", D("20450.00"))]
    r = row(nav([founder], ret="2.5", flows=flows), "series_founder")
    assert r["ending_nav_per_share"] == D("1022.50000000")
    assert r["shares_minted"] == D("10.00000000") and r["shares_burned"] == D("20.00000000")
    assert r["ending_shares"] == D("90") and r["ending_net_nav_usd"] == D("92025.00")
    assert r["quantization_residual_usd"] == D("0.00")

    # Redeeming the full cent value (102,250.00 + 10,225.00 subscribed) burns every share exactly.
    full_exit = SeriesCashflow("series_founder", "redemption", D("112475.00"))
    out = row(nav([founder], ret="2.5", flows=[flows[0], full_exit]), "series_founder")
    assert out["ending_shares"] == 0 and out["ending_net_nav_usd"] == D("0.00")

    with pytest.raises(PrimeAdminError) as err:
        nav([founder], ret="2.5", flows=[SeriesCashflow("series_founder", "redemption", D("102250.01"))])
    assert err.value.code == "over_redemption"
    with pytest.raises(PrimeAdminError) as err:
        nav([founder], flows=[SeriesCashflow("series_unknown", "subscription", D("1.00"))])
    assert err.value.code == "unknown_series"
    with pytest.raises(PrimeAdminError) as err:
        nav([founder], flows=[SeriesCashflow("series_founder", "subscription", D("1.001"))])
    assert err.value.code == "cashflow_amount_precision"
    with pytest.raises(PrimeAdminError) as err:
        nav([founder], flows=[SeriesCashflow("series_founder", "subscription", D("1.00"), NOW + 1)])
    assert err.value.code == "future_cashflow"


def test_over_redemption_fails_closed_in_snapshot():
    doc = snapshot(flows=[SeriesCashflow("series_std_2_20", "redemption", D("10000000.00"))])
    assert doc["signoff_verdict"] == pa.HOLD
    assert {"stage": "nav", "code": "over_redemption"} in doc["rejections"]
    assert doc["nav_summary"] is None and verify_prime_admin_snapshot(doc)


def test_exact_usd_conservation_property():
    rng = random.Random(7)
    for _ in range(150):
        states, flows = [], []
        for i in range(rng.randint(1, 4)):
            sid = f"series_p{i}"
            prior = D(rng.randint(50_000_000, 300_000_000_000)).scaleb(-8)
            states.append(ShareSeriesState(
                sid, "std", D(rng.randint(0, 10**12)).scaleb(-8), prior,
                (prior * D(rng.choice(["0.8", "1", "1.2"]))).quantize(D("1E-8")), D(rng.randint(0, 300)).scaleb(-2),
                D(rng.randint(0, 3000)).scaleb(-2), D(rng.randint(0, 800)).scaleb(-2)))
            for _ in range(rng.randint(0, 3)):
                flows.append(SeriesCashflow(sid, "subscription", D(rng.randint(1, 10**9)).scaleb(-2)))
        ret = D(rng.randint(-3000, 3000)).scaleb(-2)
        result = compute_fund_admin_nav(states, now_ms=NOW, period_days=D(rng.randint(1, 400)),
                                        gross_return_pct=ret, cashflows=flows)
        s = result["nav_summary"]
        assert not result["accounting_errors"] and s["conservation_holds"]
        assert (s["ending_fund_gross_nav_usd"] - s["total_mgmt_fees_usd"] - s["total_perf_fees_usd"]
                + s["total_subscriptions_usd"] - s["total_redemptions_usd"]
                == s["ending_fund_net_nav_usd"] + s["quantization_residual_usd"])
        assert abs(s["quantization_residual_usd"]) <= s["residual_bound_usd"]
        for r in result["series_ledger"]:
            assert r["ending_nav_per_share"] == (r["gross_nav_per_share"] - r["mgmt_fee_per_share"]
                                                  - r["perf_fee_per_share"])
            assert r["ending_nav_per_share"].as_tuple().exponent >= -8
            assert r["ending_net_nav_usd"].as_tuple().exponent == -2


def test_gross_pnl_source_reports_allocation_residual():
    states = [series(shares="3"), series("series_founder", shares="7", perf="10")]
    result = compute_fund_admin_nav(states, now_ms=NOW, period_days=D("1"), gross_pnl_usd=D("100.00"))
    s = result["nav_summary"]
    assert s["opening_fund_nav_usd"] == D("10000.00") and s["gross_return_pct"] == D("1.000000000000")
    assert s["pnl_allocation_residual_usd"] == D("0.00")
    with pytest.raises(PrimeAdminError):
        compute_fund_admin_nav(states, now_ms=NOW, period_days=D("1"), gross_pnl_usd=D("1"),
                               gross_return_pct=D("1"))


# --------------------------------------------------------------------------- input rejection


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1.5, True, D("NaN"), D("Infinity"), "nan", "-1"])
def test_rejects_non_finite_float_bool_and_negative_shares(bad):
    state = {**series().__dict__, "shares_outstanding": bad}
    with pytest.raises(PrimeAdminError):
        nav([state])


@pytest.mark.parametrize("field, bad", [
    ("prior_nav_per_share", D("-1")), ("prior_nav_per_share", D("0")), ("high_water_mark_per_share", D("-5")),
    ("mgmt_fee_annual_pct", D("-0.5")), ("perf_fee_pct", D("-1")), ("perf_fee_pct", D("101")),
    ("hurdle_annual_pct", 0.5), ("mgmt_fee_annual_pct", False), ("prior_nav_per_share", D("1.000000001")),
])
def test_rejects_negative_nav_and_fee_rates(field, bad):
    with pytest.raises(PrimeAdminError):
        nav([{**series().__dict__, field: bad}])


@pytest.mark.parametrize("kwargs", [
    {"period_days": 30.0}, {"period_days": D("0")}, {"period_days": True}, {"gross_return_pct": 1.0},
    {"gross_return_pct": D("-100")}, {"gross_return_pct": D("NaN")}, {"now_ms": True}, {"now_ms": -1},
    {"now_ms": 1.0}, {"crystallize": 1},
])
def test_rejects_bad_period_inputs(kwargs):
    args = {"now_ms": NOW, "period_days": D("30"), "gross_return_pct": D("1"), "crystallize": True, **kwargs}
    with pytest.raises(PrimeAdminError):
        compute_fund_admin_nav([series()], **args)


@pytest.mark.parametrize("key", ["email", "investor_name", "full_name", "phone", "wallet_address",
                                 "private_key", "apiSecret", "mnemonic", "ssn", "contact_emails"])
def test_forbidden_pii_and_secret_keys_rejected(key):
    with pytest.raises(PrimeAdminError) as err:
        nav([{**series().__dict__, key: "x"}])
    assert err.value.code == "forbidden_key"
    doc = snapshot(cfg={"qty_tol": D(0), "meta": {"nested": [{key: "x"}]}})
    assert doc["signoff_verdict"] == pa.HOLD and doc["rejections"] == [{"stage": "config", "code": "forbidden_key"}]


@pytest.mark.parametrize("sid, code", [("alice.smith@example.com", "pii_value"), ("john_smith", "series_id"),
                                       ("series_" + "ab" * 32, "secret_value"), ("Series_X", "series_id")])
def test_pii_series_labels_rejected(sid, code):
    with pytest.raises(PrimeAdminError) as err:
        nav([series(sid)])
    assert err.value.code == code


def test_addresses_are_masked_and_never_stored():
    pos = [BookPosition("hyperliquid", ADDRESS, D("1"), D("10"))]
    doc = snapshot(states=[series("series_" + ADDRESS.lower())],
                   books=(pos, list(pos), [], []))
    text = json.dumps(doc)
    assert ADDRESS not in text and ADDRESS.lower() not in text
    masked = ADDRESS[:6] + "..." + ADDRESS[-4:]
    assert doc["reconciliation"]["rows"][0]["symbol"] == masked
    assert doc["series_ledger"][0]["series_id"] == "series_" + masked.lower()
    assert verify_prime_admin_snapshot(doc)


def test_rejection_codes_never_echo_inputs():
    doc = snapshot(states=[{**series().__dict__, "email": "alice@example.com"}])
    assert "alice" not in json.dumps(doc) and doc["rejections"] == [{"stage": "nav", "code": "forbidden_key"}]


# --------------------------------------------------------------------------- prime-broker reconciliation


def test_clean_books_are_ready_for_signoff():
    doc = snapshot()
    recon = doc["reconciliation"]
    assert recon["recon_status"] == "CLEAN" and recon["crit_break_count"] == 0
    assert recon["break_counts"]["MATCHED"] == 4
    assert doc["signoff_verdict"] == pa.READY and verify_prime_admin_snapshot(doc)


def test_every_break_type_detected_and_holds_signoff():
    internal_pos = [
        BookPosition("hyperliquid", "BTC-PERP", D("2"), D("100000")),
        BookPosition("binance", "ETH", D("10"), D("3500")),
        BookPosition("deribit", "BTC-OPT", D("-5"), D("4200"), D("1000.00")),
        BookPosition("okx", "SOL", D("100"), D("200")),  # venue lost it
    ]
    external_pos = [
        BookPosition("hyperliquid", "BTC-PERP", D("1.5"), D("100000")),  # qty break 0.5 BTC
        BookPosition("binance", "ETH", D("10"), D("3510")),  # 28.5 bp price break
        BookPosition("deribit", "BTC-OPT", D("-5"), D("4200"), D("1250.00")),  # cash break
        BookPosition("intafaced", "HYPE", D("50"), D("40")),  # ghost position
    ]
    internal_cash = [BookCash("custody_cold", "USDC", D("1000000.00")), BookCash("okx", "USDT", D("10.00"))]
    external_cash = [BookCash("custody_cold", "USDC", D("998000.00")), BookCash("binance", "USDT", D("75.00"))]
    recon = reconcile_prime_books(internal_pos, external_pos, internal_cash, external_cash, now_ms=NOW)
    by = {(r["kind"], r["venue"]): r for r in recon["rows"]}
    assert by["position", "hyperliquid"]["status"] == "QTY_BREAK"
    assert by["position", "hyperliquid"]["abs_notional_break_usd"] == D("50000.00")
    assert by["position", "hyperliquid"]["severity"] == "CRIT"
    assert by["position", "binance"]["status"] == "PRICE_BREAK" and by["position", "binance"]["severity"] == "WARN"
    assert by["position", "binance"]["px_diff_bp"] == D("28.49")
    assert by["position", "deribit"]["status"] == "CASH_BREAK"
    assert by["position", "deribit"]["abs_cash_break_usd"] == D("250.00")
    assert by["position", "okx"]["status"] == "MISSING_EXTERNAL" and by["position", "okx"]["severity"] == "CRIT"
    assert by["position", "intafaced"]["status"] == "MISSING_INTERNAL"
    assert by["position", "intafaced"]["severity"] == "CRIT"
    assert by["cash", "custody_cold"]["status"] == "CASH_BREAK" and by["cash", "custody_cold"]["severity"] == "CRIT"
    assert by["cash", "okx"]["status"] == "MISSING_EXTERNAL" and by["cash", "binance"]["status"] == "MISSING_INTERNAL"
    assert recon["recon_status"] == "BREAK_CRIT"
    assert recon["crit_break_count"] == 6
    assert recon["total_abs_cash_break_usd"] == D("2335.00")  # 250 + 2000 + 10 + 75
    assert recon["total_abs_notional_break_usd"] == D("72000.00")  # 50000 + 20000 + 2000
    for breaks in (["QTY_BREAK", "CASH_BREAK", "PRICE_BREAK", "MISSING_INTERNAL", "MISSING_EXTERNAL"]):
        assert recon["break_counts"][breaks] >= 1
    doc = snapshot(books=(internal_pos, external_pos, internal_cash, external_cash))
    assert doc["signoff_verdict"] == pa.HOLD and doc["reconciliation"]["recon_status"] == "BREAK_CRIT"
    assert verify_prime_admin_snapshot(doc)


@pytest.mark.parametrize("mutate, status", [
    (lambda e: e.__setitem__(0, BookPosition("hyperliquid", "BTC-PERP", D("2.001"), D("100000"))), "WARN"),
    (lambda e: e.__setitem__(1, BookPosition("binance", "ETH", D("10"), D("3500.5"))), "CLEAN"),
    (lambda e: e.__setitem__(0, BookPosition("hyperliquid", "BTC-PERP", D("-2"), D("100000"))), "BREAK_CRIT"),
    (lambda e: e.pop(), "BREAK_CRIT"),
])
def test_tolerances_and_severity(mutate, status):
    ipos, epos, icash, ecash = clean_books()
    mutate(epos)
    recon = reconcile_prime_books(ipos, epos, icash, ecash, now_ms=NOW)
    assert recon["recon_status"] == status
    doc = snapshot(books=(ipos, epos, icash, ecash))
    assert doc["signoff_verdict"] == (pa.READY if status == "CLEAN" else pa.HOLD)


def test_configurable_tolerances_and_invalid_books():
    ipos, epos, icash, ecash = clean_books()
    epos[0] = BookPosition("hyperliquid", "BTC-PERP", D("2.001"), D("100000"))
    ecash[0] = BookCash("okx", "USDT", D("5000.50"))
    loose = {"qty_tol": D("0.01"), "cash_tol_usd": D("1.00")}
    assert reconcile_prime_books(ipos, epos, icash, ecash, now_ms=NOW, cfg=loose)["recon_status"] == "CLEAN"
    with pytest.raises(PrimeAdminError) as err:
        reconcile_prime_books([BookPosition("ftx", "BTC", D(1), D(1))], [], [], [], now_ms=NOW)
    assert err.value.code == "venue"
    with pytest.raises(PrimeAdminError) as err:
        reconcile_prime_books(ipos + ipos[:1], epos, icash, ecash, now_ms=NOW)
    assert err.value.code == "duplicate_book_row"
    with pytest.raises(PrimeAdminError):
        reconcile_prime_books([BookPosition("okx", "BTC", 1.0, D(1))], [], [], [], now_ms=NOW)
    with pytest.raises(PrimeAdminError):
        reconcile_prime_books([], [], [], [], now_ms=NOW, cfg={"qty_tol": D("-1")})
    doc = snapshot(books=([BookPosition("okx", "BTC", D("NaN"), D(1))], [], [], []))
    assert doc["signoff_verdict"] == pa.HOLD and doc["reconciliation"] is None
    assert doc["rejections"] == [{"stage": "reconciliation", "code": "qty"}]


# --------------------------------------------------------------------------- snapshot integrity


def test_snapshot_is_canonical_and_tamper_evident():
    sample = pa.offline_sample()
    first, second = build_prime_admin_snapshot(**sample), build_prime_admin_snapshot(**copy.deepcopy(sample))
    assert first == second and verify_prime_admin_snapshot(first)
    assert first["schema"] == "apex.prime_admin.v1" and first["signoff_verdict"] == pa.READY
    assert json.loads(json.dumps(first)) == first

    tampered = copy.deepcopy(first)
    tampered["nav_summary"]["total_perf_fees_usd"] = "0.00"
    assert not verify_prime_admin_snapshot(tampered)

    forged = copy.deepcopy(first)  # re-signed but internally inconsistent
    forged["nav_summary"]["total_mgmt_fees_usd"] = "1.00"
    forged["snapshot_sha256"] = pa._digest(forged)
    assert not verify_prime_admin_snapshot(forged)

    held = build_prime_admin_snapshot(**{**sample, "external_cash": []})
    assert held["signoff_verdict"] == pa.HOLD
    forged = copy.deepcopy(held)
    forged["signoff_verdict"] = pa.READY
    forged["snapshot_sha256"] = pa._digest(forged)
    assert not verify_prime_admin_snapshot(forged)

    live = copy.deepcopy(first)
    live["live_order_capable"] = True
    live["snapshot_sha256"] = pa._digest(live)
    assert not verify_prime_admin_snapshot(live)
    assert not verify_prime_admin_snapshot({"schema": "apex.prime_admin.v1", "snapshot_sha256": "0" * 64})
    assert not verify_prime_admin_snapshot(None)


def test_prove_causality_and_leaky_detector():
    base = {
        "series_states": [series().__dict__, series("series_founder", perf="10").__dict__],
        "gross_return_pct": D("1.25"), "period_days": D("1"),
        "internal_pos": [{"venue": "hyperliquid", "symbol": "BTC-PERP", "qty": D("1"), "mark_px": D("97000")}],
        "external_pos": [{"venue": "hyperliquid", "symbol": "BTC-PERP", "qty": D("1"), "mark_px": D("97000")}],
        "internal_cash": [], "external_cash": [],
    }
    frames = []
    for i, ret in enumerate(("1.25", "-2", "0.5", "3", "-0.75", "0")):
        frame = copy.deepcopy(base)
        frame["now_ms"] = NOW + i * 86_400_000
        frame["gross_return_pct"] = D(ret)
        if i == 2:
            frame["cashflows"] = [{"series_id": "series_founder", "kind": "subscription",
                                   "amount_usd": D("5000.00"), "effective_ms": NOW}]
        frames.append(frame)
    series_digests = admin_digest_series(frames)
    assert all(series_digests) and len(set(series_digests)) == len(frames)
    assert prove_causality(admin_digest_series, frames)["passed"]
    leaky = prove_causality(lambda rows: admin_digest_series(rows)[-1:] * len(rows), frames)
    assert not leaky["passed"]


# --------------------------------------------------------------------------- CLI


def test_cli_offline_sample_atomic_write(tmp_path):
    out = tmp_path / "state" / "prime_admin.json"
    out.parent.mkdir()
    out.write_text("old", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-X", "specialize=0", "-m", "apex.fund.prime_admin_suite", "--offline-sample",
         "--out", str(out)], cwd=ROOT, capture_output=True, text=True, check=True)
    assert "READY_FOR_SIGNOFF" in proc.stdout
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert verify_prime_admin_snapshot(doc) and doc["now_ms"] == pa.SAMPLE_NOW_MS
    assert sorted(p.name for p in out.parent.iterdir()) == ["prime_admin.json"]
    text = out.read_text(encoding="utf-8")
    assert "@" not in text and "0x" not in text
    bad = subprocess.run([sys.executable, "-X", "specialize=0", "-m", "apex.fund.prime_admin_suite",
                          "--out", str(out)], cwd=ROOT, capture_output=True, text=True)
    assert bad.returncode != 0


def test_atomic_write_failure_keeps_previous_file(tmp_path, monkeypatch):
    out = tmp_path / "prime_admin.json"
    out.write_text("previous", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk")

    monkeypatch.setattr(pa.os, "replace", boom)
    with pytest.raises(OSError):
        pa.write_json_atomic(out, {"a": 1})
    assert out.read_text(encoding="utf-8") == "previous"
    assert [p.name for p in tmp_path.iterdir()] == ["prime_admin.json"]
