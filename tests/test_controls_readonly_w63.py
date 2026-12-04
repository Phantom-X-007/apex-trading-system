"""W63 E7 / E8 (server part).

E7: GET /api/controls ran controls.jobs_state(), which rewrote job metadata files (a GET with side effects, reachable by any team link)
and handed every link each job's log path and process id. Now the read path writes nothing, and a non-owner sees only whether and when a
job ran and its exit code; the write-down happens on the owner's job.run POST (controls.reap_job_files).
E8: the owner's link cookie lived a year, and the web-app manifest's start_url carried the owner's token. Now the owner's cookie is
OWNER_COOKIE_MAX_AGE_S, renewed on each owner page load, and the manifest never carries a token.
"""
from __future__ import annotations

import json
import re

import pytest

from apex.app import controls as C
from apex.app import server as S
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

JOB = "tests_all"
REMOTE = {"X-Forwarded-Proto": "https"}          # the phone path (Secure cookie, page rendered in place)


@pytest.fixture()
def jobs(tmp_path, monkeypatch):
    d = tmp_path / "jobs"
    d.mkdir()
    files = []
    for stamp, pid in (("20261117T010000", 999991), ("20261119T010000", 999993)):
        p = d / f"{stamp}-{JOB}.json"
        p.write_text(json.dumps({"job": JOB, "status": "running", "pid": pid, "started": "2026-11-19T01:00:00Z",
                                 "log": f"state/app/jobs/{stamp}-{JOB}.log"}), encoding="utf-8")
        files.append(p)
    monkeypatch.setattr(C, "JOBS_DIR", d)
    monkeypatch.setattr(C, "_RUNNING", {})
    monkeypatch.setattr(C, "_REAPED_JOB_FILES", set())
    monkeypatch.setattr(C, "_alive", lambda pid: False)
    return files


def _snapshot(files):
    return [(p.read_bytes(), p.stat().st_mtime_ns) for p in files]


def _last(catalog: dict) -> dict:
    return next(j for j in catalog["jobs"] if j["id"] == JOB)["last"]


# ------------------------------------------------------------------------------------------------ E7
def test_the_catalog_read_path_writes_nothing(jobs, monkeypatch):
    cleared = []
    monkeypatch.setattr(C, "_invalidate_a2_cache", lambda: cleared.append(1))
    before = _snapshot(jobs)
    for role in ("owner", "viewer"):
        cat = C.catalog(role=role)
        assert _last(cat)["status"] == "done"                 # a finished job still reads as done...
    C.jobs_state()
    assert _snapshot(jobs) == before and not cleared          # ...without a file written or a cache cleared


def test_job_paths_and_pids_are_the_owners_only(jobs):
    owner, viewer, default = _last(C.catalog(role="owner")), _last(C.catalog(role="viewer")), _last(C.catalog())
    assert owner["log"].endswith(".log") and owner["pid"] == 999993
    for last in (viewer, default):                            # an unknown caller gets the viewer projection
        assert set(last) <= set(C.JOB_LAST_VIEWER_KEYS) and "log" not in last and "pid" not in last
        assert last["status"] == "done" and last["started"] == "2026-11-19T01:00:00Z"


def test_reap_job_files_is_the_write_path(jobs):
    C.reap_job_files()
    assert all(json.loads(p.read_text(encoding="utf-8"))["status"] == "done" for p in jobs)


def test_http_get_controls_is_read_only_and_masks_job_detail_for_a_team_link(server, phones, jobs):
    _, _, vtok = phones
    before = _snapshot(jobs)
    code, out, _ = _req(server, "/api/controls", headers={"X-APEX-Token": vtok})
    assert code == 200
    body = out.decode("utf-8")
    assert "999993" not in body and ".log" not in body and "state/app/jobs" not in body
    assert _last(json.loads(out))["status"] == "done"
    code, out, _ = _req(server, "/api/controls", headers={"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"})
    assert code == 200 and ".log" not in out.decode("utf-8")  # the owner's investor preview gets the team projection too
    code, out, _ = _req(server, "/api/controls", headers={"X-APEX-Token": TOKEN})
    assert code == 200 and _last(json.loads(out))["log"].endswith(".log") and _last(json.loads(out))["pid"] == 999993
    assert _snapshot(jobs) == before


