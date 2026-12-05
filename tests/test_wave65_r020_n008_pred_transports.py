"""W65 R-020 fix 3 + N-008 (Lane B) on apex/live/deribit_mt5_pred_transports.py.

R-020: `_is_link` read the Windows-only `stat.IO_REPARSE_TAG_MOUNT_POINT` bare; on the Linux servers (python:3.13-slim) that raised
AttributeError on every existing non-symlink path, crashing the Polymarket index / MT5 inbox-outbox file accesses. Now the constant is
read with getattr and the Windows value 0xA0000003 as fallback; symlinks and junctions are still refused (fail closed).
N-008: apex/latency_bench.py mints a counsel record with a per-run entity token (pin never on KNOWN_FIXTURE_COUNSEL_PINS) and
counsel "Bench fixture (not a legal opinion)"; the live loader accepted it. A record whose counsel or entity text contains the phrase
"not a legal opinion" (casefold) is now COUNSEL_RECORD_FIXTURE_REFUSED, as is a record anywhere under the repository checkout.
Review fix: the first version refused any "bench" / "fixture" substring, which refused real firms (Benchmark Legal LLP, Bench &
Partners, Workbench Law Pte Ltd, Fixtures & Fittings Holdings Ltd); those load now. Everything runs on fakes and temp files: no socket,
no key.
"""
from __future__ import annotations

import json
import stat as real_stat
import types
from datetime import date
from pathlib import Path

import pytest

from apex import latency_bench as LB
from apex.live import deribit_mt5_pred_transports as T

TODAY = date(2027, 1, 15)


def linux_stat():
    """The stat module as Linux has it: no IO_REPARSE_TAG_MOUNT_POINT."""
    ns = types.SimpleNamespace(**{k: getattr(real_stat, k) for k in dir(real_stat) if not k.startswith("_")})
    ns.__dict__.pop("IO_REPARSE_TAG_MOUNT_POINT", None)   # Linux's stat never had it: `del` raised there (W65 #637)
    return ns


# ===================================================================================================== R-020: Linux stat module
def test_r020_is_link_does_not_crash_without_the_windows_constant(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "stat", linux_stat())
    f = tmp_path / "index.json"
    f.write_text("{}", encoding="utf-8")
    assert T._is_link(f) is False and T._is_link(tmp_path) is False       # old code: AttributeError
    assert T._read_json_file(f) == {}                                      # the Polymarket index / MT5 file read path
    assert T._read_json_file(tmp_path / "missing.json") is T._MISSING


def _fake_os(mode, tag):
    st = types.SimpleNamespace(st_mode=mode, st_reparse_tag=tag)
    return types.SimpleNamespace(lstat=lambda p: st)


@pytest.mark.parametrize("mode,tag,link", [(real_stat.S_IFDIR, 0xA0000003, True),          # a junction: still refused
                                           (real_stat.S_IFLNK | 0o777, 0, True),           # a symlink: still refused
                                           (real_stat.S_IFREG, 0, False)])
def test_r020_link_check_stays_fail_closed_without_the_constant(monkeypatch, mode, tag, link):
    monkeypatch.setattr(T, "stat", linux_stat())
    monkeypatch.setattr(T, "os", _fake_os(mode, tag))
    assert T._is_link(Path("x")) is link
    if link:
        with pytest.raises(T.TransportError) as e:
            T._refuse_link(Path("x"))
        assert "SYMLINK_REFUSED" in str(e.value)


def test_r020_fallback_value_is_the_windows_mount_point_tag():
    assert T._mount_point_tag() == getattr(real_stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003) == 0xA0000003


# ===================================================================================================== N-008: bench / fixture text
def _write(tmp_path, venue, **over):
    rec = {"schema": T.COUNSEL_RECORD_SCHEMA, "venue": venue, "entity": "APEX Holdings Pte Ltd", "jurisdiction": "SG",
           "counsel": "Example Counsel LLP", "opinion_date": "2026-07-01", "expiry_date": "2027-07-01", "eligible": True}
    rec.update(over)
    rec["record_sha256"] = T.counsel_record_sha256(rec)
    p = tmp_path / f"{venue}-{abs(hash(json.dumps(over, sort_keys=True)))}.json"
    p.write_text(json.dumps(rec), encoding="utf-8")
    path_env, pin_env = T.counsel_record_env(venue)
    return {path_env: str(p), pin_env: rec["record_sha256"]}


