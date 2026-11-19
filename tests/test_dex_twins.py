import gzip

import pandas as pd

from apex import dex_twins as DT
from apex import twin_tape as T


def test_cross_pairs_are_one_name_on_two_dexes_with_xyz_first():
    p = DT.cross_pairs(["xyz:NVDA", "io:NVDA", "para:NVDA", "xyz:SKHX", "xyz:SKHY", "BTC", "io:AAPL"])
    assert ("xyz:NVDA", "io:NVDA") in p and ("xyz:NVDA", "para:NVDA") in p and len(p) == 3
    assert all(a.split(":")[0] != b.split(":")[0] for a, b in p)


def test_convert_writes_the_tape_layout_by_exchange_hour(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "2026-11-19").mkdir(parents=True)
    t0 = int(pd.Timestamp("2026-11-19 10:59:59").value // 1_000_000)
    bbo = pd.DataFrame({"recv_ms": [t0, t0 + 2000, t0 + 3000], "mono_us": 0, "exch_ms": [t0, t0 + 2000, t0 + 3000], "event_ms": "",
                        "coin": ["io:NVDA", "io:NVDA", "BTC"], "bid": 1.0, "bid_sz": 1, "ask": 1.1, "ask_sz": 1, "seq": ""})
    tr = pd.DataFrame({"recv_ms": [t0, t0], "mono_us": 0, "exch_ms": [t0, t0], "event_ms": "", "coin": "io:NVDA", "side": "B", "px": 1.0,
                       "sz": 1, "tid": [5, 5]})
    for kind, df in (("bbo", bbo), ("trades", tr)):
        with gzip.open(src / "2026-11-19" / f"{kind}-18.csv.gz", "wt") as f:
            df.to_csv(f, index=False)
    n = DT.convert(["io:NVDA"], src, dst)
    assert n == {"bbo": 2, "trades": 1}
    a = pd.read_csv(dst / "bbo" / "2026-11-19" / "10.csv.gz")
    b = pd.read_csv(dst / "bbo" / "2026-11-19" / "11.csv.gz")
    assert list(a.columns) == ["time", "coin", "bid", "bid_sz", "ask", "ask_sz"] and len(a) == len(b) == 1


def test_run_restores_twin_tapes_pairs_and_rules(tmp_path, monkeypatch):
    saved = (T.PAIRS, T.COINS, dict(T.RULES))
    monkeypatch.setattr(DT, "REPORT", tmp_path / "r.json")
    monkeypatch.setattr(T, "evaluate", lambda *a, **k: {"rules": {}, "start": "", "end": ""})
    monkeypatch.setattr(T, "tape_start", lambda root: pd.Timestamp("2026-11-20"))
    monkeypatch.chdir(tmp_path)
    DT.run(tmp_path / "s", tmp_path / "d", tmp_path / "c")
    assert (T.PAIRS, T.COINS, dict(T.RULES)) == saved