def test_for_viewer_drops_job_detail_even_from_an_owner_shaped_answer():
    owner_shaped = {"actions": [], "jobs": [{"id": JOB, "last": {"status": "done", "code": 0, "log": "state/app/jobs/x.log", "pid": 7,
                                                                 "started": "t"}},
                                          {"id": "y", "last": None}, {"id": "z", "last": {"log": "only"}}]}
    out = S.for_viewer("/api/controls", owner_shaped)
    assert out["jobs"][0]["last"] == {"status": "done", "code": 0, "started": "t"}
    assert out["jobs"][1]["last"] is None and out["jobs"][2]["last"] is None
    assert owner_shaped["jobs"][0]["last"]["pid"] == 7        # the cached owner answer is not changed


# ------------------------------------------------------------------------------------------------ E8
def _max_age(cookie: str) -> int:
    m = re.search(r"Max-Age=(\d+)", cookie)
    assert m, cookie
    return int(m.group(1))


def test_owner_cookie_is_short_and_documented():
    assert S.OWNER_COOKIE_MAX_AGE_S <= 30 * 24 * 3600 < S.OWNER_COOKIE_REMOTE_MAX_AGE_S < S.TEAM_COOKIE_MAX_AGE_S


def test_owner_link_sets_the_short_cookie_and_a_team_link_keeps_a_year(server, phones):
    _, _, vtok = phones
    for hdrs, age in (({}, S.OWNER_COOKIE_MAX_AGE_S), (REMOTE, S.OWNER_COOKIE_REMOTE_MAX_AGE_S)):
        code, _, h = _req(server, f"/v2/?t={TOKEN}", headers=hdrs)
        assert code in (200, 303) and _max_age(h["Set-Cookie"]) == age
        code, _, h = _req(server, f"/v2/?t={vtok}", headers=hdrs)
        assert code in (200, 303) and _max_age(h["Set-Cookie"]) == S.TEAM_COOKIE_MAX_AGE_S
    code, _, h = _req(server, f"/v2/?t={TOKEN}", headers=REMOTE)
    assert "Secure" in h["Set-Cookie"] and "HttpOnly" in h["Set-Cookie"] and "SameSite=Lax" in h["Set-Cookie"]


def test_an_owner_page_load_renews_the_owner_cookie_and_nothing_else_does(server, phones):
    _, _, vtok = phones
    for path in ("/", "/v2/"):
        code, _, h = _req(server, path, headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
        assert code == 200 and h["Set-Cookie"].startswith(f"{S.COOKIE}={TOKEN};")
        assert _max_age(h["Set-Cookie"]) == S.OWNER_COOKIE_MAX_AGE_S and "SameSite=Strict" in h["Set-Cookie"]
        code, _, h = _req(server, path, headers={"Cookie": f"{S.COOKIE}={TOKEN}", **REMOTE})
        assert code == 200 and "Secure" in h["Set-Cookie"] and _max_age(h["Set-Cookie"]) == S.OWNER_COOKIE_REMOTE_MAX_AGE_S
        code, _, h = _req(server, path, headers={"Cookie": f"{S.COOKIE}={vtok}"})
        assert code == 200 and h.get("Set-Cookie") is None        # a team link's cookie is never extended or replaced here
        code, _, h = _req(server, path, headers={"X-APEX-Token": TOKEN})
        assert code == 200 and h.get("Set-Cookie") is None        # no cookie, nothing to renew


def test_an_owner_link_downgraded_by_the_edge_never_gets_the_year_long_team_cookie(server):
    # the cookie holds the OWNER token whatever page the edge header makes it render (W63 review of the #620/#622 merge)
    for hdrs in ({"X-APEX-View-As": "viewer"}, {"X-APEX-View-As": "viewer", **REMOTE}):
        code, _, h = _req(server, f"/v2/?t={TOKEN}", headers=hdrs)
        assert code in (200, 303) and _max_age(h["Set-Cookie"]) < S.TEAM_COOKIE_MAX_AGE_S


def test_the_owner_preview_page_load_also_renews_the_owner_cookie(server):
    code, _, h = _req(server, "/v2/?preview=investor", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    assert code == 200 and _max_age(h["Set-Cookie"]) == S.OWNER_COOKIE_MAX_AGE_S


@pytest.mark.parametrize("q", ["", "?start=v2", "?start=classic"])
def test_the_manifest_never_carries_a_token(server, phones, q):
    _, _, vtok = phones
    for tok in (TOKEN, vtok):
        for hdrs in ({}, REMOTE):
            code, out, _ = _req(server, f"/manifest.webmanifest{q}", headers={"Cookie": f"{S.COOKIE}={tok}", **hdrs})
            man = json.loads(out)
            assert code == 200 and man["start_url"] in ("/", "/v2/")
            assert tok not in out.decode("utf-8") and "t=" not in man["start_url"]
