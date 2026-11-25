"""Offline unit tests for Sprint 7 hardening deliverables:
  - Audit V07: manipulation/freeze tail shock (`frozen_and_settled`) + causal universe filter (`filter_manipulation_risk_universe`)
  - Audit Y05 / E13: `scripts/fund_tick.py` opt-in `--mode all|trading|research|fwd_desk` split & independent locks
  - Audit Y15: production `deploy/requirements.txt` free of pytest + offline `scripts/verify_image_pins.py` verifier
  - Audit S13 + S17: `apex/registry.py` pilot accuracy + `docs/CAUSALITY_PARITY_2026-11-20.md` S17 balance correction
"""
from __future__ import annotations

import copy
import importlib.util
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import registry as REG
from apex import risk_guardrails as RG
from apex import stress_committee as sc
from apex.desk.risk import RiskLimits, review

REPO = Path(__file__).resolve().parents[1]


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ================================================================================================ Audit V07: frozen_and_settled shock
def test_v07_frozen_and_settled_shock_is_present_deterministic_and_unprotected_by_stops():
    targets = {
        "as_of": "2026-11-20",
        "binance_sleeve_perps": {"BTC": 0.03, "ETH": -0.03, "SOL": 0.03, "JELLY": -0.035, "XPL": -0.025},
        "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0},
    }
    inp = {"targets": targets, "band": {}, "fade": {}, "throttle": 1.0, "modes": {}, "missing": []}
    spec_main = sc.books(builder=False, mainnet_equity=5_000)["mainnet"]      # a fixed size: the default reads the PC's config.json cap
    book_main = sc.build_book(spec_main, inp, with_fade=False)

    shocks_a = {s.name: s for s in sc.synthetic_shocks(book_main)}
    shocks_b = {s.name: s for s in sc.synthetic_shocks(book_main)}
    assert "frozen_and_settled" in shocks_a
    sa, sb = shocks_a["frozen_and_settled"], shocks_b["frozen_and_settled"]
    assert sa.frozen_settle == sb.frozen_settle
    assert len(sa.frozen_settle) == 1
    victim, (settle_step, settle_px) = next(iter(sa.frozen_settle.items()))
    assert settle_step == 1 and settle_px == pytest.approx(2.5)
    assert book_main["weights"][victim] < 0 and sc.kind(victim) == "alt"

    # Mainnet 5% cap bounds a 2.5x short force-settlement to ~7.5% (+ flatten slippage on remaining legs),
    # and resting exchange stops CANNOT fill on a validator-frozen market.
    res_on = sc.simulate_shock(book_main, spec_main, sa, sc.Liquidity(), exch=True)
    res_off = sc.simulate_shock(book_main, spec_main, sa, sc.Liquidity(), exch=False)
    assert res_on["frozen_settled"] == 1
    assert res_on["exch_stops"] == 0 and res_on["stops_unfilled"] == 1
    assert res_off["stops_unfilled"] == 0 and res_off["frozen_settled"] == 1
    assert res_on["loss"] == pytest.approx(res_off["loss"], abs=1e-4)
    assert 0.07 <= res_on["loss"] <= 0.12
    assert res_on["account_liquidated"] is None
    assert res_on["pc_stop"] is not None and res_on["pc_stop"]["step"] == 1


