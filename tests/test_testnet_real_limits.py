"""The testnet copy's drawdown and day-loss limits also on the account's own value (2026-11-18 forensics: the runner's equity read
$500-1,560 above the account, because it adds the paper shadow's P&L since that book began: +$781 at the 02:11 reset by the desk's
reconstruction). The whole-book limits stand; the account's own value now trips them too. Paper and mainnet venues are unchanged.
Stand-in venues only: nothing here reaches a network."""
import json

import pandas as pd
import pytest

from apex.live import fast_watch as fw
from apex.live import hl_core_exec as hx
from apex.live import stack_testnet as tn
from tests import test_stack_exec as X
from tests.test_stack_exec import _no_venue_meta  # noqa: F401

DAY = "2026-11-18"


class Book:
    """A venue whose whole book (fixed) and real account (one value a read) are given."""
    name = "hyperliquid-testnet"

    def __init__(self, real, whole):
        self.real, self.whole, self.reads = list(real), whole, 0

    def limit_equity(self):
        self.reads += 1
        return self.real[min(self.reads - 1, len(self.real) - 1)]

    def account(self):
        return self.whole, {"BTC": 1.0}

    def mids(self):
        return {"HYPE": 50.0}

    def refresh(self):
        pass


class Flat:
    def net_value(self, px):
        return 0.0


def test_the_real_account_trips_its_own_drawdown_while_the_simulated_part_hides_it():
    st = {"peak": 200_000.0, "day": DAY, "day_start": 200_000.0, "real": {"peak": 200_000.0, "day": DAY, "day_start": 200_000.0}}
    v = Book([179_000.0, 179_000.0], whole=200_000.0)                              # the whole book shows no loss at all
    why = hx.confirmed_halt(v, Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.50)
    assert why == "real account drawdown 10.5%" and st["tripped"] == why
    assert hx.confirmed_halt(v, Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.50) == why     # held, as any trip


def test_one_bad_read_of_the_account_is_not_a_trip_and_its_peak_and_day_are_kept_apart():
    st = {}
    v = Book([200_000.0], whole=200_800.0)
    assert hx.confirmed_halt(v, Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.03) is None
    assert st["real"]["peak"] == 200_000.0 and st["peak"] == 200_800.0
    v = Book([150_000.0, 199_000.0], whole=200_800.0)                              # a blip, gone on the second read
    assert hx.confirmed_halt(v, Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.03) is None
    assert not st.get("tripped") and st["real"]["peak"] == 200_000.0


def test_a_venue_without_an_account_of_its_own_is_checked_as_before():
    class Paper(Book):
        limit_equity = None
    st = {"peak": 100.0, "day": DAY, "day_start": 100.0}
    assert hx.confirmed_halt(Paper([95.0], 95.0), Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.10) is None
    assert "real" not in st


def test_the_testnet_venue_states_the_accounts_own_value(tmp_path):
    ex = X.FakeEx()
    v, _ = X.tn_open(tmp_path, ex)
    v.shadow.s["equity"] = 781.0                                                   # the shadow's P&L since it began
    assert v.account()[0] == pytest.approx(10_781.0) and v.limit_equity() == pytest.approx(10_000.0)


def test_the_fast_watch_fires_on_the_accounts_own_drawdown(tmp_path, monkeypatch):
    d = tmp_path / "stack_c" / "testnet"
    d.mkdir(parents=True)
    (d / "last_run.json").write_text("{}", encoding="utf-8")
    now = pd.Timestamp(DAY + " 03:00")
    hx._save(d / "risk.json", {"peak": 10_000.0, "day": DAY, "day_start": 10_000.0, "real": {"peak": 14_000.0, "day": DAY, "day_start": 10_000.0}})
    monkeypatch.setattr(fw, "mark_testnet", lambda *a, **k: (k.get("out") is not None and k["out"].update(real=10_000.0)) or
                        (10_000.0, {"BTC": 1.0}, {"BTC": 100.0}, {"BTC": 100.0}, fw._Spot(0.0, 0.0)))
    fired = []
    r = fw.check("stack_c", now, mids={"HYPE": 50.0, "BTC": 100.0}, testnet=True, env=X.KEYS, state=tmp_path / "stack_c",
                 act=lambda *a: fired.append(a) or {"status": "flattened"}, rates_fn=lambda: {}, modes={})
    assert fired and any(x.startswith("real account drawdown 28.6%") for x in r["reasons"]), r["reasons"]
    assert not any("day loss" in x for x in r["reasons"])


