"""Wave 27 PR 9 tests: Control Center v21.10.0 Solana speed-stack / LaserStream relay telemetry (SOLMEV).

Covers the `solana_speed_stack` intel feed (ingest, fail-closed rejection, secret/URL refusal, DEFCON escalation on
the two zero-invariants), `scripts/refresh_all_intel.py`, the viewer-safe `apex/app/data.py` sanitizer, the v21.10.0 UI
card, and the read-only `getGenesisHash` entry in `sol_jito_bot/sol_rpc_safety.mjs`.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path

import pytest

from apex import security_audit as SA
from apex.app import data as D
from apex.app import version as V
from apex.intel_aggregator import (
    _FEEDS,
    _MASTER_STRATEGY_FEEDS,
    _SOLANA_SPEED_FEEDS,
    _ZERO_CAP_FEEDS,
    SOLANA_RSS_GUARD_MB,
    aggregate_institutional_intel,
    verify_intel_summary,
)
from scripts import refresh_all_intel as refresh
from tests.test_intel_aggregator import calm, sample  # noqa: F401  (pytest fixtures)

NOW = 1_800_000_000_000
FEED = "solana_speed_stack"
ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"
SOL_BOT = ROOT / "sol_jito_bot"

ENGINES = ("meme_shield", "jito_ev", "hl_alo", "solana_amm")
MAINNET_GENESIS = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"


def _resign(doc: dict) -> dict:
    doc.pop("content_sha256", None)
    body = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    doc["content_sha256"] = sha256(body.encode("utf-8")).hexdigest()
    return doc


def _feed(**overrides) -> dict:
    """A freshly stamped healthy feed with dotted-path overrides, e.g. relay.p99_ms."""
    doc = refresh._sample_solana_speed_stack(NOW)
    doc.pop("content_sha256")
    for path, value in overrides.items():
        node = doc
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return _resign(doc)


def _run(calm_docs: dict, doc: dict | None, *, now_ms: int = NOW) -> dict:
    docs = copy.deepcopy(calm_docs)
    if doc is None:
        docs.pop(FEED, None)
    else:
        docs[FEED] = doc
    result = aggregate_institutional_intel(docs, now_ms=now_ms)
    assert verify_intel_summary(result)
    return result


class _StrictHtmlAudit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag.lower())
        for key, value in attrs:
            self.attrs.append((tag.lower(), key.lower(), value))


# ------------------------------------------------------------------ 1. Registration, sample generator, snapshot files
def test_feed_registration_snapshot_file_and_deterministic_sample():
    assert len(_FEEDS) == 38
    assert _SOLANA_SPEED_FEEDS == (FEED,)
    assert FEED not in _ZERO_CAP_FEEDS and FEED not in _MASTER_STRATEGY_FEEDS
    feed = _FEEDS[FEED]
    assert feed.schema == "apex.solana_speed_stack.v1"
    assert feed.optional is True and feed.critical is False
    assert feed.hash_field == "content_sha256" and feed.clock == "now_ms"
    assert refresh.SNAPSHOT_FILES[FEED] == "solana_speed_stack.json"
    assert len(refresh.SNAPSHOT_FILES) == len(_FEEDS) == 38

    one, two = refresh._sample_solana_speed_stack(NOW), refresh._sample_solana_speed_stack(NOW)
    assert one == two
    assert refresh._sample_solana_speed_stack(NOW + 1)["content_sha256"] != one["content_sha256"]
    assert one["paper_shadow_only"] is True and one["live_order_capable"] is False
    assert one["now_ms"] == NOW
    assert one["golden_replay_mismatches"] == 0 and one["drift_executed_count"] == 0
    assert set(one["rust_hot_path_status"]) == set(ENGINES)
    # Integers and decimal strings only: the loader refuses JSON floats.
    assert json.loads(json.dumps(one), parse_float=lambda _v: pytest.fail("float in sample")) == one
    wire = json.dumps(one)
    assert not re.search(r"https?:|wss?:|://|api[-_]?key|0x[0-9a-f]{40}", wire, re.IGNORECASE)

    offline = refresh.offline_snapshots(NOW)
    assert offline[FEED] == one
    assert set(offline) == set(refresh.SNAPSHOT_FILES)


# ------------------------------------------------------------------ 2. Ingest, board and clean degradation
def test_healthy_feed_ingests_into_the_board_without_moving_defcon(calm):
    result = _run(calm, calm[FEED])
    assert len(result["upstreams"]) == 38
    row = result["upstreams"][FEED]
    assert row["status"] == "OK" and row["integrity"] == "VERIFIED" and row["age_ms"] == 0
    assert len(row["sha12"]) == 12
    assert result["defcon"] == "DEFCON_5_CALM" and result["risk_score"] == "0"
    assert "SOLANA_SPEED_STACK_INVARIANT_BREACH" not in result["compound_alerts"]
    assert result["metrics"]["new_risk_entries_blocked"] is False

    board = result["solana_speed_stack"]
    assert board["schema"] == "apex.solana_speed_stack_board.v1"
    assert board["paper_shadow_only"] is True and board["live_order_capable"] is False
    assert board["status"] == "OK" and board["feed_backed"] is True
    assert (board["relay_p50_ms"], board["relay_p95_ms"], board["relay_p99_ms"]) == ("11.4", "23.9", "38.2")
    assert board["peak_rss_mb"] == "312.5" and board["rss_guard_mb"] == "500" and board["rss_guard_breached"] is False
    assert board["queue_depth_slope"] == "-0.02" and board["exact_quote_cache_hit_rate_pct"] == "91.7"
    assert board["thirty_min_benchmark_gate"] == "GO" and board["benchmark_blockers"] == []
    assert board["golden_replay_mismatches"] == 0
    assert board["kamino_real_flash_fee_bps"] == "0.1" and board["marginfi_v2_flash_fee_bps"] == "0"
    assert board["kamino_fee_premium_bps"] == "0.1"
    assert board["unsigned_sim_pass_rate_pct"] == "97.5"
    assert (board["drift_blocked_count"], board["drift_executed_count"]) == (4, 0)
    assert board["invariants_breached"] is False and board["invariant_flags"] == []
    assert board["rust_hot_path_status"] == {
        "meme_shield": "RUST_ACTIVE", "jito_ev": "RUST_ACTIVE", "hl_alo": "PYTHON_FALLBACK", "solana_amm": "RUST_ACTIVE",
    }
    assert board["rust_engines_active"] == 3
    metrics = result["metrics"]
    assert metrics["solana_relay_p99_ms"] == "38.2" and metrics["solana_bench_gate"] == "GO"
    assert metrics["solana_golden_replay_mismatches"] == 0 and metrics["solana_drift_executed_count"] == 0
    assert SOLANA_RSS_GUARD_MB == 500


def test_absent_feed_is_optional_and_never_penalised(calm):
    with_feed = _run(calm, calm[FEED])
    without = _run(calm, None)
    row = without["upstreams"][FEED]
    assert row["status"] == "MISSING" and row["reason"] == "absent"
    assert without["defcon"] == with_feed["defcon"] == "DEFCON_5_CALM"
    assert without["risk_score"] == with_feed["risk_score"] == "0"
    board = without["solana_speed_stack"]
    assert board["feed_backed"] is False and board["status"] == "MISSING"
    assert board["relay_p99_ms"] is None and board["golden_replay_mismatches"] is None
    assert board["rust_hot_path_status"] == {} and board["invariants_breached"] is False
    assert board["rss_guard_mb"] == "500" and board["marginfi_v2_flash_fee_bps"] == "0"

    # Legacy callers that know nothing about the feed still reach the same calm verdict.
    legacy = {k: v for k, v in calm.items() if k != FEED}
    res = aggregate_institutional_intel(legacy, now_ms=NOW)
    assert res["defcon"] == "DEFCON_5_CALM" and res["solana_speed_stack"]["feed_backed"] is False
    assert verify_intel_summary(res)


# ------------------------------------------------------------------ 3. DEFCON escalation on the zero-invariants
@pytest.mark.parametrize(
    "overrides, flags",
    [
        ({"drift_executed_count": 1}, {"SOLANA_DRIFT_EXECUTED"}),
        ({"drift_executed_count": 250}, {"SOLANA_DRIFT_EXECUTED"}),
        ({"golden_replay_mismatches": 1}, {"SOLANA_GOLDEN_REPLAY_MISMATCH"}),
        ({"golden_replay_mismatches": 17}, {"SOLANA_GOLDEN_REPLAY_MISMATCH"}),
        (
            {"drift_executed_count": 2, "golden_replay_mismatches": 3},
            {"SOLANA_DRIFT_EXECUTED", "SOLANA_GOLDEN_REPLAY_MISMATCH"},
        ),
    ],
)
def test_invariant_breach_escalates_defcon_and_blocks_new_risk(calm, overrides, flags):
    result = _run(calm, _feed(**overrides))
    assert result["upstreams"][FEED]["status"] == "CRIT"
    assert flags <= set(result["risk_signals"])
    assert "SOLANA_SPEED_STACK_INVARIANT_BREACH" in result["compound_alerts"]
    assert result["defcon"] == "DEFCON_2_SEVERE"
    assert result["recommended_posture"] == "REDUCE_ONLY_NEW_OPENINGS"
    assert Decimal(result["risk_score"]) >= 60
    assert result["metrics"]["new_risk_entries_blocked"] is True
    assert result["metrics"]["risk_reductions_allowed"] is True  # HALT/FLATTEN style reductions are never blocked
    board = result["solana_speed_stack"]
    assert board["status"] == "CRIT" and board["invariants_breached"] is True
    assert set(board["invariant_flags"]) == flags


def test_breach_only_raises_risk_it_never_lowers_an_existing_defcon(calm):
    base = copy.deepcopy(calm)
    base["ops_sentinel"] = None  # blind critical feed: an unrelated escalation already in force
    healthy = aggregate_institutional_intel(base, now_ms=NOW)
    base[FEED] = _feed(drift_executed_count=1)
    breached = aggregate_institutional_intel(base, now_ms=NOW)
    assert Decimal(breached["risk_score"]) >= Decimal(healthy["risk_score"])
    assert breached["defcon"] in {"DEFCON_2_SEVERE", "DEFCON_1_EMERGENCY"}


@pytest.mark.parametrize(
    "overrides, flag",
    [
        ({"thirty_min_benchmark_gate": {"verdict": "NO_GO", "blockers": ["p99_over_budget", "replay_gap"]}}, "SOLANA_BENCH_NO_GO"),
        ({"relay.peak_rss_mb": "500.1"}, "SOLANA_RSS_GUARD_BREACH"),
        ({"rust_hot_path_status.jito_ev": "PARITY_MISMATCH"}, "SOLANA_RUST_PARITY_MISMATCH"),
    ],
)
def test_guard_misses_warn_but_do_not_trip_the_invariant_alert(calm, overrides, flag):
    result = _run(calm, _feed(**overrides))
    assert result["upstreams"][FEED]["status"] == "WARN"
    assert flag in result["risk_signals"]
    assert "SOLANA_SPEED_STACK_INVARIANT_BREACH" not in result["compound_alerts"]
    assert result["defcon"] == "DEFCON_4_GUARDED"
    assert result["metrics"]["new_risk_entries_blocked"] is False
    board = result["solana_speed_stack"]
    assert board["status"] == "WARN" and board["invariants_breached"] is False


def test_rss_guard_boundary_is_strictly_greater_than_500_mb(calm):
    at_guard = _run(calm, _feed(**{"relay.peak_rss_mb": "500"}))
    assert at_guard["upstreams"][FEED]["status"] == "OK"
    assert at_guard["solana_speed_stack"]["rss_guard_breached"] is False
    over = _run(calm, _feed(**{"relay.peak_rss_mb": "500.01"}))
    assert over["solana_speed_stack"]["rss_guard_breached"] is True
    assert over["upstreams"][FEED]["status"] == "WARN"

    no_go = _run(calm, _feed(thirty_min_benchmark_gate={"verdict": "NO_GO", "blockers": ["rss_over_guard"]}))
    assert no_go["solana_speed_stack"]["thirty_min_benchmark_gate"] == "NO_GO"
    assert no_go["solana_speed_stack"]["benchmark_blockers"] == ["rss_over_guard"]


# ------------------------------------------------------------------ 4. Fail-closed rejection
def _stale(doc):
    doc["now_ms"] = NOW - 16 * 60_000
    return _resign(doc)


def _future(doc):
    doc["now_ms"] = NOW + 1
    return _resign(doc)


def _tampered(doc):
    doc["relay"]["p99_ms"] = "39.0"  # body changed after stamping
    return doc


def _live_capable(doc):
    doc["live_order_capable"] = True
    return _resign(doc)


def _not_paper(doc):
    doc["paper_shadow_only"] = False
    return _resign(doc)


def _wrong_schema(doc):
    doc["schema"] = "apex.solana_speed_stack.v2"
    return _resign(doc)


def _unstamped(doc):
    doc.pop("content_sha256")
    return doc


def _set(path, value):
    def apply(doc):
        node = doc
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
        return _resign(doc)

    return apply


def _drop(path):
    def apply(doc):
        node = doc
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[part]
        node.pop(parts[-1])
        return _resign(doc)

    return apply


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (_stale, "stale"),
        (_future, "future"),
        (_tampered, "integrity"),
        (_unstamped, "integrity"),
        (_live_capable, "unsafe_mode"),
        (_not_paper, "unsafe_mode"),
        (_wrong_schema, "schema"),
        (_set("relay.p50_ms", "50"), "payload"),  # p50 > p95
        (_set("relay.p99_ms", "-1"), "payload"),
        (_set("relay.peak_rss_mb", "-0.5"), "payload"),
        (_set("relay.exact_quote_cache_hit_rate_pct", "100.01"), "payload"),
        (_set("relay.exact_quote_cache_hit_rate_pct", "-1"), "payload"),
        (_set("relay.p95_ms", "NaN"), "payload"),
        (_set("relay.p95_ms", "Infinity"), "payload"),
        (_set("relay.p95_ms", 23.9), "payload"),  # JSON floats are never accepted
        (_set("relay.p95_ms", True), "payload"),
        (_set("relay.p95_ms", "twenty"), "payload"),
        (_set("unsigned_sim_pass_rate_pct", "100.5"), "payload"),
        (_set("kamino_real_flash_fee_bps", "-0.1"), "payload"),
        (_set("golden_replay_mismatches", -1), "payload"),
        (_set("golden_replay_mismatches", "0"), "payload"),
        (_set("golden_replay_mismatches", 1.0), "payload"),
        (_set("golden_replay_mismatches", False), "payload"),
        (_set("drift_executed_count", -1), "payload"),
        (_set("drift_blocked_count", None), "payload"),
        (_set("thirty_min_benchmark_gate", {"verdict": "MAYBE", "blockers": []}), "payload"),
        (_set("thirty_min_benchmark_gate", {"verdict": "GO", "blockers": ["unexpected_blocker"]}), "payload"),
        (_set("thirty_min_benchmark_gate", {"verdict": "NO_GO", "blockers": [f"b{i}" for i in range(17)]}), "payload"),
        (_set("thirty_min_benchmark_gate", "GO"), "payload"),
        (_set("rust_hot_path_status.hl_alo", "TURBO"), "payload"),
        (_set("rust_hot_path_status.hl_alo", None), "payload"),
        (_drop("rust_hot_path_status.solana_amm"), "payload"),
        (_set("rust_hot_path_status.extra_engine", "RUST_ACTIVE"), "payload"),
        (_drop("relay"), "payload"),
        (_drop("drift_executed_count"), "payload"),
        (_drop("golden_replay_mismatches"), "payload"),
    ],
)
def test_corrupt_feed_is_invalid_and_never_trusted(calm, mutate, reason):
    doc = mutate(copy.deepcopy(calm[FEED]))
    result = _run(calm, doc)
    row = result["upstreams"][FEED]
    assert row["status"] == "INVALID" and row["reason"] == reason
    board = result["solana_speed_stack"]
    assert board["feed_backed"] is False and board["status"] == "INVALID"
    assert board["relay_p99_ms"] is None and board["invariants_breached"] is False
    assert "SOLANA_SPEED_STACK_INVARIANT_BREACH" not in result["compound_alerts"]
    # An optional, non-critical feed that fails closed costs one coverage point, never more.
    assert result["defcon"] == "DEFCON_4_GUARDED"


@pytest.mark.parametrize("junk", [None, [], "text", 7, {"schema": "apex.solana_speed_stack.v1"}])
def test_unreadable_or_empty_values_fail_closed(calm, junk):
    docs = copy.deepcopy(calm)
    docs[FEED] = junk  # supplied-but-unreadable (None is how the loader reports a corrupt file), unlike absent
    result = aggregate_institutional_intel(docs, now_ms=NOW)
    assert result["upstreams"][FEED]["status"] == "INVALID"
    assert result["solana_speed_stack"]["feed_backed"] is False
    assert verify_intel_summary(result)


# ------------------------------------------------------------------ 5. No URLs, keys or wallets, ever
SECRET_VALUES = [
    "https://mainnet.helius-rpc.com/?api-key=00000000-1111-2222-3333-444444444444",
    "http://127.0.0.1:8899",
    "wss://laserstream-mainnet.helius-rpc.com",
    "ws://localhost:10000",
    "grpc://relay.internal:443",
    "laserstream.example.com",
    "relay.rpcpool.com",
    "mainnet.helius-rpc.com",
    "https://x.test?token=abc",
    "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",
    "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d",
    "4vJ9JU1bJJE96FWSJKvHsmmFADCg4gpZQff4P3bkLKi5fS3F7dN3ZLW2tp1VFGoWkaYTYt29xewfcWzsPfhU7xKE",
    "0x" + "ab" * 20,
    "sk-live-secretsecretsecret1234",
    "ghp_abcdefghijklmnopqrstuvwxyz0123",
    "AKIAABCDEFGHIJKLMNOP",
    "Authorization: Bearer abc",
    "api_key: abc",
    "ab" * 32,
]


@pytest.mark.parametrize("secret", SECRET_VALUES)
def test_secret_url_or_wallet_in_any_value_rejects_the_whole_feed(calm, secret):
    # Planted in a blocker label, in an unread extra field, and in a nested list.
    for placement in (
        lambda d: d["thirty_min_benchmark_gate"].update(verdict="NO_GO", blockers=[secret]),
        lambda d: d.update(operator_note=secret),
        lambda d: d["relay"].update(history=[{"label": secret}]),
    ):
        doc = copy.deepcopy(calm[FEED])
        doc.pop("content_sha256")
        placement(doc)
        result = _run(calm, _resign(doc))
        row = result["upstreams"][FEED]
        assert row["status"] == "INVALID" and row["reason"] == "forbidden_value"
        rendered = json.dumps(result)
        assert secret not in rendered
        assert result["solana_speed_stack"]["benchmark_blockers"] == []
        assert result["solana_speed_stack"]["feed_backed"] is False


@pytest.mark.parametrize(
    "key, reason",
    [
        ("rpc_url", "forbidden_key"),
        ("rpcUrl", "forbidden_key"),
        ("endpoint", "forbidden_key"),
        ("grpc_endpoints", "forbidden_key"),
        ("wallet", "forbidden_key"),
        ("wallet_address", "forbidden_key"),
        ("pubkey", "forbidden_key"),
        ("fee_payer_address", "forbidden_key"),
        ("keypair", "forbidden_key"),
        ("hostname", "forbidden_key"),
        ("api_key", "forbidden_key"),
        ("apiKey", "forbidden_key"),
        ("private_key", "forbidden_key"),
        ("secret", "forbidden_key"),
        ("password", "forbidden_key"),
        ("mnemonic", "forbidden_key"),
        ("token", "forbidden_key"),
    ],
)
def test_forbidden_keys_reject_the_feed_even_with_innocuous_values(calm, key, reason):
    for target in ("top", "relay"):
        doc = copy.deepcopy(calm[FEED])
        doc.pop("content_sha256")
        (doc if target == "top" else doc["relay"])[key] = "1"
        result = _run(calm, _resign(doc))
        row = result["upstreams"][FEED]
        assert row["status"] == "INVALID" and row["reason"] == reason
        assert result["solana_speed_stack"]["feed_backed"] is False


def test_clean_identifiers_are_not_false_positives(calm):
    doc = _feed(thirty_min_benchmark_gate={
        "verdict": "NO_GO",
        "blockers": ["p99_over_budget", "golden_replay_gap", "queue:slope-up", "RSS_GUARD"],
    })
    result = _run(calm, doc)
    assert result["upstreams"][FEED]["status"] == "WARN"
    assert result["solana_speed_stack"]["benchmark_blockers"] == [
        "p99_over_budget", "golden_replay_gap", "queue:slope-up", "RSS_GUARD",
    ]


# ------------------------------------------------------------------ 6. refresh_all_intel round trip
def test_refresh_cli_writes_the_feed_and_the_saved_reload_matches(tmp_path):
    cmd = [
        sys.executable, "-X", "specialize=0", str(ROOT / "scripts" / "refresh_all_intel.py"),
        "--offline-only", "--write-snapshots", "--state-dir", str(tmp_path), "--now-ms", str(NOW),
    ]
    proc = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert len(proc.stdout.splitlines()) == 5
    wire = (tmp_path / "solana_speed_stack.json").read_text(encoding="utf-8")
    assert json.loads(wire) == refresh._sample_solana_speed_stack(NOW)

    doc = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert verify_intel_summary(doc)
    assert len(doc["upstreams"]) == 38
    assert doc["upstreams"][FEED]["status"] == "OK"
    assert doc["solana_speed_stack"]["feed_backed"] is True

    assert refresh.main(["--state-dir", str(tmp_path), "--now-ms", str(NOW)]) == 0
    saved = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    assert saved["input_mode"] == "saved"
    assert saved["upstreams"][FEED] == doc["upstreams"][FEED]
    assert saved["solana_speed_stack"] == doc["solana_speed_stack"]


def test_saved_snapshot_with_a_json_float_or_duplicate_key_is_invalid(tmp_path):
    good = refresh._sample_solana_speed_stack(NOW)
    wire = json.dumps(good)
    (tmp_path / "solana_speed_stack.json").write_text(wire.replace('"kamino_real_flash_fee_bps": "0.1"', '"kamino_real_flash_fee_bps": 0.1'), encoding="utf-8")
    assert refresh.load_snapshots(tmp_path)[FEED] is None
    (tmp_path / "solana_speed_stack.json").write_text(wire[:-1] + ', "drift_blocked_count": 9}', encoding="utf-8")
    assert refresh.load_snapshots(tmp_path)[FEED] is None
    (tmp_path / "solana_speed_stack.json").write_text(wire, encoding="utf-8")
    assert refresh.load_snapshots(tmp_path)[FEED] == good
    assert refresh.load_snapshots(tmp_path / "missing") == {}


# ------------------------------------------------------------------ 7. data.py viewer isolation
def _write_summary(tmp_path: Path, snapshots: dict) -> Path:
    summary = aggregate_institutional_intel(snapshots, now_ms=NOW, input_mode="offline-sample")
    path = tmp_path / "intel_summary.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    return path


def test_intel_summary_snapshot_carries_the_viewer_safe_board(tmp_path, sample):  # noqa: F811
    loaded = D.intel_summary_snapshot(_write_summary(tmp_path, sample))
    sol = loaded["solana_speed_stack"]
    assert sol["schema"] == "apex.solana_speed_stack_board.v1"
    assert sol["paper_shadow_only"] is True and sol["live_order_capable"] is False
    assert sol["status"] == "OK" and sol["feed_backed"] is True
    assert (sol["relay_p50_ms"], sol["relay_p95_ms"], sol["relay_p99_ms"]) == (11.4, 23.9, 38.2)
    assert sol["peak_rss_mb"] == 312.5 and sol["rss_guard_mb"] == 500.0 and sol["rss_guard_breached"] is False
    assert sol["exact_quote_cache_hit_rate_pct"] == 91.7 and sol["queue_depth_slope"] == -0.02
    assert sol["thirty_min_benchmark_gate"] == "GO" and sol["benchmark_blockers"] == []
    assert sol["golden_replay_mismatches"] == 0
    assert sol["kamino_real_flash_fee_bps"] == 0.1 and sol["marginfi_v2_flash_fee_bps"] == 0.0
    assert sol["kamino_fee_premium_bps"] == 0.1
    assert sol["unsigned_sim_pass_rate_pct"] == 97.5
    assert (sol["drift_blocked_count"], sol["drift_executed_count"]) == (4, 0)
    assert sol["invariants_breached"] is False and sol["rust_engines_active"] == 3
    assert set(sol["rust_hot_path_status"]) == set(ENGINES)
    assert json.dumps(loaded, allow_nan=False)
    # Existing boards are untouched by the new section.
    assert "master_desks_board" in loaded and "zero_capital_warroom" in loaded


def test_overview_payload_for_viewers_exposes_only_the_sanitized_board(tmp_path, sample):  # noqa: F811
    _write_summary(tmp_path, sample)
    payload = D.institutional_intel_snapshots(tmp_path, include_owner_billing=False)
    sol = payload["intel_summary"]["solana_speed_stack"]
    assert sol["feed_backed"] is True and sol["thirty_min_benchmark_gate"] == "GO"
    wire = json.dumps(payload)
    assert "content_sha256" not in wire
    assert sample[FEED]["content_sha256"] not in wire


def test_missing_section_is_absent_not_fabricated(tmp_path, sample):  # noqa: F811
    snaps = {k: v for k, v in sample.items() if k != FEED}
    loaded = D.intel_summary_snapshot(_write_summary(tmp_path, snaps))
    sol = loaded["solana_speed_stack"]
    assert sol["feed_backed"] is False and sol["status"] == "MISSING"
    assert sol["relay_p99_ms"] is None and sol["golden_replay_mismatches"] is None
    assert sol["rust_hot_path_status"] == {} and sol["rust_engines_active"] == 0
    assert sol["invariants_breached"] is False

    path = tmp_path / "legacy_summary.json"
    legacy = json.loads((tmp_path / "intel_summary.json").read_text(encoding="utf-8"))
    legacy.pop("solana_speed_stack")
    path.write_text(json.dumps(legacy), encoding="utf-8")
    assert "solana_speed_stack" not in D.intel_summary_snapshot(path)
    assert D._sanitize_solana_speed_stack(None) is None
    assert D._sanitize_solana_speed_stack([]) is None


def test_sanitizer_ignores_hostile_values_and_recomputes_invariants():
    hostile = {
        "status": "https://mainnet.helius-rpc.com/?api-key=abc",
        "feed_backed": True,
        "relay_p50_ms": "11.4", "relay_p95_ms": float("nan"), "relay_p99_ms": float("inf"),
        "peak_rss_mb": "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",
        "queue_depth_slope": True,
        "exact_quote_cache_hit_rate_pct": "91.7",
        "thirty_min_benchmark_gate": "go-live<script>alert(1)</script>",
        "benchmark_blockers": [
            "https://rpc.example.com/?api-key=abc", "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",
            "<img src=x onerror=alert(1)>", {"nested": "dict"}, 7, "clean_label",
        ],
        "golden_replay_mismatches": 2,
        "drift_executed_count": 1,
        "drift_blocked_count": -5,
        "invariants_breached": False,      # a lying file must not win over the counters
        "invariant_flags": ["totally_fine"],
        "rust_hot_path_status": {
            "meme_shield": "wss://relay.invalid", "jito_ev": "RUST_ACTIVE", "hl_alo": "turbo",
            "solana_amm": "parity_mismatch", "sneaky_engine": "RUST_ACTIVE",
        },
        "rpc_url": "https://secret.invalid/key", "wallet_address": "0x" + "ab" * 20,
        "marginfi_v2_flash_fee_bps": "99",
    }
    out = D._sanitize_solana_speed_stack(hostile)
    wire = json.dumps(out, allow_nan=False)
    assert not re.search(r"https?:|wss?:|://|api-key|0x[0-9a-f]{40}|9WzDX|rpc_url|wallet|script|onerror|sneaky", wire)
    assert out["status"] == "WARN"                     # unknown status is never echoed
    assert out["thirty_min_benchmark_gate"] is None
    assert out["benchmark_blockers"][-1] == "clean_label"
    assert out["benchmark_blockers"][:5] == ["redacted"] * 5
    assert out["relay_p95_ms"] is None and out["relay_p99_ms"] is None and out["peak_rss_mb"] is None
    assert out["queue_depth_slope"] is None and out["drift_blocked_count"] is None
    assert out["invariants_breached"] is True
    assert out["invariant_flags"] == ["SOLANA_DRIFT_EXECUTED", "SOLANA_GOLDEN_REPLAY_MISMATCH"]
    assert out["marginfi_v2_flash_fee_bps"] == 0.0
    assert out["rust_hot_path_status"] == {
        "meme_shield": "UNKNOWN", "jito_ev": "RUST_ACTIVE", "hl_alo": "UNKNOWN", "solana_amm": "PARITY_MISMATCH",
    }
    assert out["rust_engines_active"] == 1
    assert out["paper_shadow_only"] is True and out["live_order_capable"] is False


def test_sanitizer_only_trusts_feed_backed_true_for_engine_rows():
    out = D._sanitize_solana_speed_stack({"status": "MISSING", "feed_backed": "yes", "rust_hot_path_status": {"jito_ev": "RUST_ACTIVE"}})
    assert out["feed_backed"] is False and out["rust_hot_path_status"] == {} and out["rust_engines_active"] == 0
    assert out["rss_guard_breached"] is None


# ------------------------------------------------------------------ 8. Version sync, CSP 'self', JS syntax
def test_version_shell_csp_self_security_audit_and_js_syntax():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert f'version: "{V.VERSION}"' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")

    for path in (V2 / "intel_workbench.js", V2 / "app.css", V2 / "index.html", SW_JS):
        text = path.read_text(encoding="utf-8")
        urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
        assert not urls, f"External URL found in {path.name}: {urls}"
        assert "eval(" not in text and "new Function" not in text
        assert not re.search(r"\bon(?:click|load|error|mouseover|focus)\s*=", text, re.IGNORECASE)

    sa_res = SA.run_audit(ROOT)
    assert sa_res["ok"] is True, sa_res

    node = shutil.which("node")
    if node:
        for js_file in [SW_JS, *sorted(V2.glob("*.js"))]:
            r = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=60)
            assert r.returncode == 0, f"{js_file.name}: {r.stderr}"


# ------------------------------------------------------------------ 9. UI render in a Node VM
SOLANA_VM_SCRIPT = r"""
const fs = require("fs"), vm = require("vm");
const role = process.argv[5] || "viewer";
const el = (id) => ({
  id: id || "", innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "",
  children: [], dataset: {}, attrs: {},
  style: { setProperty(k, v) { this[k] = v; }, removeProperty(k) { delete this[k]; } },
  setAttribute(k, v) { this.attrs[k] = String(v); },
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
  querySelector() { return null; }, querySelectorAll() { return []; },
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  addEventListener() {}, appendChild(c) { this.children.push(c); return c; },
  focus() {}, scrollIntoView() {}, showModal() { this.open = true; }, close() { this.open = false; }, remove() {},
});
const els = {}, docEl = el("html");
const document = {
  documentElement: docEl, createElement: (t) => el(t), body: el("body"), hidden: false, activeElement: null, title: "",
  querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : s.includes("role") ? role : "" } : (els[s] = els[s] || el(s))),
  querySelectorAll: () => [], addEventListener() {},
};
const store = {}, loc = { hash: "#/risk/limits", hostname: "127.0.0.1" };
const ctx = {
  document, window: { addEventListener() {}, location: loc }, location: loc, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Set, Map, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.window.document = document;
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
vm.runInContext(fs.readFileSync(process.argv[3], "utf8") + "\n;globalThis.__T = { DATA, UI, PAGES, cmdFilter, CMD, intelWorkbenchHtml };", ctx);
const T = ctx.__T, now = Date.now(), fx = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };
const IW = ctx.window.ApexIntelWorkbench;