def test_v07_frozen_coin_cannot_be_closed_during_freeze_and_huge_unclipped_leg_liquidates():
    spec_main = sc.books(builder=False, mainnet_equity=5_000)["mainnet"]
    # Step 0: BTC drops hard and triggers PC day stop; JELLY is frozen until step 2 and must stay unclosed during flatten.
    book = {"weights": {"BTC": 0.40, "JELLY": -0.05}, "parts": {"carry": {"BTC": 0.40, "JELLY": -0.05}, "band": {}, "fade": {}}}
    ret = pd.DataFrame({"BTC": [-0.10, 0.0, 0.0], "JELLY": [0.0, 0.0, 0.0]})
    fund = ret * 0.0
    shock = sc.Shock("freeze_test", "freeze blocks flatten", ret, fund, frozen_settle={"JELLY": (2, 2.5)})
    res = sc.simulate_shock(book, spec_main, shock, sc.Liquidity(), exch=False)
    assert res["pc_stop"]["step"] == 0
    assert res["frozen_settled"] == 1
    # Loss includes BTC -4% at step 0 PLUS JELLY -7.5% forced settlement at step 2 (JELLY was NOT flattened at step 0!).
    assert res["loss"] >= 0.04 + 0.075 - 1e-3

    # Unclipped testnet-style 80% short on one manipulated coin at 2.5x wipes the account (loss capped at 1.0).
    spec_test = sc.books(builder=False)["testnet"]
    huge = {"weights": {"XPL": -0.80}, "parts": {"carry": {"XPL": -0.80}, "band": {}, "fade": {}}}
    sh_huge = {s.name: s for s in sc.synthetic_shocks(huge)}["frozen_and_settled"]
    out = sc.simulate_shock(huge, spec_test, sh_huge, sc.Liquidity(), exch=True)
    assert out["account_liquidated"] == 1
    assert out["loss"] == pytest.approx(1.0) and math.isfinite(out["loss"])

    # Long-only book fallback still builds a deterministic adverse 0.4x freeze settlement.
    long_only = {"weights": {"SMALL": 0.05}, "parts": {"carry": {"SMALL": 0.05}, "band": {}, "fade": {}}}
    sh_long = {s.name: s for s in sc.synthetic_shocks(long_only)}["frozen_and_settled"]
    assert sh_long.frozen_settle == {"SMALL": (1, 0.4)}
    out_long = sc.simulate_shock(long_only, spec_main, sh_long, sc.Liquidity(), exch=True)
    assert out_long["loss"] == pytest.approx(0.05 * 0.6, abs=1e-4) and out_long["stops_unfilled"] == 1


# ================================================================================================ Audit V07: universe guardrail
def test_v07_filter_manipulation_risk_universe_ships_off_and_filters_when_enabled():
    candidates = {
        "BTC": {"listing_days": 1000, "hl_oi_share": 0.08, "is_hyperp": False},
        "ETH": {"listing_days": 30, "hl_oi_share": 0.50, "is_hyperp": False},          # exact inclusive boundaries -> kept
        "SOL": {"listing_days": 400, "hl_oi": 100.0, "global_oi": 400.0, "is_hyperp": False},  # computed 0.25 share -> kept
        "XPL": {"listing_days": 5, "hl_oi_share": 1.00, "is_hyperp": True},           # violates all three
        "JELLY": {"listing_days": 12, "hl_oi_share": 0.88, "is_hyperp": False},       # young + high HL OI share
        "HYPER_OLD": {"listing_days": 90, "hl_oi_share": 0.20, "is_hyperp": True},    # hyperp only
        "HL_DOM": {"listing_days": 120, "hl_oi_share": 0.62, "is_hyperp": False},     # OI concentration only
        "YOUNG": {"listing_days": 29.9, "hl_oi_share": 0.15, "is_hyperp": False},     # listing age only
    }
    snap = copy.deepcopy(candidates)

    # Ships OFF by default: keeps everything, drops nothing.
    kept_off, dropped_off = RG.filter_manipulation_risk_universe(candidates)
    assert kept_off == list(candidates.keys())
    assert dropped_off == {}

    # Enabled: keeps BTC, ETH, SOL; drops manipulation-prone names with clear reasons.
    kept, dropped = RG.filter_manipulation_risk_universe(candidates, enabled=True)
    assert kept == ["BTC", "ETH", "SOL"]
    assert set(dropped) == {"XPL", "JELLY", "HYPER_OLD", "HL_DOM", "YOUNG"}
    assert "hyperp" in dropped["XPL"] and "listing age" in dropped["XPL"] and "hl_oi_share" in dropped["XPL"]
    assert "listing age" in dropped["JELLY"] and "hl_oi_share" in dropped["JELLY"]
    assert "hyperp" in dropped["HYPER_OLD"]
    assert "hl_oi_share" in dropped["HL_DOM"]
    assert "listing age" in dropped["YOUNG"]

    # Opting out of exclude_hyperps allows HYPER_OLD through while still dropping young/high-OI coins.
    kept_allow_h, _ = RG.filter_manipulation_risk_universe(candidates, exclude_hyperps=False, enabled=True)
    assert "HYPER_OLD" in kept_allow_h and "XPL" not in kept_allow_h

    # Pure: input dictionary was never mutated.
    assert candidates == snap


