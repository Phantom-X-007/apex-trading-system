"""A market the book wants but the recorder does not hold cannot be costed, and nothing else would notice."""
import gzip
import json
import os

import pandas as pd

from apex import hl_status as hs

NOW = pd.Timestamp("2026-11-06 12:30:00")


def _rig(tmp_path, taped, age_h=10.0, hour="11"):
    shadow, tape = tmp_path / "shadow", tmp_path / "tape"
    shadow.mkdir()
    p = shadow / "hl_core_targets.json"
    p.write_text(json.dumps({"binance_sleeve_perps": {"BTC": 0.1, "APT": 0.1}}), encoding="utf-8")
    t = (NOW - pd.Timedelta(hours=age_h)).timestamp()
    os.utime(p, (t, t))
    f = tape / "book/2026-11-06" / f"{hour}.csv.gz"
    f.parent.mkdir(parents=True)
    with gzip.open(f, "wt", encoding="utf-8") as g:
        g.write("time,coin,side,level,px,sz,n\n" + "".join(f"1,{c},B,0,1,1,1\n" for c in taped))
    return shadow, tape


def test_a_wanted_market_off_the_tape_is_named(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC", "HYPE", "@107"])
    assert hs.untaped_targets(shadow, tape, NOW) == ["APT"]


def test_the_hedge_legs_count_even_though_targets_list_them_apart(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC", "APT"])
    assert hs.untaped_targets(shadow, tape, NOW) == ["@107", "HYPE"]


def test_all_taped_is_clean(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC", "APT", "HYPE", "@107"])
    assert hs.untaped_targets(shadow, tape, NOW) == []


def test_new_targets_get_time_to_reach_the_tape(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC"], age_h=1.0)
    assert hs.untaped_targets(shadow, tape, NOW) == []


def test_a_missing_hour_is_left_to_the_recorder_check(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC"], hour="09")
    assert hs.untaped_targets(shadow, tape, NOW) == []


def test_a_damaged_tape_file_does_not_stop_the_other_checks(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC"])
    (tape / "book/2026-11-06/11.csv.gz").write_bytes(b"not gzip")
    assert hs.untaped_targets(shadow, tape, NOW) == []


def test_the_health_check_raises_it(tmp_path):
    shadow, tape = _rig(tmp_path, ["BTC", "HYPE", "@107"])
    bad = hs.check(now=NOW, shadow=shadow, exec_dir=tmp_path / "x", tape=tape, commit_gb=30.0)[1]
    assert any("not taping: APT" in x for x in bad)
