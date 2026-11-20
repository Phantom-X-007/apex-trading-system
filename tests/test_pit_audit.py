"""Point-in-time audit (apex/pit_audit.py): static facts from synthetic source, the verdict rules, the runtime frame check, and that every named loader is still found."""
from __future__ import annotations

import pandas as pd
import pytest

from apex import pit_audit as A


def spec(**kw):
    return A.Loader("x", "f.py", "load", **kw)


def rep(src, **kw):
    return A.verdict_of(spec(**kw), A.facts_of(src, "load"))


def test_ffill_unbounded_is_risk():
    r = rep("def load(df):\n    return df.ffill()\n")
    assert r.verdict == A.RISK and r.facts.ffill_unbounded == 1


def test_ffill_with_limit_is_still_risk_but_counted_as_limited():
    r = rep("def load(df):\n    return df.ffill(limit=3)\n")
    assert r.verdict == A.RISK and r.facts.ffill_limited == 1 and r.facts.ffill_unbounded == 0


def test_fillna_method_ffill_detected():
    assert A.facts_of("def load(df):\n    return df.fillna(method='ffill')\n", "load").ffill_unbounded == 1


def test_look_ahead_shift_is_risk_and_lag_is_not():
    assert rep("def load(df, n):\n    return df.shift(-n)\n").verdict == A.RISK
    assert rep("def load(df):\n    return df.shift(-1)\n").facts.look_ahead == 1
    ok = rep("def load(df):\n    df['released'] = 1\n    return df.shift(1)\n")
    assert ok.verdict == A.OK and ok.facts.lag == 1


def test_recorded_time_and_nothing_else_is_ok():
    r = rep("def load(rows):\n    return [{'released': r['t']} for r in rows]\n")
    assert r.verdict == A.OK


def test_no_evidence_is_unknown_not_ok():
    r = rep("def load(df):\n    return df * 2\n")
    assert r.verdict == A.UNKNOWN


def test_missing_function_is_unknown():
    r = A.verdict_of(spec(), A.facts_of("def other():\n    pass\n", "load"))
    assert r.verdict == A.UNKNOWN and "not found" in r.reasons[0]


def test_syntax_error_is_unknown():
    assert A.facts_of("def load(:\n", "load").found is False


def test_docstring_revision_admission_is_risk():
    r = rep('def load(rows):\n    """The schedule as published today."""\n    return [r["released"] for r in rows]\n')
    assert r.verdict == A.RISK


def test_declared_revision_and_late_stamp_are_risk_with_reason():
    r = rep("def load(rows):\n    return rows['released']\n", revised="module says restated", stamp="day label", stamp_late=True)
    assert r.verdict == A.RISK and any("module says restated" in x for x in r.reasons) and any("day label" in x for x in r.reasons)


def test_comments_are_not_code():
    assert rep("def load(df):\n    # never ffill() or shift(-1) here\n    return df\n").facts.ffill_unbounded == 0


def test_audit_reads_a_file_and_reports_missing(tmp_path):
    (tmp_path / "a.py").write_text("def load(df):\n    return df.ffill()\n", encoding="utf-8")
    out = A.audit([A.Loader("m", "a.py", "load"), A.Loader("m", "nope.py", "load")], root=tmp_path)
    assert [r.verdict for r in out] == [A.RISK, A.UNKNOWN]


def test_every_real_loader_is_found_and_all_five_areas_covered():
    out = A.audit()
    assert all(r.facts is not None and r.facts.found for r in out), [r.loader for r in out if not (r.facts and r.facts.found)]
    assert {r.area for r in out} == {"macro", "wallet_book", "unlocks", "notices", "funding"}
    assert all(r.verdict in (A.OK, A.RISK, A.UNKNOWN) and r.reasons for r in out)


def test_known_findings_hold():
    by = {r.loader: r.verdict for r in A.audit()}
    assert by["hl_size.py:load_unlocks"] == A.RISK and by["factors.py:load_panel"] == A.RISK
    assert by["data/notices.py:events"] == A.OK


def frame(known, used):
    return pd.DataFrame({"known_at": pd.to_datetime(known), "used_at": pd.to_datetime(used)})


def test_check_frame_ok():
    r = A.check_frame(frame(["2026-01-01 00:00", "2026-01-02 00:00"], ["2026-01-01 01:00", "2026-01-02 00:00"]))
    assert r["verdict"] == A.OK and r["look_ahead"] == 0


def test_check_frame_look_ahead():
    r = A.check_frame(frame(["2026-01-01 10:00"], ["2026-01-01 09:00"]))
    assert r["verdict"] == A.RISK and r["look_ahead"] == 1 and r["worst_lead"] == pd.Timedelta(hours=1)


def test_check_frame_stale_forward_fill_across_a_gap():
    k = ["2026-01-01"] * 6
    u = pd.date_range("2026-01-01", periods=6, freq="D")
    assert A.check_frame(frame(k, u))["verdict"] == A.OK                       # no age limit given: age is reported, not judged
    r = A.check_frame(frame(k, u), max_age=pd.Timedelta(days=2))
    assert r["verdict"] == A.RISK and r["stale"] == 3 and r["max_age"] == pd.Timedelta(days=5)


def test_check_frame_missing_known_at_is_unknown_and_empty_too():
    r = A.check_frame(pd.DataFrame({"known_at": [pd.NaT, pd.Timestamp("2026-01-01")], "used_at": [pd.Timestamp("2026-01-02")] * 2}))
    assert r["verdict"] == A.UNKNOWN and r["unknown"] == 1
    assert A.check_frame(frame([], []))["verdict"] == A.UNKNOWN


def test_check_frame_timezones_are_compared_in_utc():
    df = pd.DataFrame({"known_at": pd.to_datetime(["2026-01-01 12:00"]).tz_localize("UTC"),
                       "used_at": pd.to_datetime(["2026-01-01 08:00"]).tz_localize("America/New_York").tz_convert("UTC")})
    assert A.check_frame(df)["verdict"] == A.OK                                # 13:00 UTC used, known 12:00 UTC


def test_check_frame_needs_its_columns():
    with pytest.raises(KeyError):
        A.check_frame(pd.DataFrame({"a": [1]}))


def test_lines_prints_each_loader_with_reasons():
    out = A.lines(A.audit())
    assert any(x.startswith("RISK") for x in out) and any(x.startswith("          - ") for x in out)
