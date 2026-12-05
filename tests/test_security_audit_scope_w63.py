"""W63 E3: the security audit's XSS and unsafe-call checks cover what the app actually serves and runs.

Each planted finding below sits outside the old scope (static/v2 only; apex/app + apex/desk only), so these tests fail on the old audit:
- the classic page (apex/app/static/app.js, served at /?classic=1) is held to the XSS rules;
- an HTML sink that writes a raw property read without esc() is a finding unless it is reviewed, with a reason, in REVIEWED_HTML_SINKS;
- eval/shell=True/pickle in apex/live, apex/ops, apex/carry_exec and scripts/ are findings.
The real tree still passes 7/7.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apex import security_audit as sa
from tests.test_cybersecurity_audit import REPO_ROOT, _make_clean_repo


def _ids(report: dict) -> list:
    return [f["check_id"] for f in report["findings"]]


def test_classic_static_page_is_scanned_for_unsafe_js(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "app.js").write_text("function bad(s) { return eval(s); }\n", encoding="utf-8")
    (tmp_path / "apex" / "app" / "static" / "index.html").write_text(
        '<!doctype html><html><body><button onclick="go()">x</button><script>alert(1)</script></body></html>\n', encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    files = {(f["check_id"], f["file"]) for f in report["findings"]}
    assert ("static_v2_xss.unsafe_js_sink", "apex/app/static/app.js") in files
    assert ("static_v2_xss.inline_event_handler", "apex/app/static/index.html") in files
    assert ("static_v2_xss.inline_script", "apex/app/static/index.html") in files


@pytest.mark.parametrize("line", [
    "el.innerHTML = `<b>${data.name}</b>`;",
    "el.innerHTML += `<i>${row.coin}</i>`;",
    "el.innerHTML = data.html;",
    "el.outerHTML = '<span>' + x.label + '</span>';",
    "host.insertAdjacentHTML(\"afterend\", `<p>${msg.text || \"\"}</p>`);",
])
def test_raw_property_read_into_an_html_sink_is_a_finding(tmp_path: Path, line: str) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "app.js").write_text(line + "\n", encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert _ids(report).count("static_v2_xss.unescaped_html_sink") == 1


@pytest.mark.parametrize("line", [
    "el.innerHTML = `<b>${esc(data.name)}</b>`;",
    "el.innerHTML = `<b>${money(row.usd)}</b> ${when(row.t)}`;",
    "el.innerHTML = '<div class=\"empty\">No data yet.</div>';",
    "el.innerHTML = \"\";",
    "if (a.innerHTML !== b) a.textContent = b;",
    "// el.innerHTML = data.html;  (a comment is not a sink)",
    "el.textContent = data.name;",
])
def test_escaped_helper_and_literal_sinks_pass(tmp_path: Path, line: str) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "v2" / "chart.js").write_text(line + "\n", encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert "static_v2_xss.unescaped_html_sink" not in _ids(report), report["findings"]


def test_reviewed_sink_needs_a_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "v2" / "chart.js").write_text("el.innerHTML = res.html;\n", encoding="utf-8")
    key = ("apex/app/static/v2/chart.js", "res.html")
    monkeypatch.setitem(sa.REVIEWED_HTML_SINKS, key, (1, "renderer escapes every field itself"))
    assert "static_v2_xss.unescaped_html_sink" not in _ids(sa.run_audit(tmp_path))
    monkeypatch.setitem(sa.REVIEWED_HTML_SINKS, key, (1, "   "))        # a blank reason is not a review
    assert "static_v2_xss.unescaped_html_sink" in _ids(sa.run_audit(tmp_path))


def test_every_reviewed_sink_has_a_real_reason() -> None:
    assert sa.REVIEWED_HTML_SINKS
    for (rel, expr), (count, reason) in sa.REVIEWED_HTML_SINKS.items():
        assert rel.startswith("apex/app/static/") and rel.endswith((".js", ".mjs")), rel   # only scripts are sink-scanned
        assert (REPO_ROOT / rel).is_file(), rel                    # an entry for a deleted file is stale (the audit skips absent files)
        assert sa.RAW_PROPERTY_READ_RE.match(expr), expr
        assert type(count) is int and count >= 1, (rel, expr)
        assert isinstance(reason, str) and len(reason.strip()) >= 40, (rel, expr)


# W64: each review is pinned to how many sinks in that file read the expression; more or fewer is a finding.
V2_APP = "apex/app/static/v2/app.js"


def _copy_real_v2_app(tmp_path: Path) -> Path:
    _make_clean_repo(tmp_path)
    dst = tmp_path / V2_APP
    dst.write_bytes((REPO_ROOT / V2_APP).read_bytes())
    return dst


def test_temp_copy_of_a_reviewed_file_passes_as_is(tmp_path: Path) -> None:
    _copy_real_v2_app(tmp_path)
    report = sa.run_audit(tmp_path)
    assert not [f for f in report["findings"] if f["check_id"].startswith("static_v2_xss")], report["findings"]


@pytest.mark.parametrize("sink", ["host.innerHTML = res.html;", "el.innerHTML = `<p>${d.effect}</p>`;"])
def test_a_second_identical_sink_in_a_reviewed_file_fails(tmp_path: Path, sink: str) -> None:
    dst = _copy_real_v2_app(tmp_path)
    with dst.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\nfunction later(host, el, res, d) {\n  " + sink + "\n}\n")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    hits = [f for f in report["findings"] if f["check_id"] == "static_v2_xss.reviewed_sink_count_exceeded"]
    assert len(hits) == 1 and hits[0]["file"] == V2_APP and hits[0]["severity"] == "CRITICAL"
    expr = "res.html" if "res.html" in sink else "d.effect"
    assert V2_APP in hits[0]["message"] and repr(expr) in hits[0]["message"]
    assert hits[0]["line"] == len(dst.read_text(encoding="utf-8").splitlines()) - 1   # the added sink's line
    assert "static_v2_xss.unescaped_html_sink" not in _ids(report)


def test_real_tree_sink_counts_equal_the_pins_exactly() -> None:
    # The audit flags fewer-than-pinned only while the file still has the expression; this pins the zero case on the real tree.
    for (rel, expr), (count, _) in sorted(sa.REVIEWED_HTML_SINKS.items()):
        lines = (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
        live = [ln for ln in lines if not ln.lstrip().startswith(("//", "*"))]
        assert sum(expr in sa._raw_html_sink_reads(ln) for ln in live) == count, (rel, expr, count)


def test_fewer_sinks_than_pinned_is_a_stale_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "v2" / "chart.js").write_text("el.innerHTML = res.html;\n", encoding="utf-8")
    key = ("apex/app/static/v2/chart.js", "res.html")
    monkeypatch.setitem(sa.REVIEWED_HTML_SINKS, key, (2, "renderer escapes every field itself"))
    report = sa.run_audit(tmp_path)
    stale = [f for f in report["findings"] if f["check_id"] == "static_v2_xss.reviewed_sink_stale"]
    assert report["ok"] is False and len(stale) == 1 and stale[0]["file"] == key[0] and "'res.html'" in stale[0]["message"]
    monkeypatch.setitem(sa.REVIEWED_HTML_SINKS, key, (1, "renderer escapes every field itself"))
    assert not [f for f in sa.run_audit(tmp_path)["findings"] if f["check_id"].startswith("static_v2_xss")]


@pytest.mark.parametrize("count", [0, -1, True, "1", 1.0, None])
def test_a_malformed_count_is_not_a_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "v2" / "chart.js").write_text("el.innerHTML = res.html;\n", encoding="utf-8")
    monkeypatch.setitem(sa.REVIEWED_HTML_SINKS, ("apex/app/static/v2/chart.js", "res.html"), (count, "renderer escapes every field itself"))
    assert "static_v2_xss.unescaped_html_sink" in _ids(sa.run_audit(tmp_path))


def test_commented_out_sinks_do_not_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "apex" / "app" / "static" / "v2" / "chart.js").write_text(
        "el.innerHTML = res.html;\n// el.innerHTML = res.html;\n", encoding="utf-8")
    monkeypatch.setitem(sa.REVIEWED_HTML_SINKS, ("apex/app/static/v2/chart.js", "res.html"), (1, "renderer escapes every field itself"))
    assert not [f for f in sa.run_audit(tmp_path)["findings"] if f["check_id"].startswith("static_v2_xss")]


def test_count_findings_are_deterministic(tmp_path: Path) -> None:
    dst = _copy_real_v2_app(tmp_path)
    with dst.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\nhost.innerHTML = res.html;\nel.innerHTML = d.effect;\n")
    a, b = sa.run_audit(tmp_path)["findings"], sa.run_audit(tmp_path)["findings"]
    assert a == b and [f["snippet"] for f in a if f["check_id"].endswith("count_exceeded")] == ["d.effect", "res.html"]


@pytest.mark.parametrize("rel", ["apex/live/bad_live.py", "apex/ops/bad_ops.py", "apex/carry_exec/bad_carry.py", "scripts/bad_script.py"])
def test_unsafe_calls_are_found_in_live_ops_carry_and_scripts(tmp_path: Path, rel: str) -> None:
    _make_clean_repo(tmp_path)
    p = tmp_path / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("import os, pickle, subprocess\n"
                 "def f(x):\n"
                 "    eval(x)\n"
                 "    subprocess.run(x, shell=True)\n"
                 "    os.system(x)\n"
                 "    return pickle.loads(x)\n", encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    got = {f["check_id"] for f in report["findings"] if f["file"] == rel}
    assert got == {"unsafe_python_calls.eval", "unsafe_python_calls.subprocess_shell_true", "unsafe_python_calls.os_shell",
                   "unsafe_python_calls.pickle_deserialization"}


def test_research_packages_stay_out_of_the_unsafe_call_scope() -> None:
    assert set(sa.UNSAFE_CALL_DIRS) == {"apex/app", "apex/desk", "apex/live", "apex/ops", "apex/carry_exec", "scripts"}


def test_real_tree_still_passes_seven_of_seven_with_the_wider_scope() -> None:
    report = sa.run_audit(REPO_ROOT)
    assert report["ok"] is True, report["critical_violations"]
    assert all(c["passed"] for c in report["checks"].values()) and len(report["checks"]) == 7
    v2_only = len([p for p in (REPO_ROOT / "apex/app/static/v2").rglob("*") if p.suffix in {".html", ".htm", ".js", ".mjs"}])
    assert report["checks"]["static_v2_xss"]["files_scanned"] > v2_only          # the classic page is in scope
    old_scope = sum(1 for d in ("apex/app", "apex/desk") for _ in (REPO_ROOT / d).rglob("*.py"))
    assert report["checks"]["unsafe_python_calls"]["files_scanned"] > old_scope


def test_docstring_states_the_real_scope() -> None:
    doc = sa.__doc__ or ""
    for must in ("apex/app/static/", "/?classic=1", "apex/live", "scripts", "REVIEWED_HTML_SINKS", "heuristic"):
        assert must in doc, must


def test_file_deleted_between_listing_and_read_is_skipped(monkeypatch):
    # a file that vanishes mid-scan (temp file, editor swap) must not crash a required gate (#617 review)
    import apex.security_audit as sa
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    real = sa._read_text_safe
    hit = []

    def flaky(path):
        if not hit and Path(path).suffix == ".js":
            hit.append(path)
            raise FileNotFoundError(path)
        return real(path)

    monkeypatch.setattr(sa, "_read_text_safe", flaky)
    rep = sa.run_audit(root)
    assert hit
    assert rep is not None