def test_v07_filter_manipulation_risk_universe_edge_cases_and_fail_closed():
    bad_inputs = {
        "GOOD": {"listing_days": 60, "hl_oi_share": 0.10, "is_hyperp": False},
        "MISSING_AGE": {"hl_oi_share": 0.10, "is_hyperp": False},
        "NAN_AGE": {"listing_days": float("nan"), "hl_oi_share": 0.10, "is_hyperp": False},
        "MISSING_OI": {"listing_days": 60, "is_hyperp": False},
        "ZERO_GLOBAL_OI": {"listing_days": 60, "hl_oi": 10.0, "global_oi": 0.0, "is_hyperp": False},
        "OVER_ONE_SHARE": {"listing_days": 60, "hl_oi_share": 1.25, "is_hyperp": False},
        "MALFORMED": "not-a-dict",
    }
    kept, dropped = RG.filter_manipulation_risk_universe(bad_inputs, enabled=True)
    assert kept == ["GOOD"]
    assert set(dropped) == {"MISSING_AGE", "NAN_AGE", "MISSING_OI", "ZERO_GLOBAL_OI", "OVER_ONE_SHARE", "MALFORMED"}

    # Causality / independence: adding or mutating other coins never changes GOOD's verdict.
    kept_sub, dropped_sub = RG.filter_manipulation_risk_universe({"GOOD": bad_inputs["GOOD"]}, enabled=True)
    assert kept_sub == ["GOOD"] and dropped_sub == {}

    # Invalid thresholds raise ValueError even when disabled.
    with pytest.raises(ValueError):
        RG.filter_manipulation_risk_universe({}, min_listing_days=-1)
    with pytest.raises(ValueError):
        RG.filter_manipulation_risk_universe({}, min_listing_days=float("nan"))
    with pytest.raises(ValueError):
        RG.filter_manipulation_risk_universe({}, max_hl_oi_share=1.5)
    with pytest.raises(ValueError):
        RG.filter_manipulation_risk_universe({}, max_hl_oi_share=-0.01)


