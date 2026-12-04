"""Wave 61 B13 (Lane B): read-only GET /api/desk/* feeds over the liq / oracle / rate desks' sealed paper files (PRs #523, #537).

Every source here is produced by its real Lane A writer, so a schema or seal change upstream breaks these tests rather than the panel.
Each feed fails closed: missing, stale, corrupt, tampered (seal), future-dated, symlinked or oversized sources are UNKNOWN with a
reason and age, and an UNKNOWN answer never carries the keys a panel would draw green. A team link gets the answer less owner_detail
with addresses masked; a licensed (TERMINAL) link is refused; every answer is no-store. The reader loads no trading code at import."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from apex import live_recorders_suite as lrs
from apex import security_audit as SA
from apex.app import server as S
from apex.live import desk_status_feeds as F
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
ADDR = "0x" + "cd34" * 10
SEALS = {"o4": "alert_sha256", "o2": "snapshot_sha256", "o1": "summary_sha256", "o3": "snapshot_sha256", "r1": "snapshot_sha256",
         "r2": "report_sha256"}


def _keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from _keys(v)


def _reseal(doc: dict, key: str) -> dict:
    body = {k: v for k, v in doc.items() if k != key}
    return {**body, key: lrs.sha256_canonical(body)}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(F.O4_ARM_ENV, raising=False)
    monkeypatch.delenv(F.O4_GATE_PATH_ENV, raising=False)


# ------------------------------------------------------------------------------------------------ the real writers
def write_o4(root: Path) -> tuple[dict, float]:
    from apex.liq_desk import o4_alert_writer as W
    p = root / "state" / "paper"
    res = W.run_o4_poll(watch=("BTC", "JELLY"), post=W.fixture_post(), clock=W._fixture_clock(), fixture=True,
                        shadow_path=p / "o4_manipulation_alert.json", history_path=p / "o4_radar_history.json",
                        status_path=p / "o4_manipulation_alert_status.json", log_path=root / "o4.jsonl")
    assert res["status"] == "OK"
    return res["alert"], res["alert"]["now_ms"] / 1000.0


def write_o2(root: Path) -> tuple[dict, float]:
    from apex.liq_desk import o2_liq_map_adapter as A
    ctx, book, trades = A.fixture_tape_rows()
    out = A.process_snapshot(Path("2026-12-04T1200Z.json.gz"), doc=A.fixture_snapshot(),
                             context_fn=lambda c, t, m: A.market_context_from_tape_rows(c, t, m, ctx, book, trades))
    lrs.write_json_atomic(root / F.O2_LATEST, out)
    return out, A.FIXTURE_T_MS / 1000.0


def write_o1(root: Path) -> tuple[dict, float]:
    from apex.liq_desk import o1_liquidation_shadow_log as O1
    now_ms = (O1.FIXTURE_T0_S + 120 * 12) * 1000 + 800
    res = O1.run_scan(transport=O1.fixture_transport(), clock=lambda: now_ms, rows_path=root / "o1.jsonl",
                      cursor_path=root / "state" / "paper" / "o1_cursor.json", summary_path=root / F.O1_DAILY, sleep=lambda s: None)
    assert res["rows"]
    return json.loads((root / F.O1_DAILY).read_text(encoding="utf-8")), now_ms / 1000.0


def write_o3(root: Path) -> tuple[dict, float]:
    from apex.liq_desk import o3_oracle_lag_recorder as O3
    res = O3.record_oracle_lag(transport=O3.build_fixture_transport(), clock=O3._fixture_clock(), rows_path=root / "o3.jsonl",
                               snapshot_path=root / F.O3_SNAPSHOT, status_path=root / F.O3_STATUS)
    assert res["snapshot"] is not None
    return res["snapshot"], res["snapshot"]["recorded_at_ms"] / 1000.0


def write_r1(root: Path, now_ms: int) -> dict:
    from apex.rates import usd_rate_map as urm
    snap = urm.build_offline_sample_snapshot(now_ms=now_ms)
    lrs.write_json_atomic(root / F.R1_SNAPSHOT, snap)
    return snap


def write_r2(root: Path) -> tuple[dict, float]:
    from apex.rates import r2_paper_book as R2
    rep = R2.run_book(R2.build_fixture_snapshots(hours=24))
    lrs.write_json_atomic(root / F.R2_REPORT, rep)
    return rep, rep["last_as_of_ms"] / 1000.0


# ------------------------------------------------------------------------------------------------ seal parity with the writers
def test_the_stdlib_seal_check_matches_every_writers_own_verify(tmp_path):
    from apex.liq_desk import o1_liquidation_shadow_log as O1, o2_liq_map_adapter as A, o3_oracle_lag_recorder as O3
    from apex.liq_desk import o4_alert_writer as W
    from apex.rates import r2_paper_book as R2, usd_rate_map as urm
    docs = {"o4": (write_o4(tmp_path)[0], F.O4_SCHEMA, W.verify_alert_doc), "o2": (write_o2(tmp_path)[0], F.O2_SCHEMA, A.verify_doc),
            "o1": (write_o1(tmp_path)[0], F.O1_SCHEMA, None), "o3": (write_o3(tmp_path)[0], F.O3_SCHEMA, O3.verify_snapshot),
            "r1": (write_r1(tmp_path, 1_796_380_800_000), F.R1_SCHEMA, urm.verify_usd_rate_map_snapshot),
            "r2": (write_r2(tmp_path)[0], F.R2_SCHEMA, R2.verify_report)}
    for name, (doc, schema, verify) in docs.items():
        disk = json.loads(json.dumps(doc, default=str))        # what a reader sees on disk: Decimals already strings
        kw = {"also_exclude": ("content_sha256",)} if name == "r1" else {}
        assert F.seal_ok(disk, SEALS[name], schema, **kw) == (True, "OK"), name
        tampered = dict(disk, **{"schema": schema, "tamper": 1})
        assert F.seal_ok(tampered, SEALS[name], schema, **kw) == (False, "SEAL_MISMATCH"), name
        assert F.seal_ok({**disk, SEALS[name]: "z"}, SEALS[name], schema, **kw)[1] == "MISSING_OR_MALFORMED_SEAL"
        assert F.seal_ok(disk, SEALS[name], schema + ".other", **kw)[1] == "SCHEMA_MISMATCH"
        if verify is not None:
            assert verify(disk) is True and verify(tampered) is False, name
    o1 = docs["o1"][0]
    assert O1.summarize([], 0)["schema"] == F.O1_SCHEMA and F.seal_ok({**o1, "live_order_capable": True}, SEALS["o1"], F.O1_SCHEMA)[0] is False


# ------------------------------------------------------------------------------------------------ O4 alert
def test_o4_shadow_alert_reads_ok_with_vetoes_and_no_arming(tmp_path):
    alert, t = write_o4(tmp_path)
    out = F.o4_alert(tmp_path, env={}, now=t + 5)
    assert out["status"] == "OK" and out["mode"] == "SHADOW" and out["armed"] is None
    assert out["vetoed_tokens"] == alert["o4_vetoed_tokens"] and "JELLY" in out["vetoed_tokens"]
    assert out["veto_reasons"]["JELLY"] and out["input_age_s"] == 5.0 and out["stale_after_s"] == 30.0
    env = out["owner_detail"]["env"]
    assert env == {"arm_env_present": False, "gate_path_env_present": False, "env_scope": env["env_scope"]} and "env" not in out
    assert out["live"]["reason"] == "GATE_PATH_ENV_NOT_SET_IN_APP" and out["last_poll"]["status"] == "OK"
    assert out["owner_detail"]["coins"]["JELLY"]["veto"] is True and "oracle_divergence_pct" in out["owner_detail"]["coins"]["BTC"]["metrics"]


def test_o4_env_presence_only_and_armed_live_file_decides(tmp_path):
    alert, t = write_o4(tmp_path)
    live = tmp_path / "gate" / "alert.json"
    lrs.write_json_atomic(live, _reseal({**alert, "writer_mode": "ARMED_LIVE"}, "alert_sha256"))
    env = {F.O4_ARM_ENV: "WRITE_LIVE_O4_ALERT", F.O4_GATE_PATH_ENV: str(live)}
    out = F.o4_alert(tmp_path, env=env, now=t + 1)
    assert out["status"] == "OK" and out["armed"] is True and out["mode"] == "ARMED_LIVE"
    assert out["owner_detail"]["env"]["arm_env_present"] is True and out["owner_detail"]["env"]["gate_path_env_present"] is True
    body = json.dumps(out, default=str)
    assert "WRITE_LIVE_O4_ALERT" not in body and str(tmp_path) not in body and out["source"] == "gate path (APEX_MANIPULATION_ALERT_PATH)"
    # gate path set but its file is stale: the gate blocks every opening, so the answer is UNKNOWN even though the shadow is fresh
    lrs.write_json_atomic(live, _reseal({**alert, "writer_mode": "ARMED_LIVE", "now_ms": alert["now_ms"] - 120_000}, "alert_sha256"))
    out = F.o4_alert(tmp_path, env=env, now=t + 1)
    assert out["status"] == "UNKNOWN" and out["reason"] == "STALE" and out["armed"] is None and "vetoed_tokens" not in out
    assert out["shadow"]["status"] == "OK"
    lrs.write_json_atomic(live, alert)                                       # a SHADOW-mode file at the gate path is not an armed writer
    assert F.o4_alert(tmp_path, env=env, now=t + 1)["reason"] == "NOT_ARMED_LIVE_WRITER"


@pytest.mark.parametrize("case", ["missing", "stale", "future", "corrupt", "tampered", "unsealed", "float", "too_large"])
def test_o4_fails_closed_without_a_veto_list(tmp_path, case):
    alert, t = write_o4(tmp_path)
    p, now = tmp_path / F.O4_ALERT, t + 1
    if case == "missing":
        p.unlink()
    elif case == "stale":
        now = t + 31
    elif case == "future":
        now = t - 10
    elif case == "corrupt":
        p.write_text("{not json", encoding="utf-8")
    elif case == "tampered":
        p.write_text(json.dumps({**alert, "o4_vetoed_tokens": []}), encoding="utf-8")
    elif case == "unsealed":
        p.write_text(json.dumps({k: v for k, v in alert.items() if k != "alert_sha256"}), encoding="utf-8")
    elif case == "float":
        p.write_text(json.dumps(alert).replace('"now_ms":', '"x": 1.5, "now_ms":'), encoding="utf-8")
    elif case == "too_large":
        p.write_bytes(b" " * (F.L.MAX_FILE_BYTES + 1))
    out = F.o4_alert(tmp_path, env={}, now=now)
    want = {"missing": "MISSING", "stale": "STALE", "future": "FUTURE_TIMESTAMP", "corrupt": "CORRUPT", "tampered": "SEAL_SEAL_MISMATCH",
            "unsealed": "SEAL_MISSING_OR_MALFORMED_SEAL", "float": "CORRUPT", "too_large": "TOO_LARGE"}[case]
    assert out["status"] == "UNKNOWN" and out["reason"] == want and out["mode"] is None
    assert not {"vetoed_tokens", "veto_reasons"} & set(out) and set(out["owner_detail"]) == {"env"}


# ------------------------------------------------------------------------------------------------ O2 engine
def test_o2_engine_snapshot_reads_actions_and_clusters(tmp_path):
    _, t = write_o2(tmp_path)
    out = F.o2_liq_map_engine(tmp_path, now=t + 60)
    assert out["status"] == "OK" and out["snapshot"] == "2026-12-04T1200Z.json.gz" and out["age_s"] == 60.0
    btc = out["coins"]["BTC"]
    assert btc["status"] == "OK" and btc["magnet_action"] and btc["ride_chain_action"] and btc["o4_self_defence_veto"] is False
    assert btc["nearest_dense_long"] is None or set(btc["nearest_dense_long"]) == {"side", "distance_pct"}
    assert out["status_counts"] == {"OK": 1} and "BTC" in out["owner_detail"]["coins"]
    stale = F.o2_liq_map_engine(tmp_path, now=t + F.O2_STALE_S + 1)
    assert stale["status"] == "UNKNOWN" and stale["reason"] == "STALE" and "coins" not in stale


def test_o2_failed_coin_shows_its_status_only(tmp_path):
    out, t = write_o2(tmp_path)
    out = dict(out, coins={**out["coins"], "ETH": {"coin": "ETH", "status": "NO_MARKET_CONTEXT:ctx_stale"}})
    lrs.write_json_atomic(tmp_path / F.O2_LATEST, _reseal(out, "snapshot_sha256"))
    res = F.o2_liq_map_engine(tmp_path, now=t)
    assert res["coins"]["ETH"] == {"status": "NO_MARKET_CONTEXT:ctx_stale"} and res["status_counts"]["NO_MARKET_CONTEXT"] == 1


# ------------------------------------------------------------------------------------------------ O1 shadow log
def test_o1_daily_summary_with_measured_and_assumed_latency_labels(tmp_path):
    doc, t = write_o1(tmp_path)
    out = F.o1_liquidation_shadow(tmp_path, now=t + 10)
    assert out["status"] == "OK" and out["events_logged"] == doc["events_logged"] and out["days"]
    day = out["days"][0]
    assert day["events"] >= 1 and sum(day["verdicts"].values()) == day["events"]
    assert day["latency"]["detect_ms"] == "ASSUMED" and day["latency"]["builder_cutoff_ms"] == "ASSUMED"
    assert set(out["latency_labels"]) == {"head_lag_ms", "submit_ms", "detect_ms", "builder_cutoff_ms"}
    assert set(out["week"]) == {"days", "week_complete", "events", "won_events"} and out["week"]["week_complete"] is False
    assert "net_bonus_usd" in out["owner_detail"]["days"][day["utc_day"]]
    assert not {"net_bonus_usd", "gross_bonus_usd", "won_net_bonus_usd"} & set(_keys({k: v for k, v in out.items() if k != "owner_detail"}))
    assert F._latency_label({"submit_ms:MEASURED_RPC_RTT_LOWER_BOUND": 2, "submit_ms:ASSUMED": 1, "x:ASSUMED": 0}) == {"submit_ms": "MIXED"}
    assert F.o1_liquidation_shadow(tmp_path, now=t + F.O1_STALE_S + 1)["reason"] == "STALE"


# ------------------------------------------------------------------------------------------------ O3 oracle lag
def test_o3_snapshot_reads_per_feed_lag_and_fails_closed(tmp_path):
    snap, t = write_o3(tmp_path)
    out = F.o3_oracle_lag(tmp_path, now=t + 3)
    assert out["status"] == "OK" and out["per_feed"] and out["feeds"] and out["history"]["rows_verified"] >= 1
    feed = next(iter(out["per_feed"].values()))
    assert {"lag_ms_p50", "lag_ms_p99", "cross_clock", "lag_clock"} <= set(feed)
    assert out["last_poll"]["status"] == snap["status"] and "errors" in out["owner_detail"]
    (tmp_path / F.O3_SNAPSHOT).write_text(json.dumps({**snap, "paper_shadow_only": False}), encoding="utf-8")
    bad = F.o3_oracle_lag(tmp_path, now=t + 3)
    assert bad["status"] == "UNKNOWN" and bad["reason"].startswith("SEAL_") and "per_feed" not in bad and bad["last_poll"]
    lrs.write_json_atomic(tmp_path / F.O3_SNAPSHOT, _reseal({**snap, "paper_shadow_only": False}, "snapshot_sha256"))
    assert F.o3_oracle_lag(tmp_path, now=t + 3)["reason"] == "SEAL_SCHEMA_MISMATCH"


# ------------------------------------------------------------------------------------------------ R1 rate map + R2 paper book
def test_r1_rate_map_with_okx_and_r2_book_without_a_verdict(tmp_path):
    rep, t2 = write_r2(tmp_path)
    write_r1(tmp_path, int(t2 * 1000))
    out = F.r1_rate_map(tmp_path, now=t2 + 60)
    assert out["status"] == "OK" and out["counts"]["valid_rate_count"] >= 1 and out["quotes_by_venue"]
    assert out["cheapest_borrow"]["effective_borrow_apr_pct"] and isinstance(out["okx_funding_quotes"], int)
    assert out["owner_detail"]["borrow_ladder"] and "cost_drag_apr_pct" not in out["cheapest_borrow"]
    r2 = out["r2"]
    assert r2["status"] == "OK" and r2["verdict"] == "UNREGISTERED_NO_VERDICT" and r2["registration_status"] == "PENDING_NOT_IN_HL_EDGE"
    assert r2["snapshots"] == rep["snapshots"] and "total_pnl_usd" in out["owner_detail"]["r2"]["variants"]["base"]
    assert "total_pnl_usd" not in set(_keys(r2))
    # a report that claims a verdict while unregistered is never echoed
    lrs.write_json_atomic(tmp_path / F.R2_REPORT, _reseal({**rep, "verdict": "PASS"}, "report_sha256"))
    r2 = F.r1_rate_map(tmp_path, now=t2 + 60)["r2"]
    assert r2["status"] == "UNKNOWN" and r2["reason"] == "REGISTRATION_STATE_UNRECOGNISED" and r2["verdict"] == "UNREGISTERED_NO_VERDICT"


def test_r1_okx_quotes_are_counted(tmp_path):
    snap = write_r1(tmp_path, 1_796_380_800_000)
    base = F.r1_rate_map(tmp_path, now=1_796_380_800.0)["okx_funding_quotes"]
    snap = dict(snap, rate_quotes=list(snap["rate_quotes"]) + [{"quote_id": "okx-btc", "venue": "okx", "instrument": "BTC-USDT-SWAP"}])
    lrs.write_json_atomic(tmp_path / F.R1_SNAPSHOT, _reseal({k: v for k, v in snap.items() if k != "content_sha256"}, "snapshot_sha256"))
    out = F.r1_rate_map(tmp_path, now=1_796_380_800.0)
    assert out["status"] == "OK" and out["okx_funding_quotes"] == base + 1


@pytest.mark.parametrize("case", ["missing", "stale", "tampered", "content_mismatch"])
def test_r1_fails_closed_without_rates(tmp_path, case):
    snap = write_r1(tmp_path, 1_796_380_800_000)
    now = 1_796_380_800.0
    if case == "missing":
        (tmp_path / F.R1_SNAPSHOT).unlink()
    elif case == "stale":
        now += F.R1_STALE_S + 1
    elif case == "tampered":
        (tmp_path / F.R1_SNAPSHOT).write_text(json.dumps({**snap, "summary": {**snap["summary"], "headline_net_spread_pct": "99"}}),
                                              encoding="utf-8")
    elif case == "content_mismatch":
        (tmp_path / F.R1_SNAPSHOT).write_text(json.dumps({**snap, "content_sha256": "0" * 64}), encoding="utf-8")
    out = F.r1_rate_map(tmp_path, now=now)
    assert out["status"] == "UNKNOWN" and not {"cheapest_borrow", "highest_carry_or_lend", "counts"} & set(out)
    assert out["r2"]["status"] == "UNKNOWN" and out["r2"]["reason"] == "MISSING" and out["r2"]["verdict"] == "UNREGISTERED_NO_VERDICT"


# ------------------------------------------------------------------------------------------------ path safety
def test_symlinked_sources_are_refused(tmp_path):
    _, t = write_o2(tmp_path)
    real = tmp_path / F.O2_LATEST
    moved = tmp_path / "elsewhere.json"
    real.rename(moved)
    try:
        real.symlink_to(moved)
    except OSError:
        pytest.skip("symlinks need privilege here")
    out = F.o2_liq_map_engine(tmp_path, now=t)
    assert out["status"] == "UNKNOWN" and out["reason"] == "NOT_REGULAR"


# ------------------------------------------------------------------------------------------------ the server routes
def test_every_desk_route_is_served_classified_and_not_licensed():
    assert set(F.ROUTES) <= set(S.routes()) and set(F.ROUTES) <= SA.VIEWER_SAFE_API_ROUTES
    assert not set(F.ROUTES) & set(S.LICENSED_ALLOWED_GET_PATHS)


def test_owner_gets_owner_detail_viewer_does_not_and_addresses_are_masked(server, phones, root):
    _R, _v, vtok = phones
    import time as _t
    from apex.liq_desk import o2_liq_map_adapter as A
    out, _ = write_o2(root)
    out = dict(out, t_ms=int(_t.time() * 1000), coins={**out["coins"], "ETH": {"status": f"NO_MARKET_CONTEXT:wallet {ADDR}"}})
    lrs.write_json_atomic(root / F.O2_LATEST, _reseal(out, "snapshot_sha256"))
    assert A.verify_doc(json.loads((root / F.O2_LATEST).read_text(encoding="utf-8")))
    path = "/api/desk/o2_liq_map_engine"
    code, body, hdr = _req(server, path, headers={"X-APEX-Token": TOKEN})
    owner = json.loads(body)
    assert code == 200 and hdr["Cache-Control"] == "no-store" and owner["status"] == "OK" and "owner_detail" in owner
    code, body, hdr = _req(server, path, headers={"X-APEX-Token": vtok})
    viewer = json.loads(body)
    assert code == 200 and hdr["Cache-Control"] == "no-store" and viewer["status"] == "OK"
    assert "owner_detail" not in set(_keys(viewer)) and ADDR not in body.decode()
    assert viewer["coins"]["ETH"]["status"].startswith("NO_MARKET_CONTEXT:wallet 0xcd34")


def test_missing_sources_answer_unknown_through_the_server_for_both_roles(server, phones, root):
    _R, _v, vtok = phones
    for tok in (TOKEN, vtok):
        for path in F.ROUTES:
            code, body, hdr = _req(server, path, headers={"X-APEX-Token": tok})
            out = json.loads(body)
            assert code == 200 and out["status"] == "UNKNOWN" and out["reason"] == "MISSING" and hdr["Cache-Control"] == "no-store"
            assert str(root) not in body.decode() and str(root).replace("\\", "/") not in body.decode()
            if tok == vtok:
                assert "owner_detail" not in out


def test_licensed_and_tokenless_requests_are_refused(server, phones):
    _R, _v, vtok = phones
    for path in F.ROUTES:
        assert _req(server, path)[0] == 401
        assert _req(server, path + "?edition=terminal", headers={"X-APEX-Token": TOKEN})[0] == 403
        assert _req(server, path, headers={"X-APEX-Token": vtok, "X-APEX-Edition": "terminal"})[0] == 403


# ------------------------------------------------------------------------------------------------ import hygiene
def test_the_reader_module_loads_no_trading_code_at_import():
    code = ("import sys, apex; base = set(sys.modules); import apex.live.desk_status_feeds; "
            "ok = ('apex.live', 'apex.live.live_status_feeds', 'apex.live.desk_status_feeds'); "
            "bad = sorted(m for m in set(sys.modules) - base if m.startswith('apex') and m not in ok); print(bad); assert not bad")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60, env={**os.environ})
    assert r.returncode == 0, r.stdout + r.stderr


# ------------------------------------------------------------------------------------------------ review fixes (PR #543)
@pytest.mark.parametrize("live_action", ["withheld_incomplete_poll_gate_fails_closed", "written"])
def test_o4_armed_writer_with_gate_path_not_visible_in_app_is_never_shadow_ok(tmp_path, live_action):
    """The writer is armed in its own process (status action.live != not_armed) but the app has no gate-path env: the runners'
    gate file may be stale and blocking every opening, so the fresh shadow file must not read SHADOW / OK."""
    alert, t = write_o4(tmp_path)
    status_p = tmp_path / F.O4_STATUS
    pdoc = json.loads(status_p.read_text(encoding="utf-8")) if status_p.exists() else {"evaluated_at_ms": alert["now_ms"]}
    pdoc["action"] = {**(pdoc.get("action") or {}), "shadow": "written", "live": live_action}
    lrs.write_json_atomic(status_p, pdoc)
    out = F.o4_alert(tmp_path, env={}, now=t + 1)
    assert out["status"] == "UNKNOWN" and out["reason"] == "ARMED_WRITER_GATE_PATH_NOT_VISIBLE_IN_APP"
    assert out["mode"] is None and out["armed"] is None and "vetoed_tokens" not in out
    pdoc["action"]["live"] = "not_armed"                                     # a genuinely shadow-only writer still reads SHADOW / OK
    lrs.write_json_atomic(status_p, pdoc)
    out = F.o4_alert(tmp_path, env={}, now=t + 1)
    assert out["status"] == "OK" and out["mode"] == "SHADOW"


def test_o4_token_with_surrounding_space_is_rejected_like_the_gate(tmp_path):
    alert, t = write_o4(tmp_path)
    lrs.write_json_atomic(tmp_path / F.O4_ALERT, _reseal({**alert, "o4_vetoed_tokens": [" JELLY"]}, "alert_sha256"))
    out = F.o4_alert(tmp_path, env={}, now=t + 1)
    assert out["status"] == "UNKNOWN" and out["reason"] == "SHAPE_INVALID" and "vetoed_tokens" not in out