const liveHtml = T.intelWorkbenchHtml(fx["/api/overview"], { at: now, cached: false });
const breachHtml = T.intelWorkbenchHtml(fx["breach_overview"], { at: now, cached: false });
const nogoHtml = T.intelWorkbenchHtml(fx["nogo_overview"], { at: now, cached: false });
const emptyHtml = T.intelWorkbenchHtml({}, { at: now, cached: false });
const legacyHtml = T.intelWorkbenchHtml(fx["legacy_overview"], { at: now, cached: false });
const dirtyHtml = IW.renderSolanaSpeedStackHtml(fx["dirty"]);
const bareHtml = IW.renderSolanaSpeedStackHtml(null);
const topLevelHtml = IW.renderSolanaSpeedStackHtml({ solana_speed_stack: fx["top_level"] });

const queryTop = (q) => {
  document.querySelector("#cmdk-input").value = q;
  T.CMD.sel = 0;
  T.cmdFilter();
  return T.CMD.items[0] || null;
};

process.stdout.write(JSON.stringify({
  version: IW.version,
  guard: IW.SOLANA_RSS_GUARD_MB,
  engines: IW.SOLANA_RUST_ENGINES.map((e) => e.id),
  liveHtml, breachHtml, nogoHtml, emptyHtml, legacyHtml, dirtyHtml, bareHtml, topLevelHtml,
  cmdSolmev: queryTop("SOLMEV"),
  cmdLaser: queryTop("LASERSTREAM"),
  cmdRust: queryTop("RUSTPATH"),
}));
"""

XSS = '<script>alert(1)</script><img src=x onerror=alert(2)>" onclick="alert(3)'


def _overview_for(intel_summary: dict) -> dict:
    return {
        "health": {"bad": []}, "loops": [], "flags": [], "notices": [],
        "intel_workbench": {"overall_status": "OK", "present_count": 0, "total_verticals": 23, "intel_summary": intel_summary},
    }


def test_solana_speed_stack_card_render_breach_offline_cmdk_and_xss(tmp_path, calm):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    def loaded(doc):
        path = tmp_path / "s.json"
        snaps = copy.deepcopy(calm)
        snaps[FEED] = doc
        summary = aggregate_institutional_intel(snaps, now_ms=NOW, input_mode="offline-sample")
        path.write_text(json.dumps(summary), encoding="utf-8")
        return D.intel_summary_snapshot(path)

    live = loaded(calm[FEED])
    breach = loaded(_feed(drift_executed_count=2, golden_replay_mismatches=1))
    nogo = loaded(_feed(thirty_min_benchmark_gate={"verdict": "NO_GO", "blockers": ["p99_over_budget", "rss_over_guard"]},
                        **{"relay.peak_rss_mb": "541.3"}))
    legacy = copy.deepcopy(live)
    legacy.pop("solana_speed_stack")
    dirty = {
        "status": XSS, "feed_backed": True, "relay_p50_ms": 11.4, "relay_p95_ms": XSS, "relay_p99_ms": 38.2,
        "peak_rss_mb": 312.5, "rss_guard_mb": XSS, "queue_depth_slope": XSS, "exact_quote_cache_hit_rate_pct": XSS,
        "thirty_min_benchmark_gate": "NO_GO", "benchmark_blockers": [XSS, XSS],
        "golden_replay_mismatches": 0, "drift_blocked_count": 1, "drift_executed_count": 0,
        "kamino_real_flash_fee_bps": XSS, "marginfi_v2_flash_fee_bps": XSS, "unsigned_sim_pass_rate_pct": XSS,
        "rust_engines_active": XSS,
        "rust_hot_path_status": {"meme_shield": XSS, "jito_ev": XSS, "hl_alo": XSS, "solana_amm": XSS},
    }
    fx = {
        "/api/overview": _overview_for(live),
        "breach_overview": _overview_for(breach),
        "nogo_overview": _overview_for(nogo),
        "legacy_overview": _overview_for(legacy),
        "/api/runners": {"runners": []},
        "/api/desk": {"open": [], "trades": [], "closed": []},
        "/api/testnet/markets": {"rows": []},
        "/api/strategies": {"rows": {}},
        "/api/controls": {"jobs": []},
        "dirty": dirty,
        "top_level": live["solana_speed_stack"],
    }
    fx_p = tmp_path / "sol_fx.json"
    fx_p.write_text(json.dumps(fx), encoding="utf-8")
    vm_p = tmp_path / "sol_vm.js"
    vm_p.write_text(SOLANA_VM_SCRIPT, encoding="utf-8")
    proc = subprocess.run(
        [node, str(vm_p), str(V2 / "intel_workbench.js"), str(V2 / "app.js"), str(fx_p), "viewer"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    )
    out = json.loads(proc.stdout)
    assert out["version"] == "26.10.2" and out["guard"] == 500 and out["engines"] == list(ENGINES)

    # Healthy, feed-backed card inside the full workbench
    html = out["liveHtml"]
    assert 'data-solana-speed-stack="1"' in html and 'data-sol-state="ok"' in html
    assert "SOLMEV" in html and "Solana Speed-Stack" in html and "LaserStream Relay" in html
    assert "p50 11.4 ms" in html and "p99 38.2 ms" in html and "p95 23.9 ms" in html
    assert "312.5 / 500 MB" in html and 'data-sol-rss-meter="1"' in html and "187.5 MB headroom" in html
    assert 'data-sol-kpi="cache"' in html and "91.7%" in html
    assert "30M BENCH GO" in html and 'data-sol-kpi="gate"' in html
    assert "Golden Replay Mismatches" in html and "Invariant: must stay 0" in html
    assert "Kamino 0.10 bp vs MarginFi 0.00 bp" in html and "MarginFi v2 is 0 bp" in html
    assert "Unsigned Sim Pass Rate" in html and "97.5%" in html
    assert "blocked 4 · executed 0" in html
    assert "3/4 RUST" in html and "queue slope −0.02" in html
    for engine in ENGINES:
        assert f'data-sol-engine="{engine}"' in html
    assert "RUST ACTIVE" in html and "PYTHON FALLBACK" in html
    assert 'data-sol-breach="1"' not in html
    assert "data-act=" not in html and "NaN" not in html and "undefined" not in html and "[object" not in html
    assert html.index('data-master-desks-board="1"') < html.index('data-solana-speed-stack="1"') < html.index('class="iw-grid"')

    # Zero-invariant breach is loud
    bhtml = out["breachHtml"]
    assert 'data-sol-breach="1"' in bhtml and 'data-sol-state="breach"' in bhtml and "INVARIANT BREACH" in bhtml
    assert "Drift executed 2" in bhtml and "golden replay mismatches 1" in bhtml and "DEFCON 2" in bhtml
    assert "blocked 4 · executed 2" in bhtml
    assert "NaN" not in bhtml and "undefined" not in bhtml

    # NO-GO gate and RSS guard breach surface their blockers
    nhtml = out["nogoHtml"]
    assert "30M BENCH NO-GO" in nhtml and "Blockers: p99_over_budget, rss_over_guard" in nhtml
    assert "541.3 / 500 MB" in nhtml and "GUARD BREACHED +41.3 MB" in nhtml
    assert 'data-sol-breach="1"' not in nhtml

    # Offline fallbacks never invent numbers
    for key in ("emptyHtml", "legacyHtml", "bareHtml"):
        h = out[key]
        assert 'data-solana-speed-stack="1"' in h and 'data-sol-state="offline"' in h
        assert "OFFLINE FALLBACK" in h and "Standby" in h and "0/4 RUST" in h
        assert "30M BENCH STANDBY" in h and 'data-sol-rss-meter' not in h and 'data-sol-breach' not in h
        assert "NaN" not in h and "undefined" not in h
        assert "awaiting state/solana_speed_stack.json" in h
    assert "p50 11.4" not in out["emptyHtml"]

    # The card also resolves a top-level payload
    assert 'data-sol-state="ok"' in out["topLevelHtml"] and "p99 38.2 ms" in out["topLevelHtml"]

    # Command bar mnemonics
    assert out["cmdSolmev"]["focusSel"] == '[data-solana-speed-stack="1"]'
    assert out["cmdLaser"]["focusSel"] == '[data-sol-kpis="1"]'
    assert out["cmdRust"]["focusSel"] == '[data-sol-engines="1"]'

    # Hostile strings are escaped everywhere
    parser = _StrictHtmlAudit()
    parser.feed(out["dirtyHtml"])
    assert "script" not in parser.tags and "img" not in parser.tags
    for tag, attr, val in parser.attrs:
        assert not attr.startswith("on"), f"inline handler {attr} on <{tag}>"
        assert attr != "data-act"
        assert not (val and "javascript:" in val.lower())
    assert "<script>" not in out["dirtyHtml"] and "onerror=alert(2)>" not in out["dirtyHtml"]
    assert "NaN" not in out["dirtyHtml"] and "undefined" not in out["dirtyHtml"]


# ------------------------------------------------------------------ 10. sol_rpc_safety.mjs read-only allowlist
def _allowlist_members() -> set[str]:
    text = (SOL_BOT / "sol_rpc_safety.mjs").read_text(encoding="utf-8")
    block = re.search(r"READ_ONLY_SOL_RPC_METHODS\s*=\s*Object\.freeze\(\s*new Set\(\[(.*?)\]\)", text, re.S)
    assert block, "allowlist literal not found"
    body = re.sub(r"//[^\n]*", "", block.group(1))
    return set(re.findall(r'"([^"]+)"', body))


def test_sol_rpc_allowlist_adds_only_get_genesis_hash_and_stays_read_only():
    members = _allowlist_members()
    # W69 adds isBlockhashValid (pure read) for the cross-provider head quorum; nothing that signs or sends.
    assert members == {
        "getSlot", "getBlockHeight", "getLatestBlockhash", "getAccountInfo", "getMultipleAccounts",
        "getRecentPrioritizationFees", "getGenesisHash", "simulateTransaction", "isBlockhashValid",
    }
    assert not any(re.match(r"(?:send|sign|request|set|create|transfer|add|submit|broadcast)", m, re.I) for m in members)
    text = (SOL_BOT / "sol_rpc_safety.mjs").read_text(encoding="utf-8")
    assert MAINNET_GENESIS in text  # the comment names the hash a runner must verify
    assert "9-method read-only allowlist" in text

    node = shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--test", "--test-reporter=tap", str(SOL_BOT / "test" / "unit" / "sol_jito.test.mjs")],
            capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
        assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
        assert re.search(r"# fail 0\b", proc.stdout)
