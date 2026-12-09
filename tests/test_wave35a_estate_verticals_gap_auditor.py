"""Wave 35-A (Pure Lane A) verification suite for `apex/estate_verticals_gap_auditor.py`.

Covers:
1. Constitutional posture: PAPER_SHADOW_ONLY, zero `apex.live` imports, stdlib-only, no writes, no floats.
2. Clean-CI degradation (no data/state): honest downgrade instead of rubber-stamping.
3. The 20-domain data-lake inventory: exact counts, secret-name skipping, utilization classification.
4. The 16 pillars: required fields, verified-vs-curated statuses, downgrade rules, exact Decimal maturity math.
5. The 8 missed frontiers and the executive summary / top-5 gap ranking.
6. Strict read-only behaviour (spy on `open`, tree fingerprints) and forbidden-zone refusal.
7. Viewer safety (no host paths, URLs, 0x addresses, hostile state values) and SHA-256 sealing/tamper detection.
"""
from __future__ import annotations

import ast
import builtins
import hashlib
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from apex import estate_verticals_gap_auditor as aud

NOW_MS = 1796003598482
REPO_ROOT = aud._default_repo_root()
Q2 = Decimal("0.01")

PILLAR_IDS = [f"P{i:02d}" for i in range(1, 17)]
FRONTIER_IDS = [f"F{i:02d}" for i in range(1, 9)]
DATASET_KEYS = [
    "data/archive/futures_um", "data/live_hl", "data/h1_fresh", "data/funding", "data/funding_raw", "data/binance_spot",
    "data/etf", "data/etf_live", "data/unlocks", "data/xyz", "data/binance_tradfi", "data/binance_bvol", "data/live_paxg",
    "data/listing_long", "data/futures_delist", "data/depth", "data/m1", "data/universe_ohlcv", "data/llama", "data/notices",
]
REQUIRED_PILLAR_KEYS = {
    "pillar_id", "name", "domain", "coverage_status", "maturity_score_0_100", "engines_built_count", "engine_modules",
    "datasets_available", "datasets_used", "live_money_capable", "what_is_covered", "what_is_missed_or_blocking",
    "highest_impact_next_upgrade", "legal_hard_line_1_5_clean",
}
REQUIRED_FRONTIER_KEYS = {
    "frontier_id", "title", "why_profitable", "current_status_in_apex", "missing_pieces", "estimated_capital_efficiency",
    "realistic_edge_profile", "legal_compliance_check", "actionable_build_plan", "priority_rank",
}
REQUIRED_DOMAIN_KEYS = {
    "dataset_key", "exists", "file_count", "assigned_engines", "utilization_status", "plain_english_edge_note",
}


# ---------------------------------------------------------------------------
# Synthetic estate builders (never touch the owner's real data or state)
# ---------------------------------------------------------------------------
def _touch(path: Path, size: int = 8) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def build_data_dir(root: Path, per_domain: int = 3, skip: Tuple[str, ...] = ()) -> Path:
    for spec in aud._DATASETS:
        if spec["rel"] in skip:
            continue
        for i in range(per_domain):
            _touch(root / spec["rel"] / f"file{i}.parquet", 10)
    return root


def _artifact_bodies(*, hot_path_wired: bool = False, kimchi: str = "177.05", weather: str = "offline_sample",
                     ab_fail: bool = True) -> Dict[str, Any]:
    five = {f"k{i}": "rust" for i in range(5)}
    return {
        "fleet_live_audit": {
            "schema": "apex.fleet_live_audit.v1", "data_origin": "local_verified",
            "operating_stance_summary": {
                "live_capable_modules": 32, "paper_shadow_modules": 428, "disarmed_bot_modules": 75, "oms_switches_enabled": 0,
                "oms_switches_total": 21, "oms_all_ship_off": True, "hard_lines_all_enforced": True, "total_modules_scanned": 591},
            "rust_hot_path": {"active_rust_kernels_count": 13, "hot_path_wired": hot_path_wired,
                              "kernel_groups": {"multichain_amm": five, "solana_amm": five, "speed_stack": {"a": "rust", "b": "rust", "c": "rust"}}},
            "mev_launch_lock": {"files_verified_ratio": "18/18", "status": "VERIFIED"},
            "standalone_fleet": {"all_disarmed_ready": True, "disarmed_bots_verified": 11, "present_bots": 11, "total_bots_expected": 11},
        },
        "universal_strategy_registry": {"schema": "apex.universal_strategy_registry.v1", "data_origin": "local_verified",
                                        "summary": {"total_modules": 138, "active_strategy_count": 65, "curated_count": 138,
                                                    "by_status": {"LIVE_CAPABLE_CORE": 6, "SUPPORT_HELPER": 50}}},
        "paper_book_health_audit": {"schema": "apex.paper_book_health_audit.v1", "active_fleet_health": "HEALTHY_LIVE",
                                    "bucket_counts": {"ACTIVE_LIVE_TICKING": 11, "HISTORICAL_ARCHIVE": 12}},
        "master_fund_ab": {"schema": "apex.master_fund_ab.v1", "registry_trials": 320,
                           "study_1_summary": {"bars_passed": 4, "bars_total": 6, "verdict": "FAIL" if ab_fail else "PASS"},
                           "study_2_summary": {"bars_passed": 3, "bars_total": 6, "verdict": "FAIL" if ab_fail else "PASS"},
                           "study_3_meta": {"bars_passed": 7 if ab_fail else 10, "bars_total": 10, "ab_superiority_confirmed": True}},
        "cross_exchange_edge_matrix": {"schema": "apex.cross_exchange_edge_matrix.v1", "edge_count": 12, "active_venues": ["a"] * 7},
        "secrets_frontier_live": {"schema": "apex.secrets_frontier_live.v1", "engines_total": 6, "engines_verified_count": 6},
        "composable_pod_stack": {"preset": "FULL_10_DESK_MASTER_FUND", "available_presets": [{}] * 6},
        "venue_measurements": {"schema": "apex.venue_measurements_live.v1", "data_origin": "live_public",
                               "upbit_kimchi": {"premium_bp": kimchi},
                               "hl_stable_peg": {"peg_deviation_bp": "-9.5"},
                               "recorders_provenance": {"i2_weather_markets": weather, "g2_ground_truth": "live_public",
                                                        "r1_usd_rate_map": "live_public"}},
    }


def build_state_dir(root: Path, *, evidence: bool = True, artifacts: bool = True, with_forbidden: bool = True, **kw: Any) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if evidence:
        names = set()
        for spec in list(aud._PILLARS) + list(aud._DATASETS):
            names.update(spec["evidence"])
        for name in sorted(names):
            if name.endswith(".json"):
                _write_json(root / name, {})
            else:
                _touch(root / name / "marker.txt")
    if artifacts:
        for key, body in _artifact_bodies(**kw).items():
            fname = dict(aud._STATE_ARTIFACTS)[key]
            _write_json(root / fname, body)
    if with_forbidden:  # sentinels the auditor must never open
        _write_json(root / "mainnet" / "ARMED", {"armed": True})
        _touch(root / "mainnet" / "run.ps1")
        _touch(root / "testnet" / "run.ps1")
        _touch(root / "mainnet.env")
        _touch(root / ".env")
        _touch(root / "keys.json")
    return root


def make_fake_repo(root: Path) -> Path:
    apex = root / "apex"
    apex.mkdir(parents=True)
    (apex / "reader_live.py").write_text('DATA = "data/live_hl"\n', encoding="utf-8")
    (apex / "reader_funding.py").write_text('X = "funding_raw"\n', encoding="utf-8")
    (apex / "reader_m1.py").write_text('Y = "data/m1"\n', encoding="utf-8")
    (apex / "reader_unlocks.py").write_text("from apex.data.unlocks import load\n", encoding="utf-8")
    return root