# ================================================================================================ Audit Y05 / E13: fund_tick split modes
def test_y05_e13_fund_tick_mode_parsing_partition_and_locks():
    ft = _load_script("fund_tick_sprint7", "scripts/fund_tick.py")

    # CLI mode parsing
    assert ft.parse_args([]).mode == "all"
    for mode in ("all", "trading", "research", "fwd_desk"):
        assert ft.parse_args(["--mode", mode]).mode == mode
    with pytest.raises(SystemExit):
        ft.parse_args(["--mode", "invalid_mode"])

    # Every isolated(...) step in scripts/fund_tick.py is partitioned cleanly between TRADING_STEPS and RESEARCH_STEPS.
    src = (REPO / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    source_steps = [line.strip().split('"')[1] for line in src.splitlines() if line.strip().startswith('isolated("')]
    assert len(source_steps) == len(set(source_steps))
    assert ft.TRADING_STEPS & ft.RESEARCH_STEPS == set()
    assert ft.TRADING_STEPS | ft.RESEARCH_STEPS == set(source_steps)
    assert ft.FWD_DESK_STEPS == {"fwd_desk"}

    # Mode routing checks
    for s in ("beat", "hl_limits", "stack_core_limits", "fund", "hl_books", "stack_core", "ledger", "hl_health", "heartbeat", "paper_ideas"):
        assert ft.step_enabled(s, "trading") is True
        assert ft.step_enabled(s, "research") is False
        assert ft.step_enabled(s, "fwd_desk") is False
        assert ft.step_enabled(s, "all") is True
    for s in ("hl_outcomes", "tape_lab", "committee", "llm_desk", "fwd_desk"):
        assert ft.step_enabled(s, "trading") is False
        assert ft.step_enabled(s, "research") is True
        assert ft.step_enabled(s, "all") is True
    assert ft.step_enabled("fwd_desk", "fwd_desk") is True
    assert ft.step_enabled("tape_lab", "fwd_desk") is False

    # Independent locks so research and standalone fwd_desk never contend with :06 trading
    assert ft.lock_for_mode("all") == ft.LOCK
    assert ft.lock_for_mode("trading") == ft.LOCK
    assert ft.lock_for_mode("research") != ft.LOCK
    assert ft.lock_for_mode("fwd_desk") != ft.LOCK
    assert ft.lock_for_mode("research") != ft.lock_for_mode("fwd_desk")


@pytest.mark.parametrize("mode", ["all", "trading", "research", "fwd_desk"])
def test_y05_e13_fund_tick_main_routes_exact_steps_and_isolates_locks(tmp_path, monkeypatch, mode):
    ft = _load_script(f"fund_tick_run_{mode}", "scripts/fund_tick.py")
    monkeypatch.setattr(ft, "LOCK", tmp_path / "tick.lock")
    monkeypatch.setattr(ft, "HEALTH", tmp_path / "health.json")

    ran = []
    real_isolated = ft.isolated
    monkeypatch.setattr(ft, "isolated", lambda label, fn: real_isolated(label, lambda: ran.append(label) or "ok"))

    # Holding tick.lock must NOT block research or fwd_desk modes!
    if mode in ("research", "fwd_desk"):
        (tmp_path / "tick.lock").write_text("99999 active-trading", encoding="utf-8")

    rc = ft.main(["--mode", mode], redirect_log=False)
    assert rc == 0
    assert ft._ACTIVE_MODE == "all"  # restored on exit
    assert set(ran) == set(ft.steps_for_mode(mode))
    assert not ft.lock_for_mode(mode).exists()  # mode lock released cleanly

    health = json.loads((tmp_path / "health.json").read_text(encoding="utf-8"))
    assert set(health["steps_s"]) == set(ran)

    # Holding the mode's OWN lock skips a duplicate run cleanly.
    ft.lock_for_mode(mode).write_text("99999 active-same-mode", encoding="utf-8")
    ran.clear()
    rc2 = ft.main(["--mode", mode], redirect_log=False)
    assert rc2 == 0 and ran == []


# ================================================================================================ Audit Y15: production image & pin verifier
def test_y15_repo_passes_image_pin_verification_and_has_no_pytest_in_prod_reqs():
    vp = _load_script("verify_image_pins_sprint7", "scripts/verify_image_pins.py")

    prod_lines = [
        line.split("#", 1)[0].strip().lower()
        for line in (REPO / "deploy" / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.split("#", 1)[0].strip()
    ]
    assert not any(p == "pytest" or p.startswith("pytest-") for p in prod_lines)

    report = vp.verify(REPO)
    assert report["ok"] is True, report["errors"]
    assert report["checked_requirements"] == len(prod_lines) > 0
    assert vp.main(["--root", str(REPO)]) == 0


def _write_deploy_fixture(root: Path, *, reqs: str, lock: str, dockerfile: str) -> None:
    (root / "deploy").mkdir(parents=True, exist_ok=True)
    (root / "deploy" / "requirements.txt").write_text(reqs, encoding="utf-8")
    (root / "requirements.lock").write_text(lock, encoding="utf-8")
    (root / "deploy" / "Dockerfile").write_text(dockerfile, encoding="utf-8")


GOOD_DOCKERFILE = """FROM python:3.13-slim
WORKDIR /app
COPY deploy/requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --only-binary :all: -r requirements.txt -c requirements.lock
COPY apex ./apex
RUN useradd --create-home --uid 1000 apex
USER apex
"""


def test_y15_verify_image_pins_catches_unpinned_pytest_and_dockerfile_regressions(tmp_path):
    vp = _load_script("verify_image_pins_neg", "scripts/verify_image_pins.py")

    # 1. Baseline fixture with multiline --hash continuation passes.
    good = tmp_path / "good"
    _write_deploy_fixture(
        good,
        reqs="numpy\npandas\n",
        lock="numpy==2.2.6 \\\n    --hash=sha256:deadbeef\npandas==2.3.3\n",
        dockerfile=GOOD_DOCKERFILE,
    )
    assert vp.verify(good)["ok"] is True

    # 2. Unpinned package in deploy/requirements.txt fails.
    unpinned = tmp_path / "unpinned"
    _write_deploy_fixture(unpinned, reqs="numpy\nccxt\n", lock="numpy==2.2.6\n", dockerfile=GOOD_DOCKERFILE)
    rep = vp.verify(unpinned)
    assert rep["ok"] is False and any("unpinned production requirement" in e and "ccxt" in e for e in rep["errors"])
    assert vp.main(["--root", str(unpinned)]) == 1

    # 3. pytest or pytest-* in deploy/requirements.txt fails.
    has_pytest = tmp_path / "has_pytest"
    _write_deploy_fixture(
        has_pytest,
        reqs="numpy\npytest\npytest-cov\n",
        lock="numpy==2.2.6\npytest==9.2.0\npytest-cov==6.0.0\n",
        dockerfile=GOOD_DOCKERFILE,
    )
    rep = vp.verify(has_pytest)
    assert rep["ok"] is False
    assert any("pytest" in e and "dev/test-only" in e for e in rep["errors"])
    assert any("pytest-cov" in e and "dev/test-only" in e for e in rep["errors"])

    # 4. Version specifier in deploy/requirements.txt (dual-pin drift) fails.
    dual_pin = tmp_path / "dual_pin"
    _write_deploy_fixture(dual_pin, reqs="numpy==2.2.6\n", lock="numpy==2.2.6\n", dockerfile=GOOD_DOCKERFILE)
    rep = vp.verify(dual_pin)
    assert rep["ok"] is False and any("requirements.lock" in e for e in rep["errors"])

    # 5. Unpinned entry in requirements.lock fails.
    loose_lock = tmp_path / "loose_lock"
    _write_deploy_fixture(loose_lock, reqs="numpy\n", lock="numpy>=2.0\n", dockerfile=GOOD_DOCKERFILE)
    rep = vp.verify(loose_lock)
    assert rep["ok"] is False and any("not an exact == pin" in e for e in rep["errors"])

    # 6. Dockerfile missing --only-binary :all:, missing -c requirements.lock, copying tests/, or running as root fails.
    bad_docker = tmp_path / "bad_docker"
    _write_deploy_fixture(
        bad_docker,
        reqs="numpy\n",
        lock="numpy==2.2.6\n",
        dockerfile="FROM python:3.13-slim\nCOPY deploy/requirements.txt ./\nRUN pip install -r requirements.txt\nCOPY tests ./tests\nUSER root\n",
    )
    rep = vp.verify(bad_docker)
    assert rep["ok"] is False
    joined = "\n".join(rep["errors"])
    assert "--only-binary :all:" in joined
    assert "-c requirements.lock" in joined
    assert "tests/" in joined
    assert "USER apex" in joined


# ================================================================================================ Audit S13 + S17: registry & parity doc
def test_s13_registry_accurately_names_stack_core_as_pilot_not_stale_stack_combo():
    by_name = {p.name: p for p in REG.REGISTRY}
    assert "The testnet account and the mainnet pilot run it" not in by_name["stack_combo"].evidence
    assert "stack_core" in by_name["stack_combo"].evidence
    assert "stack_core" in by_name["mainnet_pilot"].evidence
    assert "5 % coin cap" in by_name["mainnet_pilot"].evidence
    assert "no HYPE hedge" in by_name["stack_core"].evidence and "5x" in by_name["stack_core"].evidence


def test_s17_causality_parity_doc_and_math_confirm_5pct_cap_increases_dollar_balance():
    doc = (REPO / "docs" / "CAUSALITY_PARITY_2026-11-20.md").read_text(encoding="utf-8")
    assert "Audit S17" in doc
    assert "more** dollar-balanced, not less" in doc or "more* dollar-balanced, not less" in doc
    assert "-0.275" in doc and "-0.003" in doc

    # Mathematical verification of S01/S17: equal counts of longs/shorts with inverse-vol asymmetry
    # (lower-vol shorts get larger unclipped weights -> negative net); clipping at 5% makes net closer to 0.
    unclipped = {
        **{f"L{i}": 0.06 + 0.005 * i for i in range(16)},     # 16 longs, avg ~0.0975 -> sum +1.56
        **{f"S{i}": -(0.08 + 0.006 * i) for i in range(16)},  # 16 shorts, avg ~-0.125 -> sum -2.00
    }
    net_unclipped = sum(unclipped.values())
    d = review(unclipped, {}, 1.0, 0.0, cycle_id="s17-check", limits=RiskLimits(max_gross=2.0, max_coin=0.05, max_turnover=1e9, max_data_age_h=48.0))
    assert d.approved is True
    net_clipped = sum(d.targets.values())
    assert abs(net_unclipped) > 0.30
    assert abs(net_clipped) < 1e-9 < abs(net_unclipped)


def test_perp_book_post_passes_numeric_weight_to_ratelimit(monkeypatch):
    """Regression for live macro TypeError: apex/perp_book.py previously passed 'hl' (str) instead of info_weight(body)."""
    from apex import perp_book as pb
    from apex import ratelimit as rl
    from apex.data import funding as fd

    seen = []
    monkeypatch.setattr(rl, "acquire", lambda w, prio="research", *a, **kw: seen.append((w, prio)) or True)
    monkeypatch.setattr(rl, "charge", lambda w, *a, **kw: seen.append(("charge", w)))
    monkeypatch.setattr(fd, "_get", lambda url, payload: json.dumps([{"fundingRate": "0.0001", "time": 1}]).encode("utf-8"))

    body = {"type": "fundingHistory", "coin": "BTC", "startTime": 0, "endTime": 1000}
    ans = pb._post(body)
    assert isinstance(ans, list) and len(ans) == 1
    assert seen and isinstance(seen[0][0], int) and seen[0][0] == rl.info_weight(body) and seen[0][1] == "research"
