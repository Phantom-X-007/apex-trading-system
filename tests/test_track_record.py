"""The track record pack: its figures are ledger_verify's own, a ledger that does not verify is said to, and no address is ever written."""
import json
import math
import re

import pandas as pd
import pytest

from apex.fund import ledger as L
from apex.fund import ledger_verify as lv
from apex.fund import track_record as TR
from tests.test_ledger import T0, three_hours, tick, world  # noqa: F401  (world is the shared synthetic-ledger fixture)


def _verifier(folder):
    """What ledger_verify computes on its own, as its command line runs it."""
    r = lv.replay(folder)
    a = lv.anchors(folder, r["hashes"])
    bad = r["problems"] + a["problems"] + lv.coverage_problems(a) + lv.check_inputs(folder, r["entries"])
    return r, a, bad


def _day_long(world, hours=30):
    """A ledger a little over a day long, BTC rising each hour, hl_core's rule relaxed so a clean ledger reaches CANDIDATE."""
    folder, _, venue, _ = world
    L.REGISTRY["books"]["hl_core"]["rule"] = {"weeks": 0, "min_ann": 0.0, "max_dd": 0.99, "worst_day": -0.99, "text": "test rule"}
    for h in range(hours):
        venue.mids.update({"BTC": 100.0 * 1.01 ** h})
        tick(world, T0 + pd.Timedelta(hours=h))
    return folder


def test_the_figures_are_the_verifiers_own(world):
    folder = three_hours(world)
    rep = TR.build(folder)
    r, a, bad = _verifier(folder)
    assert rep["verifies"] is True and bad == []
    assert rep["ledger"]["lines"] == len(r["entries"]) == 4
    assert rep["ledger"]["first_hash"] == r["hashes"][0] and rep["ledger"]["last_hash"] == r["hashes"][-1]
    assert rep["ledger"]["first_time"] == r["entries"][0]["t"] and rep["ledger"]["last_time"] == r["entries"][-1]["t"]
    assert all(c["ok"] for k, c in rep["checks"].items() if k != "venue") and rep["checks"]["venue"]["ok"] is None
    assert rep["anchors"]["covered"] == sum(c is not None for c in a["covered"]) and rep["anchors"]["ots_pending"] == a["pending"]
    board = "\n".join(lv.board({**r, "problems": bad}, a))
    for b in rep["books"]:
        spec = r["registry"]["books"][b["book"]]
        path = r["paths"][b["book"]]
        iv = lv.proven(path, a["covered"])
        s = lv.stats([x for x in iv if x[4]])
        assert b["registered"] == spec["registered"]
        assert b["proven_days"] == s["days"] and b["proven_return"] == s["total"] and b["max_drawdown"] == s["max_dd"]
        assert b["worst_day"] == s["worst_day"] and b["sharpe"] == s["sharpe"]
        assert (b["unproven_intervals"], b["unproven_pnl"]) == lv.unproven(path, a["covered"])
        assert (b["band_low"], b["band_high"]) == lv.band(spec["band"], s["days"])
        assert b["verdict"] == lv.verdict(spec["rule"], s, True)
        assert f"Verdict now (return and Sharpe on proven intervals, drawdown and worst day with unproven losses): {b['verdict']}" in board          # the verifier's own printout says the same
        assert f"{s['total']:+.2%}" in board and f"{s['days']:.1f} of them proven" in board
        assert math.prod(1 + x for _, x in b["daily_proven"]) - 1 == pytest.approx(s["total"])
        assert min(x for _, x in b["daily_proven"]) == pytest.approx(s["worst_day"])
    html = TR.render_html(rep)
    assert rep["ledger"]["first_hash"] in html and rep["ledger"]["last_hash"] in html and "ledger_verify.py &lt;folder&gt; --online" in html
    assert "modelled" in html and "Past results do not predict" in html and "short history" in html and "<svg" in html
    assert "<script" not in html.lower() and "http://" not in html and "https://" not in html      # nothing loaded from anywhere