@pytest.mark.parametrize("venue", ["polymarket", "kalshi"])
def test_n008_probe_latency_bench_record_is_refused_by_the_live_loader(tmp_path, venue):
    env = LB._pred_counsel_env(tmp_path, venue)                            # Phantom's own helper, unedited
    with pytest.raises(T.TransportBlocked) as e:
        T.load_counsel_record(venue, env, TODAY)                           # old code: returned the bench record
    assert e.value.reason == "COUNSEL_RECORD_FIXTURE_REFUSED"


@pytest.mark.parametrize("field,text", [("counsel", "Bench fixture (not a legal opinion)"),
                                        ("entity", "APEX bench entity 1a2b (NOT A LEGAL OPINION)"),
                                        ("counsel", "Test Counsel LLP (Not a Legal Opinion)"),
                                        ("entity", "minted record, not a legal opinion, test only")])
def test_n008_not_a_legal_opinion_text_in_counsel_or_entity_is_refused(tmp_path, field, text):
    env = _write(tmp_path, "polymarket", **{field: text})
    with pytest.raises(T.TransportBlocked) as e:
        T.load_counsel_record("polymarket", env, TODAY)
    assert e.value.reason == "COUNSEL_RECORD_FIXTURE_REFUSED"


def test_n008_bench_fixture_counsel_is_refused(tmp_path):
    env = _write(tmp_path, "kalshi", counsel="Bench fixture (not a legal opinion)")
    with pytest.raises(T.TransportBlocked) as e:
        T.load_counsel_record("kalshi", env, TODAY)
    assert e.value.reason == "COUNSEL_RECORD_FIXTURE_REFUSED"


@pytest.mark.parametrize("field,text", [("counsel", "Benchmark Legal LLP"), ("counsel", "Bench & Partners"),
                                        ("counsel", "Workbench Law Pte Ltd"), ("entity", "Fixtures & Fittings Holdings Ltd"),
                                        ("entity", "Acme BENCHmark Fund")])
def test_n008_real_firm_names_with_bench_or_fixture_load(tmp_path, field, text):
    env = _write(tmp_path, "polymarket", **{field: text})
    assert T.load_counsel_record("polymarket", env, TODAY)[field] == text


def test_n008_benchmark_legal_llp_loads(tmp_path):
    env = _write(tmp_path, "kalshi", counsel="Benchmark Legal LLP")
    assert T.load_counsel_record("kalshi", env, TODAY)["counsel"] == "Benchmark Legal LLP"


def test_n008_repo_root_is_this_checkout():
    assert T._REPO_ROOT == Path(T.__file__).resolve().parents[2]
    for rel in ("tests/x.json", "state/counsel/polymarket.json", "docs/counsel.json", "apex/live/x.json", "x.json"):
        assert T._under_repo_checkout(T._REPO_ROOT / rel) is True, rel
    assert T._under_repo_checkout(T._REPO_ROOT) is True
    assert T._under_repo_checkout(T._REPO_ROOT.parent / (T._REPO_ROOT.name + "-owner") / "counsel.json") is False


@pytest.mark.parametrize("rel", ["state/counsel", "docs", "."])
def test_n008_record_anywhere_under_the_checkout_is_refused_before_it_is_read(tmp_path, monkeypatch, rel):
    repo = tmp_path / "repo"
    env = _write(tmp_path, "polymarket")                                   # a loadable record...
    path_env, _pin_env = T.counsel_record_env("polymarket")
    inside = repo / rel / "polymarket.json"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(Path(env[path_env]).read_bytes())
    assert T.load_counsel_record("polymarket", env, TODAY)                  # ...that loads from outside the checkout
    monkeypatch.setattr(T, "_REPO_ROOT", repo.resolve())
    with pytest.raises(T.TransportBlocked) as e:
        T.load_counsel_record("polymarket", {**env, path_env: str(inside)}, TODAY)
    assert e.value.reason == "COUNSEL_RECORD_FIXTURE_REFUSED"


@pytest.mark.parametrize("venue", ["polymarket", "kalshi"])
def test_n008_a_real_looking_record_still_loads(tmp_path, venue):
    env = _write(tmp_path, venue)
    assert T.load_counsel_record(venue, env, TODAY)["entity"] == "APEX Holdings Pte Ltd"