def test_clearing_a_trip_by_hand_restarts_the_accounts_own_record_too():
    """Review of 2026-11-18: clearing 'tripped' left risk.json["real"] with its old peak, so the account's check tripped again at once."""
    st = {"real": {"peak": 200_000.0, "day": DAY, "day_start": 200_000.0}}
    v = Book([170_000.0, 170_000.0], whole=170_000.0)
    assert hx.confirmed_halt(v, Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.50)
    st.pop("tripped")                                                              # the owner clears the trip, as hl_status says
    st.update(peak=170_000.0, day_start=170_000.0)
    v = Book([170_000.0, 170_000.0], whole=170_000.0)
    assert hx.confirmed_halt(v, Flat(), 50.0, st, DAY, pause=lambda s: None, max_dd=0.10, max_day=0.50) is None
    assert st["real"]["peak"] == 170_000.0 and not st.get("tripped")


def test_the_status_line_says_how_to_clear_a_trip(tmp_path):
    from apex import hl_status
    d = tmp_path / "stack_c"
    (d / "testnet").mkdir(parents=True)
    (d / "testnet" / "testnet_status.json").write_text(json.dumps({"ran": "2026-11-18T03:00:00", "status": "ok"}), encoding="utf-8")
    (d / "testnet" / "risk.json").write_text(json.dumps({"tripped": "real account drawdown 26.0%"}), encoding="utf-8")
    _, bad = hl_status.testnet_lines("stack_c", d, pd.Timestamp(DAY + " 03:10"))
    line = next(b for b in bad if "flat after a limit" in b)
    assert "remove \"tripped\"" in line and "real" in line


def test_the_fast_watch_reads_the_same_dexes_as_the_pass(tmp_path):
    """Review of 2026-11-18 (nit): the pass read the builder dex whenever the testnet lists builder markets, the fast watch only when the
    account held one, so their account values could differ by the builder dex's collateral."""
    ex = X.FakeEx(coins=("BTC", "ETH", "HYPE", "xyz:AAA"))
    seen = []
    base = X.fake_info(ex, listed=("BTC", "ETH", "HYPE"))

    def post(url, json, timeout):
        if json["type"] == "meta" and json.get("dex") == "xyz":
            return X.Resp({"universe": [{"name": "xyz:AAA"}]})
        if json["type"] == "clearinghouseState":
            seen.append(json.get("dex", ""))
            if json.get("dex") == "xyz":
                return X.Resp({"marginSummary": {"accountValue": "250"}, "assetPositions": []})
        if json["type"] == "userAbstraction":
            return X.Resp("default")
        return base(url, json, timeout)
    t = tmp_path / "stack_c"
    targets = tmp_path / "targets.json"
    targets.write_text(json.dumps(X.BASE), encoding="utf-8")
    tn.run_testnet("stack_c", {"state": t, "targets_path": targets, "extras": lambda n: ({}, [])}, X.s.run, now=X.SAT, env=X.KEYS,
                   post=post, exchange=ex, mids_fn=lambda: X.MIDS, rates_fn=lambda: {c: 0.0 for c in X.MIDS})
    assert "xyz" in seen and json.loads((t / "testnet" / tn.OWNED).read_text(encoding="utf-8"))["dexes"] == ["", "xyz"]
    out = {}
    fw.mark_testnet(t / "testnet", X.MIDS, "0xabc", post, out=out)
    assert out["real"] == pytest.approx(10_250.0)
