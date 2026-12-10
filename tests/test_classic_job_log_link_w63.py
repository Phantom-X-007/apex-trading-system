"""W63 follow-up (Pure Lane A, v26.10.2 / apex-shell-v26-10-2): the classic page's Services job list links a job's output only when
/api/controls returned its log path.

Since #622 a non-owner (team link, owner investor preview) gets a job's `last` record without `log` (status/started/ended/code only),
so the classic page built `#/logs/undefined`. The jobs row is evaluated in node from the shipped static/app.js, not a copy.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app import version as V

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
CLASSIC = (STATIC / "app.js").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not installed")


def _jobs_expr() -> str:
    """The `const jobs = c.jobs.map(...)...join("");` statement of pages.services."""
    i = CLASSIC.index("const jobs = c.jobs.map(")
    j = CLASSIC.index('.join("");', i)
    return CLASSIC[i:j + len('.join("");')]


def _render(jobs: list) -> str:
    js = (
        "const esc = (s) => String(s ?? '').replace(/[&<>\"']/g, (ch) => '&#' + ch.charCodeAt(0) + ';');\n"
        "const when = (s) => String(s);\n"
        "const act = () => '<button>Run</button>';\n"
        f"const c = {{ jobs: {json.dumps(jobs)} }};\n"
        + _jobs_expr()
        + "\nconsole.log(JSON.stringify(jobs));\n"
    )
    out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _job(last: dict) -> dict:
    return {"id": "hl_status", "title": "Status check", "desc": "Reads the venue.", "level": "safe", "available": True,
            "running": False, "last": last}


@needs_node
def test_viewer_job_record_without_log_has_no_output_link():
    html = _render([_job({"status": "done", "started": "2026-12-05T00:00:00Z", "ended": "2026-12-05T00:01:00Z", "code": 0})])
    assert "undefined" not in html
    assert "#/logs/" not in html and "see output" not in html
    assert "finished" in html                     # the rest of the last-run line still renders


@needs_node
def test_owner_job_record_with_log_keeps_the_output_link():
    html = _render([_job({"status": "done", "started": "2026-12-05T00:00:00Z", "code": 1, "log": "logs/jobs/hl status.log"})])
    assert '<a href="#/logs/logs%2Fjobs%2Fhl%20status.log">see output</a>' in html
    assert "exit 1" in html


@needs_node
def test_job_without_last_record_renders_no_run_line():
    html = _render([_job(None)])
    assert "see output" not in html and "undefined" not in html


def test_static_version_bumped_in_lockstep():
    assert V.VERSION == "26.10.2" and V.SHELL == "apex-shell-v26-10-2"
    assert f'const SHELL = "{V.SHELL}";' in (STATIC / "sw.js").read_text(encoding="utf-8")
