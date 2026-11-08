"""The dashboard builds from state on disk, says what it could not find, and never writes to state."""
import gzip
import json
import os
import time
from html.parser import HTMLParser

import pandas as pd
import pytest

from apex import dashboard


@pytest.fixture(autouse=True)
def _no_live_state(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)       # hl_status.check also reads a few relative live paths


def fixture(tmp_path):
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    sh, ex, tp, led = tmp_path / "state/fund/hl_shadow", tmp_path / "state/hl_core_exec", tmp_path / "tape", tmp_path / "ledger"
    sh.mkdir(parents=True)
    (sh / "summary.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "start": "2026-11-05",
                                                 "hl_core": {"verdict": "COLLECTING", "weeks": 1, "total_return": 0.0115, "ann_return": 3.0, "max_dd": 0.0, "worst_day": 0.002},
                                                 "binance_carry": {"verdict": "COLLECTING", "weeks": 0, "t": 0.0, "total_return": 0.0}}))
    pd.DataFrame({"net": [0.006, 0.003, -0.001]}, index=pd.date_range("2026-11-05", periods=3)).to_parquet(sh / "hl_core_daily.parquet")
    (sh / "xyz_summary.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "start": "2026-11-05",
                                                     "weekend_fade": {"verdict": "FAILED", "weeks": 2, "total_return": -0.02, "max_dd": 0.11}}))
    es = tmp_path / "state/fund/estate_shadow"
    es.mkdir(parents=True)
    (es / "summary.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "last_bar": "x",
                                                 "rules": {"bayes_band": {"cluster": 231, "start": "2026-11-09", "weeks": 0.0, "coins": 20, "verdict": "COLLECTING", "design": "band_vt 4h"}}}))
    for mode, eqs in (("paper", [10000.0, 9950.0, 10030.0]), ("stack", [10000.0, 10064.55])):
        d = ex / mode
        d.mkdir(parents=True)
        (d / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "last_traded": now.isoformat(), "status": "traded", "trigger": "schedule", "hedge_gap": 0.0,
                                                    **({"margin_use": 0.406, "funding_paid": -7.63} if mode == "stack" else {})}))
        (d / "last_watch.json").write_text(json.dumps({"ran": now.isoformat(), "no_price": []}))
        (d / "risk.json").write_text(json.dumps({"peak": 10074.65}))
        with open(d / "journal.jsonl", "w") as f:
            for i, e in enumerate(eqs):
                f.write(json.dumps({"ran": (now - pd.Timedelta(hours=len(eqs) - i)).isoformat(), "equity": e, "spot_orders": [],
                                    "fills": [{"coin": "HYPE", "ok": True}] if i == len(eqs) - 1 else []}) + "\n")
    (ex / "stack_n").mkdir()           # a runner that has not run
    b = tp / "bbo" / now.strftime("%Y-%m-%d")
    b.mkdir(parents=True)
    with gzip.open(b / f"{now.strftime('%H')}.csv.gz", "wt") as g:
        g.write("x")
    docs = tmp_path / "ESTATE_LEDGER.md"
    docs.write_text("# Ledger\n\n## Results\n\n### Cluster 231: the trend book (`python -m x`)\n\nText. **Every period positive.** More.\n\n"
                    "### Cluster 237: bot rules\n\nSix rules. **None passes.**\n\n## Other\n")
    return dict(shadow=sh, exec_dir=ex, tape=tp, ledger=led, docs=docs, commit_gb=30.0)


class _Check(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.tags = [], set()

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        if tag not in ("meta", "line", "circle", "polyline", "br", "img", "input"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in ("line", "circle", "polyline"):
            return
        assert self.stack and self.stack[-1] == tag, (tag, self.stack[-5:])
        self.stack.pop()


def snapshot(root):
    return {p: p.stat().st_mtime_ns for p in root.rglob("*") if p.is_file()}


def test_builds_from_fixture(tmp_path):
    kw = fixture(tmp_path)
    before = snapshot(tmp_path / "state")
    out, d = dashboard.build(out=tmp_path / "reports" / "dashboard.html", **kw)
    assert snapshot(tmp_path / "state") == before          # read-only on state
    page = out.read_text(encoding="utf-8")
    p = _Check()
    p.feed(page)
    assert not p.stack and {"svg", "table", "script", "style"} <= p.tags
    assert "http://" not in page and "https://" not in page   # no network
    assert "prefers-color-scheme:dark" in page and 'name="viewport"' in page

    runners = {r["name"]: r for r in d["runners"]}
    assert set(runners) == {"paper", "stack"}
    s = runners["stack"]
    assert s["margin_use"] == 0.406 and s["funding_paid"] == -7.63 and s["last_fill"]["coins"] == ["HYPE"]
    assert s["peak"] == pytest.approx(10074.65) and s["drawdown"] == pytest.approx(1 - 10064.55 / 10074.65)
    assert runners["paper"]["max_dd"] == pytest.approx(0.005)
    assert "runner stack_n: no last_run.json" in d["missing"]

    books = {b["name"]: b for b in d["books"]}
    assert books["hl_core"]["verdict_due"] == "2027-01-28" and len(books["hl_core"]["curve"]) == 3
    assert books["binance_carry"]["verdict_weeks"] == 52
    assert books["weekend_fade"]["group"] == "builder" and books["weekend_fade"]["verdict_due"] == "2027-05-06"

    assert d["estate"]["rules"][0]["verdict_due"] == "2027-05-10"
    assert [c["cluster"] for c in d["clusters"]] == [237, 231]
    assert d["clusters"][0]["verdict"] == "None passes." and d["clusters"][0]["tag"] == "fail"
    assert d["registry"]["total"] > 0 and "funded" in d["registry"]["by_status"]
    assert any("forward ledger" in m for m in d["missing"])
    assert "bayes_band" in page and "2027-05-10" in page


def test_health_line_matches_hl_status(tmp_path):
    kw = fixture(tmp_path)
    d = dashboard.collect(**kw)
    from apex.hl_status import check
    assert d["health"]["bad"] == check(shadow=kw["shadow"], exec_dir=kw["exec_dir"], tape=kw["tape"], ledger=kw["ledger"], commit_gb=30.0)[1]
    page = dashboard.render(d)
    assert ("All healthy." in page) == (not d["health"]["bad"])


def test_empty_state_still_builds(tmp_path):
    out, d = dashboard.build(out=tmp_path / "d.html", shadow=tmp_path / "a", exec_dir=tmp_path / "b", tape=tmp_path / "c", ledger=tmp_path / "e", docs=tmp_path / "f.md", commit_gb=30.0)
    page = out.read_text(encoding="utf-8")
    assert "Needs attention" in page and "Not found" in page
    assert d["runners"] == [] and d["books"] == []