@pytest.fixture(scope="module")
def full_env(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, Path]:
    base = tmp_path_factory.mktemp("w35a_full")
    return {"data": build_data_dir(base / "data"), "state": build_state_dir(base / "state")}


@pytest.fixture(scope="module")
def full_snap(full_env: Dict[str, Path]) -> Dict[str, Any]:
    return aud.build_estate_verticals_gap_audit_snapshot(full_env["data"], full_env["state"], NOW_MS)


@pytest.fixture(scope="module")
def ci_snap() -> Dict[str, Any]:
    return aud.build_estate_verticals_gap_audit_snapshot(None, None, NOW_MS)


def _by_id(items: List[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    return {i[key]: i for i in items}


def _expected_maturity(p: Dict[str, Any]) -> Decimal:
    """Independent re-implementation of the documented maturity formula from a pillar's own output."""
    caps = {"LIVE_CAPABLE_DISARMED": 85, "COVERED_REAL_DATA_VERIFIED": 80, "BUILT_BUT_UNDER_EXPLOITED": 60,
            "PARTIAL_OFFLINE_ONLY": 45, "MISSED_UNBUILT_OPPORTUNITY": 10}
    parts = [(Decimal(45), Decimal(p["engines_built_count"]) / Decimal(p["engines_expected_count"])),
             (Decimal(20), Decimal(len(p["state_evidence_present"])) / Decimal(len(p["state_evidence_present"]) + len(p["state_evidence_missing"]))),
             (Decimal(10), Decimal(1) if p["live_money_capable"] else Decimal(0))]
    if p["datasets_expected"]:
        parts.append((Decimal(25), Decimal(len(p["datasets_used"])) / Decimal(len(p["datasets_expected"]))))
    blend = sum(w * r for w, r in parts) / sum(w for w, _ in parts)
    base = (Decimal(caps[p["coverage_status"]]) * blend).quantize(Q2, rounding="ROUND_HALF_UP")
    penalty = sum((a["points"] for a in p["maturity_adjustments"]), Decimal(0))
    return max(Decimal(0), base - penalty).quantize(Q2, rounding="ROUND_HALF_UP")


# ---------------------------------------------------------------------------
# 1. Constitutional posture
# ---------------------------------------------------------------------------
def test_constitutional_flags_schema_and_version() -> None:
    assert aud.PAPER_SHADOW_ONLY is True
    assert aud.LIVE_ORDER_CAPABLE is False
    assert aud.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert aud.SCHEMA == "apex.estate_verticals_gap_audit.v1"
    assert aud.TARGET_CONTROL_CENTER_VERSION == "26.10.0"
    assert aud.ALL_COVERAGE_STATUSES == (
        "LIVE_CAPABLE_DISARMED", "COVERED_REAL_DATA_VERIFIED", "BUILT_BUT_UNDER_EXPLOITED",
        "PARTIAL_OFFLINE_ONLY", "MISSED_UNBUILT_OPPORTUNITY")
    assert aud.ALL_UTILIZATION_STATUSES == (
        "ACTIVELY_EXPLOITED", "UNDER_EXPLOITED_ON_DISK", "UNCONNECTED_GOLDMINE", "MISSING_IN_ENV")


def test_ast_purity_stdlib_only_no_writes_no_floats() -> None:
    src = Path(aud.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib = {"__future__", "argparse", "ast", "hashlib", "hmac", "json", "os", "re", "time", "datetime", "decimal", "pathlib", "typing"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                imported.add(a.name.split(".")[0])
                assert not a.name.startswith("apex")
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None
            imported.add(node.module.split(".")[0])
            assert not node.module.startswith("apex")
    assert imported <= stdlib, imported - stdlib
    # no write-capable calls anywhere
    banned_attrs = {"write_text", "write_bytes", "mkdir", "unlink", "rmdir", "remove", "rename", "touch", "makedirs",
                    "system", "popen", "chmod", "symlink_to", "truncate"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in banned_attrs, node.attr
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
            mode = node.args[1].value if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) else "r"
            assert set(str(mode)) <= {"r", "b"}, mode
        if isinstance(node, ast.Constant) and isinstance(node.value, float):
            pytest.fail("float constant in an audit module (scores must be Decimal)")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"float", "eval", "exec", "__import__", "compile"}


# ---------------------------------------------------------------------------
# 2. Clean-CI degradation
# ---------------------------------------------------------------------------
def test_clean_ci_fallback_is_honest_and_complete(ci_snap: Dict[str, Any]) -> None:
    assert ci_snap["degraded_clean_ci"] is True and ci_snap["data_origin"] == "degraded_clean_ci"
    lake = ci_snap["data_lake"]
    assert lake["data_lake_verified"] is False and lake["data_dir_supplied"] is False
    assert [d["dataset_key"] for d in lake["domains"]] == DATASET_KEYS
    assert all(d["utilization_status"] == "MISSING_IN_ENV" and not d["exists"] and d["file_count"] == 0 for d in lake["domains"])
    assert lake["utilization_counts"]["MISSING_IN_ENV"] == 20
    assert lake["data_lake_utilization_pct"] == Decimal("0.00")
    assert len(ci_snap["pillars"]) == 16 and len(ci_snap["missed_frontiers"]) == 8
    # nothing that needs real data or state evidence may be rubber-stamped as covered
    pillars = _by_id(ci_snap["pillars"], "pillar_id")
    for pid in ("P03", "P06"):
        assert pillars[pid]["curated_target_status"] == "COVERED_REAL_DATA_VERIFIED"
        assert pillars[pid]["coverage_status"] == "PARTIAL_OFFLINE_ONLY"
        assert "Downgraded" in pillars[pid]["status_downgrade_reason"]
    assert not any(p["coverage_status"] == "COVERED_REAL_DATA_VERIFIED" for p in ci_snap["pillars"])
    assert "unverified" in ci_snap["summary"]["plain_english_executive_verdict"]
    assert all("state directory" in p["what_is_missed_or_blocking"] for p in ci_snap["pillars"])


@pytest.mark.parametrize("bad", ["", "does-not-exist-w35a", 12345])
def test_missing_or_nonsense_dirs_degrade_like_none(tmp_path: Path, bad: Any) -> None:
    value = bad if not isinstance(bad, str) or not bad else str(tmp_path / bad)
    snap = aud.build_estate_verticals_gap_audit_snapshot(value, value, NOW_MS)
    assert snap["degraded_clean_ci"] is True
    assert snap["summary"]["status_counts"] == aud.build_estate_verticals_gap_audit_snapshot(None, None, NOW_MS)["summary"]["status_counts"]


@pytest.mark.parametrize("bad", [-1, True, "1", 1.5])
def test_now_ms_validation(bad: Any) -> None:
    with pytest.raises(ValueError):
        aud.build_estate_verticals_gap_audit_snapshot(None, None, bad)


# ---------------------------------------------------------------------------
# 3. Data-lake inventory
# ---------------------------------------------------------------------------
def test_dataset_catalogue_is_the_20_required_domains() -> None:
    assert [d["key"] for d in aud._DATASETS] == DATASET_KEYS
    assert len(set(DATASET_KEYS)) == 20
    for d in aud._DATASETS:
        assert d["note"] and "://" not in d["note"]


def test_inventory_exact_counts_sizes_and_secret_skipping(tmp_path: Path) -> None:
    data = tmp_path / "data"
    for i in range(4):
        _touch(data / "live_hl" / f"C{i}_1h.parquet", 100)
    _touch(data / "live_hl" / "SEEDUSDT.parquet", 50)      # a coin ticker that merely contains "seed" must still count
    _touch(data / "live_hl" / "deep" / "x.parquet", 25)
    for secret in (".env", ".env.local", "key.pem", "wallet.key", "run.ps1", "id.json"):
        _touch(data / "live_hl" / secret, 999)
    (data / "depth").mkdir(parents=True)                    # exists but empty -> not present
    lake = aud.audit_data_lake_utilization(data, None, repo_root=make_fake_repo(tmp_path / "repo"))
    live = _by_id(lake["domains"], "dataset_key")["data/live_hl"]
    assert live["exists"] is True and live["file_count"] == 6
    assert live["size_mb"] == (Decimal(100 * 4 + 50 + 25) / Decimal(1024 * 1024)).quantize(Q2)
    depth = _by_id(lake["domains"], "dataset_key")["data/depth"]
    assert depth["exists"] is False and depth["utilization_status"] == "MISSING_IN_ENV"
    assert lake["total_files"] == 6 and lake["domains_present_count"] == 1


def test_file_count_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aud, "MAX_FILES_PER_DOMAIN", 5)
    data = tmp_path / "data"
    for i in range(12):
        _touch(data / "live_hl" / f"f{i}.parquet")
    d = _by_id(aud.audit_data_lake_utilization(data)["domains"], "dataset_key")["data/live_hl"]
    assert d["file_count"] == 5 and d["file_count_truncated"] is True


def test_utilization_classification_rules(tmp_path: Path) -> None:
    repo = make_fake_repo(tmp_path / "repo")
    data = build_data_dir(tmp_path / "data")
    state = tmp_path / "state"
    _touch(state / "paper" / "m.txt")
    _write_json(state / "funding_basis.json", {})
    lake = aud.audit_data_lake_utilization(data, state, repo_root=repo)
    st = {d["dataset_key"]: d["utilization_status"] for d in lake["domains"]}
    assert st["data/live_hl"] == "ACTIVELY_EXPLOITED"          # wired + curated claim + evidence 'paper'
    assert st["data/funding_raw"] == "ACTIVELY_EXPLOITED"       # wired + claim + evidence funding_basis.json
    assert st["data/m1"] == "UNDER_EXPLOITED_ON_DISK"           # wired but no registered book (claim False)
    assert st["data/unlocks"] == "UNDER_EXPLOITED_ON_DISK"
    assert st["data/h1_fresh"] == "UNCONNECTED_GOLDMINE"        # on disk, no engine references it
    assert st["data/archive/futures_um"] == "UNCONNECTED_GOLDMINE"
    counts = lake["utilization_counts"]
    assert sum(counts.values()) == 20 and counts["ACTIVELY_EXPLOITED"] == 2 and counts["UNDER_EXPLOITED_ON_DISK"] == 2
    # utilization pct = (2 x 1.00 + 2 x 0.40 + 16 x 0.00) / 20 present domains
    assert lake["data_lake_utilization_pct"] == Decimal("14.00")
    # claim without state evidence is only under-exploited
    lake2 = aud.audit_data_lake_utilization(data, tmp_path / "empty_state", repo_root=repo)
    assert _by_id(lake2["domains"], "dataset_key")["data/live_hl"]["utilization_status"] == "UNDER_EXPLOITED_ON_DISK"


DATASET_SAMPLES: Dict[str, Tuple[List[str], List[str]]] = {
    "data/archive/futures_um": (["x='futures_um'", "load_binance_archive(a)", "from apex.data.hourly import h", "from apex.data.perp_universe import u",
                                  "p='data/archive'"], ["archive note"]),
    "data/live_hl": (["p='data/live_hl'"], ["live hl"]),
    "data/h1_fresh": (["h1_fresh/BTC"], ["h1"]),
    "data/funding": (["p='data/funding/x'", "from apex.data.funding import f"], ["data/funding_raw/x"]),
    "data/funding_raw": (["funding_raw"], ["funding"]),
    "data/binance_spot": (["binance_spot"], ["spot"]),
    "data/etf": (["data/etf/x", 'ROOT / "etf"'], ["data/etf_live/x"]),
    "data/etf_live": (["etf_live"], ["etf"]),
    "data/unlocks": (["data/unlocks", "from apex.data.unlocks import u", "from .unlocks import u"], ["unlock"]),
    "data/xyz": (["data/xyz", "from apex.hl_xyz import x", 'D / "xyz"'], ["xyz_orb"]),
    "data/binance_tradfi": (["binance_tradfi"], ["tradfi"]),
    "data/binance_bvol": (["binance_bvol", "from apex.data.bvol import b"], ["bvol"]),
    "data/live_paxg": (["live_paxg"], ["paxg"]),
    "data/listing_long": (["listing_long"], ["listing"]),
    "data/futures_delist": (["futures_delist"], ["delist"]),
    "data/depth": (["data/depth", "from apex.data.depth import d"], ["depth"]),
    "data/m1": (["data/m1/x", 'R / "m1"', "import scalp1m", "deep1m", "m1search"], ["data/m1_oos"]),
    "data/universe_ohlcv": (["universe_ohlcv", "from apex.data.perp_ohlcv import p"], ["ohlcv"]),
    "data/llama": (["llama"], ["lama"]),
    "data/notices": (["data/notices", "from apex.data.notices import n", "hl_notice"], ["notice"]),
}


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_dataset_reference_matching_and_prefilter_agree(key: str) -> None:
    positives, negatives = DATASET_SAMPLES[key]
    for text in positives:
        assert key in aud._datasets_in_text(text), (key, text)
        assert aud._dataset_matches(key, text)
    for text in negatives:
        assert key not in aud._datasets_in_text(text), (key, text)
    # every regex alternative is protected by a literal prefilter that also matches (no silent under-counting)
    assert set(aud._DATASET_LITERALS) == set(aud._DATASET_PATTERNS) == set(DATASET_KEYS)


def test_auditor_and_catalogue_modules_are_not_counted_as_consumers() -> None:
    consumers = aud._scan_dataset_consumers(REPO_ROOT)
    assert "apex/estate_verticals_gap_auditor.py" not in consumers
    assert "apex/data_contracts.py" not in consumers
    assert not any(rel.startswith("apex/app/") for rel in consumers)


# ---------------------------------------------------------------------------
# 4. The 16 pillars
# ---------------------------------------------------------------------------
def test_pillar_catalogue_shape(full_snap: Dict[str, Any]) -> None:
    pillars = full_snap["pillars"]
    assert [p["pillar_id"] for p in pillars] == PILLAR_IDS
    names = " | ".join(p["name"] for p in pillars)
    for fragment in ("Hyperliquid Core Perps", "Intraday 1h/15m", "Funding Dispersion", "Volatility Risk Premium", "Token Unlocks",
                     "TradFi / HIP-3", "Liquidation Cascades", "Solana Atomic MEV", "EVM, HyperEVM", "Collateral Stacking",
                     "Prediction Markets", "Bubblemap Meme Shield", "Center Book", "Cross-Sectional Stat-Arb", "Stablecoin Depeg",
                     "Rust Speed-Stack"):
        assert fragment in names, fragment
    for p in pillars:
        assert REQUIRED_PILLAR_KEYS <= set(p)
        assert p["coverage_status"] in aud.ALL_COVERAGE_STATUSES
        assert isinstance(p["maturity_score_0_100"], Decimal) and Decimal(0) <= p["maturity_score_0_100"] <= Decimal(100)
        assert p["maturity_score_0_100"] == p["maturity_score_0_100"].quantize(Q2)
        assert p["legal_hard_line_1_5_clean"] is True
        assert p["engines_built_count"] == len(p["engine_modules"]) > 0
        assert set(p["datasets_used"]) <= set(p["datasets_available"]) <= set(p["datasets_expected"])
        assert p["what_is_covered"] and p["what_is_missed_or_blocking"] and p["highest_impact_next_upgrade"]
        assert all("\\" not in m and ":" not in m for m in p["engine_modules"])


def test_every_cited_engine_exists_and_parses_in_this_repo(ci_snap: Dict[str, Any]) -> None:
    for p in ci_snap["pillars"]:
        assert p["engine_modules_missing"] == [], (p["pillar_id"], p["engine_modules_missing"])
        assert p["engines_built_count"] == p["engines_expected_count"]
    for d in ci_snap["data_lake"]["domains"]:
        spec = aud._DATASET_BY_KEY[d["dataset_key"]]
        assert len(d["assigned_engines"]) == len(spec["engines"]), d["dataset_key"]
    for f in ci_snap["missed_frontiers"]:
        for ref in f["building_blocks_absent"]:
            assert ref.startswith(("data/", "external: ")), (f["frontier_id"], ref)   # no repo file is missing


def test_with_full_evidence_every_pillar_meets_its_curated_target(full_snap: Dict[str, Any]) -> None:
    for p in full_snap["pillars"]:
        assert p["coverage_status"] == p["curated_target_status"], p["pillar_id"]
        assert p["status_downgrade_reason"] is None
    counts = full_snap["summary"]["status_counts"]
    assert counts == {"LIVE_CAPABLE_DISARMED": 4, "COVERED_REAL_DATA_VERIFIED": 2, "BUILT_BUT_UNDER_EXPLOITED": 6,
                      "PARTIAL_OFFLINE_ONLY": 4, "MISSED_UNBUILT_OPPORTUNITY": 0}
    live = {p["pillar_id"] for p in full_snap["pillars"] if p["coverage_status"] == "LIVE_CAPABLE_DISARMED"}
    assert live == {"P01", "P08", "P09", "P16"}


def test_maturity_is_exact_decimal_math_and_status_capped(full_snap: Dict[str, Any], ci_snap: Dict[str, Any]) -> None:
    caps = aud._STATUS_CAP
    for snap in (full_snap, ci_snap):
        for p in snap["pillars"]:
            assert p["maturity_score_0_100"] == _expected_maturity(p), p["pillar_id"]
            assert p["maturity_score_0_100"] <= caps[p["coverage_status"]]
    assert aud._maturity("LIVE_CAPABLE_DISARMED", Decimal(1), Decimal(1), Decimal(1), True) == Decimal("85.00")
    assert aud._maturity("LIVE_CAPABLE_DISARMED", Decimal(1), None, Decimal(1), True) == Decimal("85.00")
    assert aud._maturity("BUILT_BUT_UNDER_EXPLOITED", Decimal("0.5"), Decimal("0.5"), Decimal("0.5"), False) == Decimal("27.00")
    assert aud._maturity("PARTIAL_OFFLINE_ONLY", Decimal(0), Decimal(0), Decimal(0), False) == Decimal("0.00")


def test_resolve_status_downgrade_rules() -> None:
    r = aud._resolve_status
    D = Decimal
    assert r("LIVE_CAPABLE_DISARMED", D("1"), 5, True, True, True, True) == ("LIVE_CAPABLE_DISARMED", None)
    assert r("LIVE_CAPABLE_DISARMED", D("0.60"), 5, True, True, True, True)[0] == "LIVE_CAPABLE_DISARMED"
    assert r("LIVE_CAPABLE_DISARMED", D("0.59"), 5, True, True, True, True)[0] == "BUILT_BUT_UNDER_EXPLOITED"
    assert r("LIVE_CAPABLE_DISARMED", D("1"), 5, False, True, True, True)[0] == "BUILT_BUT_UNDER_EXPLOITED"   # no live path
    assert r("LIVE_CAPABLE_DISARMED", D("0.49"), 5, True, True, True, True)[0] == "PARTIAL_OFFLINE_ONLY"
    assert r("COVERED_REAL_DATA_VERIFIED", D("1"), 5, False, True, True, True) == ("COVERED_REAL_DATA_VERIFIED", None)
    no_data = r("COVERED_REAL_DATA_VERIFIED", D("1"), 5, False, False, True, True)
    assert no_data[0] == "PARTIAL_OFFLINE_ONLY" and "dataset" in no_data[1]
    no_ev = r("COVERED_REAL_DATA_VERIFIED", D("1"), 5, False, True, False, True)
    assert no_ev[0] == "PARTIAL_OFFLINE_ONLY" and "state evidence" in no_ev[1]
    no_state = r("COVERED_REAL_DATA_VERIFIED", D("1"), 5, False, True, False, False)
    assert "no state directory supplied" in no_state[1]
    assert r("COVERED_REAL_DATA_VERIFIED", D("0.59"), 5, False, True, True, True)[0] == "PARTIAL_OFFLINE_ONLY"
    assert r("BUILT_BUT_UNDER_EXPLOITED", D("0.50"), 5, False, False, False, False)[0] == "BUILT_BUT_UNDER_EXPLOITED"
    assert r("BUILT_BUT_UNDER_EXPLOITED", D("0.49"), 5, False, True, True, True)[0] == "PARTIAL_OFFLINE_ONLY"
    assert r("PARTIAL_OFFLINE_ONLY", D("0.2"), 1, False, False, False, False) == ("PARTIAL_OFFLINE_ONLY", None)
    assert r("COVERED_REAL_DATA_VERIFIED", D("0"), 0, False, True, True, True)[0] == "MISSED_UNBUILT_OPPORTUNITY"


def test_empty_repo_marks_every_pillar_missed_not_covered(tmp_path: Path, full_env: Dict[str, Path]) -> None:
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    pillars = aud.audit_pillars(full_env["data"], full_env["state"], repo_root=empty_repo)
    assert len(pillars) == 16
    for p in pillars:
        assert p["coverage_status"] == "MISSED_UNBUILT_OPPORTUNITY" and p["engines_built_count"] == 0
        assert p["maturity_score_0_100"] <= Decimal("10") and p["live_money_capable"] is False
        assert p["engine_modules_missing"] and "Engine modules not found" in p["what_is_missed_or_blocking"]


def test_missing_required_data_downgrades_covered_pillars(tmp_path: Path) -> None:
    p6 = next(p for p in aud._PILLARS if p["pillar_id"] == "P06")
    skip = tuple(k[len("data/"):] for k in p6["datasets"])
    data = build_data_dir(tmp_path / "data", skip=skip)
    state = build_state_dir(tmp_path / "state")
    got = _by_id(aud.audit_pillars(data, state), "pillar_id")
    assert got["P06"]["coverage_status"] == "PARTIAL_OFFLINE_ONLY" and "no required dataset" in got["P06"]["status_downgrade_reason"]
    assert got["P03"]["coverage_status"] == "COVERED_REAL_DATA_VERIFIED"      # its own datasets are present


def test_missing_state_evidence_downgrades_covered_pillars(tmp_path: Path) -> None:
    data = build_data_dir(tmp_path / "data")
    state = build_state_dir(tmp_path / "state", evidence=False, artifacts=False)
    got = _by_id(aud.audit_pillars(data, state), "pillar_id")
    for pid in ("P03", "P06"):
        assert got[pid]["coverage_status"] == "PARTIAL_OFFLINE_ONLY"
        assert "no state evidence found" in got[pid]["status_downgrade_reason"]
        assert "State evidence not found" in got[pid]["what_is_missed_or_blocking"]


def test_datasets_used_requires_an_engine_reference(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "apex").mkdir(parents=True)
    (repo / "apex" / "scalp1m.py").write_text('DATA = "data/m1"\n', encoding="utf-8")        # a real P02 engine path
    (repo / "apex" / "deep1m.py").write_text('SRC = "live_hl"\n', encoding="utf-8")
    (repo / "apex" / "vwap_ema.py").write_text("x = 1\n", encoding="utf-8")                  # a P02 engine that reads nothing
    data = build_data_dir(tmp_path / "data")
    state = build_state_dir(tmp_path / "state")
    got = _by_id(aud.audit_pillars(data, state, repo_root=repo), "pillar_id")
    p2 = got["P02"]
    assert p2["engines_built_count"] == 3 and p2["datasets_available"] == p2["datasets_expected"]
    assert sorted(p2["datasets_used"]) == ["data/live_hl", "data/m1"]       # only datasets an engine really references
    assert p2["coverage_status"] == "PARTIAL_OFFLINE_ONLY"                   # 3 of 13 engines verified -> downgraded
    assert got["P08"]["datasets_expected"] == []


# ---------------------------------------------------------------------------
# State-driven honesty (real facts read from artifacts, penalties are exact)
# ---------------------------------------------------------------------------
def test_state_penalties_are_exact_and_only_when_proven(tmp_path: Path) -> None:
    data = build_data_dir(tmp_path / "data")
    unwired = build_state_dir(tmp_path / "s1", hot_path_wired=False, ab_fail=True, weather="offline_sample")
    wired = build_state_dir(tmp_path / "s2", hot_path_wired=True, ab_fail=False, weather="live_public")
    a = _by_id(aud.audit_pillars(data, unwired), "pillar_id")
    b = _by_id(aud.audit_pillars(data, wired), "pillar_id")
    for pid in ("P08", "P09", "P16"):
        assert a[pid]["maturity_score_0_100"] == b[pid]["maturity_score_0_100"] - Decimal("10.00")
        assert [x["points"] for x in a[pid]["maturity_adjustments"]] == [Decimal("10.00")] and b[pid]["maturity_adjustments"] == []
        assert "Rust hot path is not wired" in a[pid]["what_is_missed_or_blocking"]
    assert a["P01"]["maturity_score_0_100"] == b["P01"]["maturity_score_0_100"] - Decimal("7.50")   # 2 FAIL studies + meta 7/10
    assert "study 1 FAIL (4/6 bars)" in a["P01"]["what_is_missed_or_blocking"]
    assert a["P11"]["maturity_score_0_100"] == b["P11"]["maturity_score_0_100"] - Decimal("5.00")
    assert "offline_sample" in a["P11"]["what_is_missed_or_blocking"]
    assert "offline_sample" not in b["P11"]["what_is_missed_or_blocking"]


def test_live_measurements_flow_into_pillar_and_frontier_text(full_snap: Dict[str, Any]) -> None:
    p15 = _by_id(full_snap["pillars"], "pillar_id")["P15"]
    assert "177.05 bp" in p15["what_is_covered"] and "-9.50 bp" in p15["what_is_covered"]
    f3 = _by_id(full_snap["missed_frontiers"], "frontier_id")["F03"]
    assert "177.05 bp" in f3["current_status_in_apex"] and "gross spread" in f3["current_status_in_apex"]
    assert f3["live_measurement"]["upbit_kimchi_premium_bp"] == Decimal("177.05")
    p1 = _by_id(full_snap["pillars"], "pillar_id")["P01"]
    assert "0 of 21 order-management switches are ON" in p1["what_is_covered"]
    assert full_snap["summary"]["live_paths_all_disarmed"] is True


def test_disarmed_follows_the_fleets_disarm_check_not_the_oms_switch_posture(tmp_path: Path) -> None:
    """Since the owner's launch posture of 2026-12-01 ships 19 of 21 OMS switches ON, "every switch OFF" is no disarm signal: a switch
    arms nothing. live_paths_all_disarmed follows the fleet's own all_disarmed_ready, whatever the switch count."""
    data = build_data_dir(tmp_path / "data")
    fname = dict(aud._STATE_ARTIFACTS)["fleet_live_audit"]
    for ready, want in ((True, True), (False, False)):
        state = build_state_dir(tmp_path / f"state_{ready}")
        body = _artifact_bodies()["fleet_live_audit"]
        body["operating_stance_summary"].update(oms_switches_enabled=19, oms_all_ship_off=False)   # the signed launch posture
        body["standalone_fleet"]["all_disarmed_ready"] = ready
        _write_json(state / fname, body)
        snap = aud.build_estate_verticals_gap_audit_snapshot(data, state, NOW_MS)
        assert snap["summary"]["live_paths_all_disarmed"] is want, ready
        p1 = _by_id(snap["pillars"], "pillar_id")["P01"]
        assert "19 of 21 order-management switches are ON" in p1["what_is_covered"]


def test_ci_frontier_text_says_premium_not_measurable(ci_snap: Dict[str, Any]) -> None:
    f3 = _by_id(ci_snap["missed_frontiers"], "frontier_id")["F03"]
    assert "not measurable" in f3["current_status_in_apex"]
    assert f3["live_measurement"]["upbit_kimchi_premium_bp"] is None
    assert ci_snap["summary"]["live_paths_all_disarmed"] is None


# ---------------------------------------------------------------------------
# 5. Frontiers and summary
# ---------------------------------------------------------------------------
def test_missed_frontiers_register(full_snap: Dict[str, Any]) -> None:
    fr = full_snap["missed_frontiers"]
    assert [f["frontier_id"] for f in fr] == FRONTIER_IDS
    assert [f["priority_rank"] for f in fr] == list(range(1, 9))
    joined = " | ".join(f["title"] for f in fr)
    for fragment in ("Pendle PT/YT", "CME-to-Crypto", "Deribit & IBIT", "Launchpool", "Portfolio-Margin", "KRW/USD", "Intent-Solver", "Microstructure"):
        assert fragment in joined, fragment
    for f in fr:
        assert REQUIRED_FRONTIER_KEYS <= set(f)
        assert f["legal_hard_line_1_5_clean"] is True and f["coverage_status"] == "MISSED_UNBUILT_OPPORTUNITY"
        assert len(f["missing_pieces"]) >= 2 and len(f["actionable_build_plan"]) >= 3
        assert f["legal_compliance_check"].startswith(("CLEAN", "CONDITIONAL"))
        assert Decimal("0") <= f["build_progress_pct"] <= aud._FRONTIER_PROGRESS_BAND   # never claims to be built
        assert f["building_blocks_pct"] >= f["build_progress_pct"]
        assert any(x.startswith(("DATA", "EXECUTION RAIL", "VENUE ACCOUNT", "QUANT ENGINE")) for x in f["missing_pieces"])
    f3 = _by_id(fr, "frontier_id")["F03"]
    assert f3["legal_compliance_check"].startswith("CONDITIONAL")      # kimchi needs owner + counsel sign-off


def test_frontier_progress_counts_external_prerequisites_as_absent(tmp_path: Path) -> None:
    data = build_data_dir(tmp_path / "data")
    before = _by_id(aud.audit_missed_frontiers(data), "frontier_id")["F07"]
    assert any(x.startswith("external: ") for x in before["building_blocks_absent"])
    _touch(data / "options_chains" / "chain.parquet")          # the needed (uncatalogued) dataset appears
    assert "data/options_chains" in before["building_blocks_absent"]
    after = _by_id(aud.audit_missed_frontiers(data), "frontier_id")["F07"]
    assert "data/options_chains" not in after["building_blocks_absent"]
    assert after["building_blocks_pct"] > before["building_blocks_pct"]
    assert any(x.startswith("external: ") for x in after["building_blocks_absent"])      # external never becomes present


def test_summary_math_and_gap_ranking(full_snap: Dict[str, Any]) -> None:
    s = full_snap["summary"]
    pillars, frontiers = full_snap["pillars"], full_snap["missed_frontiers"]
    assert sum(s["status_counts"].values()) == s["pillar_count"] == 16 and s["missed_frontier_count"] == 8
    avg = (sum(p["maturity_score_0_100"] for p in pillars) / Decimal(16)).quantize(Q2, rounding="ROUND_HALF_UP")
    assert s["pillar_average_maturity_pct"] == avg
    overall = ((sum(p["maturity_score_0_100"] for p in pillars) + sum(f["build_progress_pct"] for f in frontiers)) / Decimal(24)).quantize(Q2, rounding="ROUND_HALF_UP")
    assert s["overall_estate_coverage_pct"] == overall and s["overall_estate_coverage_pct"] < s["pillar_average_maturity_pct"]
    assert s["total_engines_verified"] == len({m for p in pillars for m in p["engine_modules"]})
    top = s["top_5_biggest_gaps"]
    assert [g["rank"] for g in top] == [1, 2, 3, 4, 5]
    assert [g["gap_score"] for g in top] == sorted((g["gap_score"] for g in top), reverse=True)
    everything = sorted([(p["gap_score"], p["pillar_id"]) for p in pillars] + [(f["gap_score"], f["frontier_id"]) for f in frontiers],
                        key=lambda t: (-t[0], t[1]))
    assert [g["id"] for g in top] == [i for _, i in everything[:5]]
    for g in top:
        assert g["kind"] in ("pillar", "missed_frontier") and g["next_step"] and g["title"]
    pg = s["top_5_pillar_gaps"]
    assert len(pg) == 5 and all(g["kind"] == "pillar" for g in pg)
    assert [g["gap_score"] for g in pg] == sorted((g["gap_score"] for g in pg), reverse=True)
    for p in pillars:
        assert p["gap_score"] == ((Decimal(100) - p["maturity_score_0_100"]) * p["edge_weight"]).quantize(Q2, rounding="ROUND_HALF_UP")
    uc = full_snap["data_lake"]["utilization_counts"]
    verdict = s["plain_english_executive_verdict"]
    assert f"{s['status_counts']['LIVE_CAPABLE_DISARMED']} have a live path that ships disarmed" in verdict
    assert f"Of 20 data domains, 20 are on disk: {uc['ACTIVELY_EXPLOITED']} actively exploited" in verdict
    assert "No profit is claimed" in verdict
    assert s["strategy_performance_ledger_status"] == "ABSENT" and s["state_artifacts_readable"] == 8


def test_strategy_performance_ledger_pointer_reflects_state(tmp_path: Path) -> None:
    data = build_data_dir(tmp_path / "data")
    state = build_state_dir(tmp_path / "state")
    _write_json(state / "strategy_performance_ledger.json", {"schema": "apex.strategy_performance_ledger.v1", "data_origin": "local_verified"})
    snap = aud.build_estate_verticals_gap_audit_snapshot(data, state, NOW_MS)
    assert snap["summary"]["strategy_performance_ledger_status"] == "PRESENT" and snap["summary"]["state_artifacts_readable"] == 9
    (state / "strategy_performance_ledger.json").write_text("{not json", encoding="utf-8")
    assert aud.build_estate_verticals_gap_audit_snapshot(data, state, NOW_MS)["summary"]["strategy_performance_ledger_status"] == "CORRUPT"


def test_public_helpers_match_snapshot_sections(full_env: Dict[str, Path], full_snap: Dict[str, Any]) -> None:
    d, s = full_env["data"], full_env["state"]
    assert aud.audit_data_lake_utilization(d, s) == full_snap["data_lake"]
    assert aud.audit_pillars(d, s) == full_snap["pillars"]
    assert aud.audit_missed_frontiers(d, s) == full_snap["missed_frontiers"]


# ---------------------------------------------------------------------------
# Honesty guards on the prose (no hype, brutally honest caveats)
# ---------------------------------------------------------------------------
HYPE = ("guaranteed", "risk-free", "risk free", "cannot lose", "can't lose", "free money", "to the moon", "10x", "100x", "sure thing")


def _all_prose(snap: Dict[str, Any]) -> str:
    parts: List[str] = []
    for p in snap["pillars"]:
        parts += [p["name"], p["what_is_covered"], p["what_is_missed_or_blocking"], p["highest_impact_next_upgrade"]]
    for f in snap["missed_frontiers"]:
        parts += [f["title"], f["why_profitable"], f["current_status_in_apex"], f["estimated_capital_efficiency"], f["realistic_edge_profile"],
                  f["legal_compliance_check"], *f["missing_pieces"], *f["actionable_build_plan"]]
    parts += [d["plain_english_edge_note"] + " " + d["status_reason"] for d in snap["data_lake"]["domains"]]
    parts.append(snap["summary"]["plain_english_executive_verdict"])
    return "\n".join(parts).lower()


def test_prose_has_no_hype_and_every_frontier_states_caveats(full_snap: Dict[str, Any]) -> None:
    prose = _all_prose(full_snap)
    for word in HYPE:
        assert word not in prose, word
    caveat = re.compile(r"\b(small|thin|modest|crowded|caps?|unmeasured|erase|below|competitive|fraction|weak|tail|loses|lump|not a net|upper bound|decay)\b")
    for f in full_snap["missed_frontiers"]:
        assert caveat.search(f["realistic_edge_profile"].lower()), f["frontier_id"]


def test_known_honesty_facts_are_stated() -> None:
    notes = {d["key"]: d["note"] for d in aud._DATASETS}
    assert "NOT tick-level L2" in notes["data/depth"]                       # depth files are sampled summaries
    assert "taker fees" in notes["data/m1"]
    assert "missed the top deflated-Sharpe gate" in notes["data/unlocks"]
    by_id = _by_id([{"pillar_id": p["pillar_id"], **p} for p in aud._PILLARS], "pillar_id")
    assert "ships disarmed" in by_id["P01"]["missed"] or "disarmed" in by_id["P01"]["missed"]
    assert "not wired" in by_id["P08"]["missed"] and "No realised on-chain profit" in by_id["P09"]["missed"]
    assert "kimchi premium needs a compliant onshore" in by_id["P15"]["missed"]


# ---------------------------------------------------------------------------
# 6. Strict read-only behaviour and forbidden zones
# ---------------------------------------------------------------------------
def _fingerprint(root: Path) -> Dict[str, Tuple[int, str]]:
    out: Dict[str, Tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        out[rel] = (0, "DIR") if p.is_dir() else (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
    return out


def test_strictly_read_only_and_never_opens_forbidden_or_data_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = build_data_dir(tmp_path / "data")
    _touch(data / "live_hl" / ".env")
    _touch(data / "live_hl" / "key.pem")
    state = build_state_dir(tmp_path / "state")
    before = (_fingerprint(data), _fingerprint(state))
    opened: List[str] = []
    real_open = builtins.open

    def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file))
        mode = args[0] if args else kwargs.get("mode", "r")
        assert set(str(mode)) <= {"r", "b", "t"}, f"write-capable open: {file!r} {mode!r}"
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    snap = aud.build_estate_verticals_gap_audit_snapshot(data, state, NOW_MS)
    monkeypatch.setattr(builtins, "open", real_open)
    assert snap["data_lake"]["data_lake_verified"] is True
    norm = [o.replace("\\", "/") for o in opened]
    data_prefix, state_prefix = str(data).replace("\\", "/"), str(state).replace("\\", "/")
    assert not [o for o in norm if o.startswith(data_prefix)], "a data-lake file was opened"
    state_opened = sorted({o[len(state_prefix) + 1:] for o in norm if o.startswith(state_prefix)})
    # Wave 41-F: the 13 sealed Wave 40-41 snapshots are a second, explicit whitelist (read only to verify their seals); Wave 42-F adds
    # the 4 sealed Wave 42-B public recorder snapshots as a third (their data/recorders tapes are never opened, only stat'ed); Wave 46-C
    # adds the 8 sealed Wave 43-46 snapshots as a fourth; Wave 51 Capstone adds the 9 Wave 50 sealed pillar-book evidence files + 3 Wave 50-51 suites.
    whitelist = ([f for _k, f in aud._STATE_ARTIFACTS] + [f for _k, f, *_rest in aud._FRONTIER_ENGINE_SNAPSHOTS]
                 + [f for _k, f, *_rest in aud._FRONTIER_RECORDER_SNAPSHOTS] + [f for _k, f, *_rest in aud._WAVE43_46_SNAPSHOTS]
                 + sorted(aud._WAVE50_PILLAR_BOOK_SCHEMAS.keys()) + [f for _k, f, *_rest in aud._WAVE50_51_SUITES])
    whitelisted_present = sorted(f for f in whitelist if (state / f).is_file())
    # The synthetic state has no performance ledger and no Wave 40-B frontier snapshot (that one is frontier, not pillar,
    # evidence), so neither may be "opened"; it carries the 4 Wave 42-B recorder evidence names (P04/P10/P11/P15), the 8 Wave
    # 43-46 evidence names (P02/P05/P08/P09/P12/P13/P14/P16), and the 7 Wave 50 dataset pillar-book evidence files.
    assert len(whitelisted_present) == 8 + 12 + 4 + 8 + 7
    assert state_opened == whitelisted_present, state_opened     # nothing but the whitelisted artifacts that exist
    repo_opened = [o for o in norm if not o.startswith((data_prefix, state_prefix))]
    assert repo_opened and all(o.endswith((".py", ".rs", ".mjs")) for o in repo_opened), "only source files may be read from the repo"
    assert (_fingerprint(data), _fingerprint(state)) == before                  # nothing created, edited or deleted


@pytest.mark.parametrize("zone", ["mainnet", "testnet"])
def test_mainnet_and_testnet_directories_are_refused(tmp_path: Path, zone: str) -> None:
    state = build_state_dir(tmp_path / "state")
    for sub in (zone,):
        _write_json(state / sub / "fleet_live_audit.json", _artifact_bodies()["fleet_live_audit"])
    snap = aud.build_estate_verticals_gap_audit_snapshot(tmp_path / "state" / zone, tmp_path / "state" / zone, NOW_MS)
    assert snap["data_lake"]["state_dir_refused"] is True and snap["data_lake"]["data_dir_refused"] is True
    assert snap["summary"]["state_artifacts_readable"] == 0 and snap["data_lake"]["data_lake_verified"] is False
    assert aud._resolve_readonly_dir(tmp_path / "x" / zone / "deeper") == (None, True)
    assert aud._resolve_readonly_dir(tmp_path / ".git") == (None, True)


def test_safe_state_path_rejects_forbidden_names(tmp_path: Path) -> None:
    s = tmp_path
    for bad in ("mainnet/ARMED", "testnet/run.ps1", "../outside.json", "/abs.json", ".env", "x/.env", "key.pem", "run.ps1", "", "a/../b"):
        assert aud._safe_state_path(s, bad) is None, bad
    assert aud._safe_state_path(s, "secrets_frontier_live.json") == s / "secrets_frontier_live.json"
    assert aud._safe_state_path(s, "paper/book.json") == s / "paper" / "book.json"
    assert aud._state_exists(None, "paper") is False


def test_symlinks_are_never_followed(tmp_path: Path) -> None:
    data = build_data_dir(tmp_path / "data", per_domain=1)
    outside = tmp_path / "outside"
    _touch(outside / "secret.parquet")
    try:
        os.symlink(outside, data / "live_hl" / "link", target_is_directory=True)
        os.symlink(tmp_path / "data", tmp_path / "data_link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this host")
    d = _by_id(aud.audit_data_lake_utilization(data)["domains"], "dataset_key")["data/live_hl"]
    assert d["file_count"] == 1
    assert aud._resolve_readonly_dir(tmp_path / "data_link") == (None, False)


# ---------------------------------------------------------------------------
# State artifact strictness
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("content,expected", [
    ("{not json", "corrupt"), ('{"a": NaN}', "corrupt"), ('{"a": Infinity}', "corrupt"), ('{"a": 1, "a": 2}', "corrupt"),
    ("[1, 2, 3]", "corrupt"), ('{"schema": "apex.x.v1"}', "ok"),
])
def test_state_artifact_loader_fails_closed(tmp_path: Path, content: str, expected: str) -> None:
    (tmp_path / "fleet_live_audit.json").write_text(content, encoding="utf-8")
    got = aud.load_state_artifacts(tmp_path)
    assert got["fleet_live_audit"]["status"] == expected
    assert got["master_fund_ab"]["status"] == "absent"
    assert set(got) == {k for k, _ in aud._STATE_ARTIFACTS} and len(got) == 9


def test_oversized_state_artifact_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aud, "MAX_STATE_JSON_BYTES", 64)
    (tmp_path / "fleet_live_audit.json").write_text(json.dumps({"schema": "x", "pad": "y" * 200}), encoding="utf-8")
    assert aud.load_state_artifacts(tmp_path)["fleet_live_audit"]["status"] == "too_large"


def test_non_finite_and_bad_types_never_reach_the_snapshot(tmp_path: Path) -> None:
    body = _artifact_bodies()
    body["venue_measurements"]["upbit_kimchi"]["premium_bp"] = "not-a-number"
    body["fleet_live_audit"]["operating_stance_summary"]["oms_switches_enabled"] = True       # bool is not an int count
    body["fleet_live_audit"]["operating_stance_summary"]["oms_switches_total"] = "21"
    _write_json(tmp_path / "venue_measurements.json", body["venue_measurements"])
    _write_json(tmp_path / "fleet_live_audit.json", body["fleet_live_audit"])
    arts = aud.load_state_artifacts(tmp_path)
    assert "upbit_kimchi_premium_bp" not in arts["venue_measurements"]["summary"]
    assert "oms_switches_enabled" not in arts["fleet_live_audit"]["summary"] and "oms_switches_total" not in arts["fleet_live_audit"]["summary"]
    assert aud._dec("NaN") is None and aud._dec("Infinity") is None and aud._dec(True) is None and aud._dec("1.50") == Decimal("1.50")


# ---------------------------------------------------------------------------
# 7. Viewer safety and sealing
# ---------------------------------------------------------------------------
LEAK_PATTERNS = [
    re.compile(r"://"), re.compile(r"[A-Za-z]:[\\/]"), re.compile(r"\\\\"), re.compile(r"/(?:Users|home|root|var|tmp|etc|opt|mnt)/"),
    re.compile(r"0x[0-9a-fA-F]{40}"), re.compile(r"-----BEGIN"), re.compile(r"\bsk-[A-Za-z0-9]{16,}"),
]


def _assert_clean(snap: Dict[str, Any], *private_values: Any) -> None:
    raw = aud.canonical_json(snap)
    for pat in LEAK_PATTERNS:
        assert not pat.search(raw), pat.pattern
    for value in private_values:
        for form in {str(value), str(value).replace("\\", "/"), Path(str(value)).name}:
            if len(form) > 6:
                assert form not in raw, form


def test_snapshots_are_viewer_safe(ci_snap: Dict[str, Any], full_snap: Dict[str, Any], full_env: Dict[str, Path]) -> None:
    _assert_clean(ci_snap)
    _assert_clean(full_snap, full_env["data"], full_env["state"], REPO_ROOT)
    for d in full_snap["data_lake"]["domains"]:
        assert d["dataset_key"].startswith("data/") and "\\" not in d["dataset_key"]
    for a in full_snap["state_artifacts"]:
        assert a["artifact"].startswith("state/")


def test_hostile_state_values_are_dropped_not_copied(tmp_path: Path) -> None:
    body = _artifact_bodies()
    evil_addr = "0x" + "ab" * 20
    body["fleet_live_audit"]["data_origin"] = "http://evil.example/steal?k=1"
    body["fleet_live_audit"]["schema"] = r"C:\Users\victim\secret\keys"
    body["composable_pod_stack"]["preset"] = evil_addr
    body["venue_measurements"]["recorders_provenance"]["g2_ground_truth"] = "https://evil.example/x"
    body["venue_measurements"]["recorders_provenance"]["i2_weather_markets"] = "/home/victim/.ssh/id_rsa"
    fnames = dict(aud._STATE_ARTIFACTS)
    for key, content in body.items():
        _write_json(tmp_path / "state" / fnames[key], content)
    data = build_data_dir(tmp_path / "data")
    snap = aud.build_estate_verticals_gap_audit_snapshot(data, tmp_path / "state", NOW_MS)
    raw = aud.canonical_json(snap)
    for needle in ("evil.example", "victim", evil_addr, "id_rsa"):
        assert needle not in raw, needle
    _assert_clean(snap)
    fleet = _by_id(snap["state_artifacts"], "key")["fleet_live_audit"]
    assert "data_origin" not in fleet["summary"] and "schema" not in fleet["summary"]


def test_redaction_and_final_safety_gate() -> None:
    assert "[REDACTED_URL]" in aud.redact_viewer_text("see https://example.com/a?b=1 now")
    assert "<redacted-path>" in aud.redact_viewer_text(r"at C:\Users\me\x.txt")
    assert "<redacted-path>" in aud.redact_viewer_text("at /home/me/x.txt")
    masked = aud.redact_viewer_text("addr 0x" + "1f" * 20)
    assert "..." in masked and ("1f" * 20) not in masked
    assert aud.redact_viewer_text("") == ""
    assert aud._safe_token("local_verified") == "local_verified" and aud._safe_token("http://x") is None
    assert aud._safe_token(5) is None and aud._safe_token("x" * 80) is None
    for bad in ({"a": "https://evil.example"}, {"a": r"C:\Users\x\y"}, {"a": "0x" + "ab" * 20}, {"a": "0x" + "ab" * 32},
                {"a": "-----BEGIN PRIVATE KEY-----"}, {"a": "Bearer abcdefghijklmnop"}, {"a": "/home/x/y"}):
        with pytest.raises(ValueError):
            aud._assert_viewer_safe(bad)
    aud._assert_viewer_safe({"ok": "state/fleet_live_audit.json uses data/live_hl and apex.strategies.funding_mechanics"})


def test_snapshot_is_deterministic_sealed_and_tamper_evident(full_env: Dict[str, Path], full_snap: Dict[str, Any]) -> None:
    again = aud.build_estate_verticals_gap_audit_snapshot(full_env["data"], full_env["state"], NOW_MS)
    assert again == full_snap and again["snapshot_sha256"] == full_snap["snapshot_sha256"]
    assert re.fullmatch(r"[0-9a-f]{64}", full_snap["snapshot_sha256"])
    assert aud.compute_snapshot_sha256(full_snap) == hashlib.sha256(
        aud.canonical_json({k: v for k, v in full_snap.items() if k != "snapshot_sha256"}).encode("utf-8")).hexdigest()
    assert aud.verify_snapshot_integrity(full_snap) is True
    other_clock = aud.build_estate_verticals_gap_audit_snapshot(full_env["data"], full_env["state"], NOW_MS + 1)
    assert other_clock["snapshot_sha256"] != full_snap["snapshot_sha256"]
    assert full_snap["now_ms"] == NOW_MS and full_snap["generated_at_utc"] == "2026-11-30T01:53:18Z"
    # JSON round trip keeps the seal valid
    assert aud.canonical_json(json.loads(aud.canonical_json(full_snap))) == aud.canonical_json(full_snap)

    forged = json.loads(aud.canonical_json(full_snap))
    forged["pillars"][0]["coverage_status"] = "COVERED_REAL_DATA_VERIFIED"
    assert aud.verify_snapshot_integrity(forged) is False
    forged2 = json.loads(aud.canonical_json(full_snap))
    forged2["summary"]["overall_estate_coverage_pct"] = "99.99"
    assert aud.verify_snapshot_integrity(forged2) is False
    wrong_schema = dict(full_snap, schema="apex.other.v1")
    assert aud.verify_snapshot_integrity(wrong_schema) is False
    assert aud.verify_snapshot_integrity({**full_snap, "snapshot_sha256": "0" * 64}) is False
    assert aud.verify_snapshot_integrity({**full_snap, "snapshot_sha256": "short"}) is False
    assert aud.verify_snapshot_integrity("not a mapping") is False         # type: ignore[arg-type]


def test_data_changes_change_the_seal(tmp_path: Path) -> None:
    data = build_data_dir(tmp_path / "data")
    state = build_state_dir(tmp_path / "state")
    one = aud.build_estate_verticals_gap_audit_snapshot(data, state, NOW_MS)
    _touch(data / "live_hl" / "extra.parquet")
    two = aud.build_estate_verticals_gap_audit_snapshot(data, state, NOW_MS)
    assert one["snapshot_sha256"] != two["snapshot_sha256"]
    assert _by_id(two["data_lake"]["domains"], "dataset_key")["data/live_hl"]["file_count"] == 4


def test_canonical_json_rejects_floats_and_non_finite() -> None:
    with pytest.raises(TypeError):
        aud.canonical_json({"x": 1.5})
    with pytest.raises(ValueError):
        aud.canonical_json({"x": Decimal("NaN")})
    assert aud.canonical_json({"b": Decimal("1.20"), "a": [Decimal("-0.00")]}) == '{"a":["0.00"],"b":"1.20"}'


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def test_cli_text_and_json(capsys: pytest.CaptureFixture[str], full_env: Dict[str, Path]) -> None:
    assert aud.main(["--now-ms", str(NOW_MS)]) == 0
    out = capsys.readouterr().out
    assert aud.SCHEMA in out and "gap #1:" in out and "snapshot_sha256=" in out
    assert aud.main(["--json", "--now-ms", str(NOW_MS), "--data-dir", str(full_env["data"]), "--state-dir", str(full_env["state"])]) == 0
    snap = json.loads(capsys.readouterr().out)
    assert snap["schema"] == aud.SCHEMA and snap["target_control_center_version"] == "26.10.0"
    assert aud.verify_snapshot_integrity(snap) is True
    assert snap["data_lake"]["domains_present_count"] == 20


# ---------------------------------------------------------------------------
# Optional smoke against the owner's real lake (never required, never in CI)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not (os.environ.get("APEX_W35A_REAL_DATA_DIR") and os.environ.get("APEX_W35A_REAL_STATE_DIR")),
                    reason="set APEX_W35A_REAL_DATA_DIR and APEX_W35A_REAL_STATE_DIR to smoke-test real local data")
def test_real_local_estate_smoke() -> None:
    snap = aud.build_estate_verticals_gap_audit_snapshot(os.environ["APEX_W35A_REAL_DATA_DIR"], os.environ["APEX_W35A_REAL_STATE_DIR"], NOW_MS)
    assert aud.verify_snapshot_integrity(snap)
    assert len(snap["pillars"]) == 16 and len(snap["data_lake"]["domains"]) == 20
    _assert_clean(snap, os.environ["APEX_W35A_REAL_DATA_DIR"], os.environ["APEX_W35A_REAL_STATE_DIR"])