def test_a_day_long_clean_ledger_reaches_its_verdict_and_a_tampered_line_takes_it_away(world):
    folder = _day_long(world)
    rep = TR.build(folder)
    core = [b for b in rep["books"] if b["book"] == "hl_core"][0]
    assert rep["verifies"] and core["proven_days"] >= 1 and core["verdict"] == "CANDIDATE"
    assert len(core["daily_proven"]) == 2 and sum(len(b["daily_proven"]) for b in rep["books"]) == 4
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    e = json.loads(lines[5])
    e["books"]["hl_core"]["equity"] += 25.0                     # one number in one line
    lines[5] = lv.dumps(e)
    (folder / "ledger.jsonl").write_bytes(b"\n".join(lines))
    rep = TR.build(folder)
    assert rep["verifies"] is False and rep["checks"]["numbers"]["ok"] is False and rep["checks"]["chain"]["ok"] is False
    assert "line 5 hl_core: equity does not recompute" in rep["checks"]["numbers"]["first"] and rep["first_problem"]
    assert all(b["verdict"] != "CANDIDATE" for b in rep["books"])
    # the tampered line breaks the chain, so every later line loses its time-stamp cover: UNPROVEN (HL_EDGE 95), never a pass
    assert [b for b in rep["books"] if b["book"] == "hl_core"][0]["verdict"] in ("BLOCKED: the ledger does not verify", "UNPROVEN")
    html = TR.render_html(rep)
    assert "The ledger does not verify." in html and "CANDIDATE" not in html


def test_no_address_like_string_reaches_the_page_or_its_json(world, tmp_path):
    folder = three_hours(world)
    rep = TR.build(folder)
    addr = "0x" + "ab12" * 10
    rep["books"][0]["rule"] = f"sent from {addr}"                # as if a problem or registry text carried one
    rep["first_problem"] = f"key 0x{'cd' * 32}"
    rep = TR._scrub(rep)
    html = TR.render_html(rep)
    files = TR.write(rep, tmp_path / "out" / "pack.html")
    pat = re.compile(r"0x[0-9a-fA-F]{40}")
    assert not pat.search(html) and not pat.search(files["json"].read_text(encoding="utf-8"))
    raw = TR.render_html({**rep, "first_problem": addr, "verifies": False})      # the page scrubs on its own too
    assert not pat.search(raw)


def test_the_command_line_writes_both_files(world, tmp_path):
    folder = three_hours(world)
    out = tmp_path / "pack" / "track_record.html"
    assert TR.main([str(folder), "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("<!DOCTYPE html>")
    js = json.loads((tmp_path / "pack" / "track_record.json").read_text(encoding="utf-8"))
    assert js["verifies"] is True and js["ledger"]["lines"] == 4 and {b["book"] for b in js["books"]} == {"hl_core", "full_stack_b"}
    lines = (folder / "ledger.jsonl").read_bytes().split(b"\n")
    (folder / "ledger.jsonl").write_bytes(b"\n".join([lines[0], lines[2], lines[3]]) + b"\n")
    assert TR.main([str(folder), "--out", str(out)]) == 1         # written anyway, and the exit code says it does not verify
    assert json.loads((tmp_path / "pack" / "track_record.json").read_text(encoding="utf-8"))["verifies"] is False


def test_an_empty_ledger_folder_gives_a_page_not_an_error(tmp_path):
    rep = TR.build(tmp_path)
    assert rep["verifies"] is False and "empty" in rep["first_problem"] and rep["books"] == []
    assert "does not verify" in TR.render_html(rep)


def test_the_app_job_and_its_page(tmp_path):
    from apex.app import controls as C
    job = C.JOBS["track_record"]
    assert job["level"] == C.SAFE and job["title"] == "Build the track record pack"
    assert job["cmd"]()[1:3] == ["-m", "apex.fund.track_record"]
