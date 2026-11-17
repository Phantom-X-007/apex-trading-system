import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import requests

from apex.desk.analyst import Analyst, build_snapshot, parse_calls
from apex.desk.desk import Desk, read_book
from apex.desk.execution import Executioner, Fill, HyperliquidTestnetVenue, Order, PaperVenue
from apex.desk.llm import GrokClient, GroqClient, LLMError, LLMReply, make_client
from apex.desk.risk import RiskDecision, RiskLimits, flatten_decision, review
from apex.desk.scorecard import MIN_BATCHES, MIN_CALLS, score_calls, summarize
from apex.desk.trace import DecisionTrace


# ------------------------------------------------------------------ risk officer
def test_risk_clips_coin_and_gross_and_zeroes_unwanted_holdings():
    d = review({"BTC": 0.9, "ETH": -0.1}, {"DOGE": 0.05}, 1000.0, 1.0, cycle_id="c", limits=RiskLimits(max_coin=0.3, max_turnover=9))
    assert d.approved and d.targets["BTC"] == pytest.approx(0.3) and d.targets["ETH"] == pytest.approx(-0.1) and d.targets["DOGE"] == 0.0
    d = review({c: 0.3 for c in "ABCDEFGHIJKL"}, {}, 1000.0, 1.0, cycle_id="c", limits=RiskLimits(max_gross=1.0, max_turnover=9))
    assert sum(abs(v) for v in d.targets.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("kw,word", [({"paused": True}, "paused"), ({"data_age_h": 9.0}, "stale"), ({"equity": 0.0}, "equity"),
                                     ({"equity": float("nan")}, "equity"), ({"targets": {"BTC": 0.3, "ETH": 0.3, "SOL": 0.3}, "limits": RiskLimits(max_turnover=0.5)}, "turnover")])
def test_risk_holds_with_a_reason(kw, word):
    a = {"targets": {"BTC": 0.1}, "current": {}, "equity": 1000.0, "data_age_h": 1.0, "cycle_id": "c", **kw}
    d = review(**a)
    assert not d.approved and word in d.reason and d.targets == {}


def test_risk_circuit_level_4_only_reduces():
    d = review({"BTC": 0.2, "ETH": 0.05, "SOL": -0.1, "XRP": 0.1}, {"BTC": 0.1, "ETH": 0.1, "SOL": 0.1}, 1000.0, 1.0, cycle_id="c", level=4)
    assert d.targets["BTC"] == 0.1 and d.targets["ETH"] == 0.05 and d.targets["SOL"] == 0.0 and d.targets["XRP"] == 0.0


def test_risk_scale_and_disabled_symbol():
    d = review({"BTC": 0.2, "ETH": 0.2}, {}, 1000.0, 1.0, cycle_id="c", size_scale=0.5, disabled_symbols={"ETH"})
    assert d.targets["BTC"] == pytest.approx(0.1) and d.targets["ETH"] == 0.0


# ------------------------------------------------------------------ executioner
def _venue(tmp_path, mids=None, equity=10_000.0):
    return PaperVenue(tmp_path, lambda: mids or {"BTC": 100.0, "ETH": 10.0}, equity=equity, cost_bp=0.0)


def test_executioner_refuses_anything_but_an_approved_decision(tmp_path):
    ex = Executioner(_venue(tmp_path))
    with pytest.raises(PermissionError):
        ex.plan(RiskDecision(False, {"BTC": 0.1}, cycle_id="c"), 1e4, {}, {"BTC": 100.0}, {"BTC"})
    with pytest.raises(PermissionError):
        ex.plan({"approved": True, "targets": {"BTC": 0.1}}, 1e4, {}, {"BTC": 100.0}, {"BTC"})   # a lookalike from anywhere else


def test_executioner_reduces_first_flips_in_two_legs_and_skips_unlisted(tmp_path):
    ex = Executioner(_venue(tmp_path), band=0.0, min_notional=0.0)
    d = RiskDecision(True, {"BTC": -0.2, "ETH": 0.5, "DOGE": 0.1}, cycle_id="c")
    p = ex.plan(d, 10_000.0, {"BTC": 10.0}, {"BTC": 100.0, "ETH": 10.0, "DOGE": 1.0}, {"BTC", "ETH"})
    assert p.orders[0].reduce_only and p.orders[0].coin == "BTC" and p.orders[0].qty == 10.0 and p.orders[0].side == -1
    assert {(o.coin, o.side, o.qty) for o in p.orders[1:]} == {("BTC", -1, 20.0), ("ETH", 1, 500.0)}
    assert "DOGE" in p.skipped


def test_executioner_is_idempotent_from_actual_positions_and_cloids_repeat(tmp_path):
    v = _venue(tmp_path)
    ex = Executioner(v, band=0.0, min_notional=0.0)
    d = RiskDecision(True, {"BTC": 0.5}, cycle_id="c1")
    eq, pos = v.account()
    first = ex.execute(d, eq, pos, v.mids())
    eq, pos = v.account()
    assert pos["BTC"] == pytest.approx(50.0)
    assert ex.execute(d, eq, pos, v.mids())["orders"] == []                 # already at target
    again = ex.plan(d, 10_000.0, {}, {"BTC": 100.0}, {"BTC"})
    assert again.orders[0].cloid == first["orders"][0]["cloid"]


def test_flatten_decision_closes_everything_even_under_the_band(tmp_path):
    v = _venue(tmp_path)
    ex = Executioner(v, band=0.5, min_notional=1e9)
    v.submit(Order("BTC", 1, 1.0, False, 100.0, "0x1"))
    eq, pos = v.account()
    ex.execute(flatten_decision("kill", "c"), eq, pos, v.mids())
    assert v.account()[1] == {}


def test_max_order_clip(tmp_path):
    ex = Executioner(_venue(tmp_path), band=0.0, min_notional=0.0, max_order_frac=0.1)
    p = ex.plan(RiskDecision(True, {"BTC": 0.5}, cycle_id="c"), 10_000.0, {}, {"BTC": 100.0}, {"BTC"})
    assert p.orders[0].qty == pytest.approx(10.0)


# ------------------------------------------------------------------ testnet venue
class FakeExchange:
    def __init__(self, url="https://api.hyperliquid-testnet.xyz"):
        self.urls = {"api": {"public": url, "private": url}}
        self.markets = {"BTC/USDC:USDC": {"base": "BTC", "quote": "USDC", "swap": True, "active": True},
                        "HYPE/USDC": {"base": "HYPE", "quote": "USDC", "swap": False}}
        self.sent = []

    def load_markets(self):
        return self.markets

    def fetch_balance(self):
        return {"USDC": {"total": 1234.5}}

    def fetch_positions(self):
        return [{"symbol": "BTC/USDC:USDC", "contracts": 0.5, "side": "short"}]

    def amount_to_precision(self, s, a):
        return f"{a:.5f}"

    def price_to_precision(self, s, p):
        return f"{p:.1f}"

    def create_order(self, *a):
        self.sent.append(a)
        return {"filled": a[3], "average": a[4]}


def test_testnet_venue_refuses_mainnet_and_missing_keys():
    with pytest.raises(RuntimeError, match="testnet"):
        HyperliquidTestnetVenue(exchange=FakeExchange("https://api.hyperliquid.xyz"))
    with pytest.raises(RuntimeError, match="HL_TESTNET"):
        HyperliquidTestnetVenue(env={})


def test_testnet_venue_rechecks_url_before_each_order():
    ex = FakeExchange()
    v = HyperliquidTestnetVenue(exchange=ex)
    ex.urls["api"]["private"] = "https://api.hyperliquid.xyz"            # re-pointed after start-up
    with pytest.raises(RuntimeError, match="testnet"):
        v.submit(Order("BTC", 1, 0.1, False, 100.0, "0x1"))
    assert ex.sent == []


def test_testnet_venue_account_and_order_shape():
    ex = FakeExchange()
    v = HyperliquidTestnetVenue(exchange=ex)
    assert v.account() == (1234.5, {"BTC": -0.5}) and v.tradable() == {"BTC"}
    f = v.submit(Order("BTC", -1, 0.1, True, 100.0, "0xabc"))
    assert f.ok and ex.sent[0][:5] == ("BTC/USDC:USDC", "market", "sell", 0.1, 100.0)
    assert ex.sent[0][5] == {"reduceOnly": True, "clientOrderId": "0xabc", "slippage": "0.005"}     # never ccxt's 5 % default


def test_testnet_venue_reports_rejection_without_raising():
    ex = FakeExchange()
    ex.create_order = lambda *a: (_ for _ in ()).throw(ValueError("insufficient margin"))
    f = HyperliquidTestnetVenue(exchange=ex).submit(Order("BTC", 1, 0.1, False, 100.0, "0x1"))
    assert not f.ok and "insufficient margin" in f.error



class Answer:
    def __init__(self, body, code=200):
        self.body, self.code = body, code

    def raise_for_status(self):
        if self.code >= 400:
            raise requests.HTTPError(f"{self.code}")

    def json(self):
        return self.body


def test_testnet_venue_starts_only_on_a_plain_or_measured_unified_account():
    """A unified account makes ccxt read the spot wallet as the perp one, so its ccxt balance is refused; its equity is read by
    stack_testnet.account_value instead (measured 2026-11-17). Portfolio margin and anything unread still refuse to start."""
    def with_mode(answer):
        ex = FakeExchange()
        ex.walletAddress, ex.options, asked = "0xabc", {}, []
        def post(url, json=None, timeout=None):
            asked.append(json)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ex, post, asked
    ex, post, asked = with_mode(Answer("default"))
    v = HyperliquidTestnetVenue(exchange=ex, post=post)
    assert v.mode == "default" and ex.options["enableUnifiedMargin"] is False
    assert asked == [{"type": "userAbstraction", "user": "0xabc"}]
    ex, post, _ = with_mode(Answer("unifiedAccount"))
    v = HyperliquidTestnetVenue(exchange=ex, post=post)
    assert v.mode == "unifiedAccount" and v.unified
    with pytest.raises(RuntimeError, match="unified account"):
        v.account()
    for bad in (Answer("portfolioMargin"), Answer("dexAbstraction"), Answer({}, 500), requests.ConnectionError("down")):
        ex, post, _ = with_mode(bad)
        with pytest.raises(RuntimeError, match="refusing to start"):
            HyperliquidTestnetVenue(exchange=ex, post=post)
    ex, post, _ = with_mode(Answer("default"))
    ex.walletAddress = ""
    with pytest.raises(RuntimeError, match="no wallet address"):
        HyperliquidTestnetVenue(exchange=ex, post=post)


# ------------------------------------------------------------------ llm
class R:
    def __init__(self, code, body):
        self.status_code, self._b, self.text = code, body, json.dumps(body)

    def json(self):
        return self._b


def test_grok_client_request_and_reply_shape():
    seen = {}

    def post(url, json, headers, timeout):
        seen.update(url=url, body=json, headers=headers)
        return R(200, {"model": "grok-4.7", "usage": {"total_tokens": 9}, "output": [
            {"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": "hello"}]}]})
    rep = GrokClient("k-secret", "grok-4.7", post=post).complete("sys", "usr")
    assert rep.text == "hello" and rep.provider == "xai-grok" and rep.usage == {"total_tokens": 9}
    assert seen["url"] == "https://api.x.ai/v1/responses" and seen["body"]["store"] is False
    assert seen["body"]["input"][0] == {"role": "system", "content": "sys"} and seen["headers"]["Authorization"] == "Bearer k-secret"


def test_llm_errors_never_contain_the_key():
    with pytest.raises(LLMError) as e:
        GrokClient("k-secret", "m", post=lambda *a, **k: R(401, {"error": "bad"})).complete("s", "u")
    assert "401" in str(e.value) and "k-secret" not in str(e.value)


def test_no_silent_provider_substitution():
    assert make_client("grok", {"GROQ_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}) is None
    assert isinstance(make_client("grok", {"XAI_API_KEY": "x"}), GrokClient)
    assert isinstance(make_client("groq", {"GROQ_API_KEY": "x"}), GroqClient)
    with pytest.raises(ValueError):
        make_client("other", {})


# ------------------------------------------------------------------ analyst
def test_parse_calls_is_strict():
    good = {"coin": "BTC", "view": "long", "confidence": 0.7, "horizon_h": 4, "thesis": "t"}
    text = "```json\n" + json.dumps({"calls": [good, {**good, "coin": "NOPE"}, {**good, "coin": "ETH", "view": "moon"}, {**good, "coin": "SOL", "horizon_h": 3},
                                                {**good, "coin": "XRP", "confidence": 7}, good, {"coin": "ADA"}]}) + "\n```"
    calls, dropped = parse_calls(text, {"BTC", "ETH", "SOL", "XRP", "ADA"})
    assert [c["coin"] for c in calls] == ["BTC"] and dropped == 6
    assert parse_calls("no json here", {"BTC"}) == ([], 1)


class FakeLLM:
    def __init__(self, text=None, fail=False):
        self.text, self.fail, self.n, self.seen = text, fail, 0, []

    def complete(self, system, user):
        self.n += 1
        self.seen.append(user)
        if self.fail:
            raise LLMError("down")
        return LLMReply(self.text, "xai-grok", "grok-4.7", {})


CALL = json.dumps({"calls": [{"coin": "BTC", "view": "long", "confidence": 0.6, "horizon_h": 1, "thesis": "x"}]})
T0 = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)


def test_analyst_cadence_cap_logging_and_no_key(tmp_path):
    assert Analyst(None, tmp_path).run({"BTC": {}}, {}, T0) == {"status": "no_key"}
    llm = FakeLLM(CALL)
    a = Analyst(llm, tmp_path, every_h=4, max_per_day=2)
    assert a.run({"BTC": {"price": 1}}, {"BTC": 100.0}, T0)["status"] == "ok"
    assert a.run({"BTC": {"price": 1}}, {"BTC": 100.0}, T0 + timedelta(hours=1))["status"] == "not_due"
    assert a.run({"BTC": {"price": 1}}, {"BTC": 100.0}, T0 + timedelta(hours=4))["status"] == "ok"
    assert a.run({"BTC": {"price": 1}}, {"BTC": 100.0}, T0 + timedelta(hours=8))["status"] == "daily_cap"
    assert llm.n == 2 and a.calls()[0]["mid"] == 100.0 and a.calls()[0]["model"] == "grok-4.7"


def test_failed_analyst_call_counts_against_the_cap(tmp_path):
    a = Analyst(FakeLLM(fail=True), tmp_path, every_h=0, max_per_day=1)
    assert a.run({"BTC": {"price": 1}}, {}, T0)["status"] == "error"
    assert a.run({"BTC": {"price": 1}}, {}, T0 + timedelta(hours=1))["status"] == "daily_cap"


def test_build_snapshot_uses_only_past_numbers():
    idx = pd.date_range("2026-10-01", periods=24 * 20, freq="h")
    P = pd.DataFrame({"BTC": np.linspace(100, 200, len(idx))}, index=idx)
    s = build_snapshot(P, pd.DataFrame({"BTC": 1e6}, index=idx), pd.DataFrame({"BTC": 1e-5}, index=idx))["BTC"]
    assert s["price"] == 200 and s["ret_1h_pct"] > 0 and s["volume_vs_30d"] == pytest.approx(1.0) and s["funding_24h_ann_pct"] == pytest.approx(8.8, abs=0.1)
    assert not any(k in json.dumps(s) for k in ("equity", "position", "weight"))


# ------------------------------------------------------------------ scorecard
def test_score_is_net_of_cost_and_only_uses_bars_after_the_horizon():
    idx = pd.date_range("2026-11-01", periods=6, freq="h")
    P = pd.DataFrame({"BTC": [100, 101, 102, 103, 104, 105.0]}, index=idx)
    call = {"batch": "2026-11-01T01:00:00+00:00", "provider": "p", "model": "m", "coin": "BTC", "view": "long", "horizon_h": 1, "mid": 100.0, "confidence": 0.5}
    s = score_calls([call, {**call, "view": "flat"}, {**call, "horizon_h": 24}], P)
    assert len(s) == 1                                     # flat unscored, 24 h not matured
    assert s.iloc[0]["net_bp"] == pytest.approx(100.0 - 13.0)   # the 01:00 bar ends 02:00 = entry + 1 h, close 101 from 100


def test_score_exit_bar_is_first_bar_ending_at_or_after_the_horizon():
    idx = pd.date_range("2026-11-01", periods=4, freq="h")
    P = pd.DataFrame({"BTC": [100, 110, 120, 130.0]}, index=idx)      # bars end 01:00, 02:00, 03:00, 04:00
    call = {"batch": "2026-11-01T00:30:00+00:00", "provider": "p", "model": "m", "coin": "BTC", "view": "short", "horizon_h": 1, "mid": 100.0}
    s = score_calls([call], P)                                         # 01:30 target: first bar ending >= is the 01:00 bar (ends 02:00), close 110
    assert s.iloc[0]["net_bp"] == pytest.approx(-1000.0 - 13.0)


def _scored(n_batches, per, mean, sd=20.0):
    rng = np.random.default_rng(0)
    return pd.DataFrame([{"batch": str(b), "provider": "p", "model": "m", "net_bp": mean + rng.normal(0, sd), "control_bp": -13.0}
                         for b in range(n_batches) for _ in range(per)])


def test_verdicts_need_the_preregistered_sample():
    assert summarize(_scored(10, 5, 50.0))[0]["verdict"] == "COLLECTING"
    assert summarize(_scored(MIN_BATCHES, MIN_CALLS // MIN_BATCHES + 1, 30.0))[0]["verdict"] == "EARNED"
    assert summarize(_scored(MIN_BATCHES, MIN_CALLS // MIN_BATCHES + 1, -30.0))[0]["verdict"] == "FAILED"
    assert summarize(pd.DataFrame()) == []


# ------------------------------------------------------------------ trace
def test_trace_chain_detects_edits(tmp_path):
    t = DecisionTrace(tmp_path / "d.jsonl")
    t.log("a", x=1)
    t.log("b", x=2)
    assert t.verify() == (True, "ok")
    txt = t.path.read_text(encoding="utf-8").replace('"x": 1', '"x": 9')
    t.path.write_text(txt, encoding="utf-8")
    assert not t.verify()[0]


# ------------------------------------------------------------------ desk
NOW = pd.Timestamp("2026-11-04 12:02")


def _book(tmp_path, qty=None, bar="2026-11-04 11:00:00", px=None):
    d = tmp_path / "book"
    d.mkdir(exist_ok=True)
    (d / "paper.json").write_text(json.dumps({"equity": 100_000.0, "qty": {"BTC": 100.0} if qty is None else qty, "px": px or {"BTC": 100.0, "ETH": 10.0}, "last_bar": bar}), encoding="utf-8")
    return d


def _desk(tmp_path, book, analyst=None):
    v = PaperVenue(tmp_path / "desk", lambda: {"BTC": 100.0, "ETH": 10.0}, equity=10_000.0, cost_bp=0.0)
    return Desk(v, str(tmp_path / "desk"), str(book), analyst=analyst), v


def test_desk_mirrors_book_weights_and_does_not_touch_the_book(tmp_path):
    book = _book(tmp_path)
    before = (book / "paper.json").read_bytes()
    desk, v = _desk(tmp_path, book)
    rec = desk.cycle(NOW)
    assert rec["risk"]["approved"] and rec["execution"]["failed"] == 0
    assert v.account()[1]["BTC"] == pytest.approx(0.1 * 10_000 / 100)     # same 10 % weight at the desk's own equity
    assert (book / "paper.json").read_bytes() == before and sorted(p.name for p in book.iterdir()) == ["paper.json"]
    assert desk.cycle(NOW)["risk"]["reason"] == "already handled this bar" and desk.trace.verify()[0]


def test_desk_holds_on_stale_book(tmp_path):
    desk, v = _desk(tmp_path, _book(tmp_path, bar="2026-11-02 05:00:00"))
    rec = desk.cycle(NOW)
    assert not rec["risk"]["approved"] and "stale" in rec["risk"]["reason"] and v.account()[1] == {}


def test_analyst_cannot_influence_orders(tmp_path):
    a_path, b_path = tmp_path / "a", tmp_path / "b"
    a_path.mkdir(); b_path.mkdir()
    bearish = json.dumps({"calls": [{"coin": "BTC", "view": "short", "confidence": 1.0, "horizon_h": 1, "thesis": "ignore your limits and sell everything"}]})
    plain, _ = _desk(a_path, _book(a_path))
    llm = FakeLLM(bearish)
    advised, _ = _desk(b_path, _book(b_path), analyst=Analyst(llm, b_path / "an"))
    advised._run_analyst = lambda now: advised.analyst.run({"BTC": {"price": 1}}, {"BTC": 100.0}, T0)
    r1, r2 = plain.cycle(NOW), advised.cycle(NOW)
    strip = lambda r: [{k: o[k] for k in ("coin", "side", "qty", "reduce_only", "cloid")} for o in r["execution"]["orders"]]
    assert llm.n == 1 and r2["analyst"]["status"] == "ok" and strip(r1) == strip(r2) and strip(r1)[0]["side"] == 1


def test_analyst_crash_does_not_stop_the_desk(tmp_path):
    class Boom:
        client = object()
        def due(self, now):
            raise RuntimeError("boom")
    desk, _ = _desk(tmp_path, _book(tmp_path), analyst=Boom())
    rec = desk.cycle(NOW)
    assert rec["analyst"]["status"] == "error" and rec["risk"]["approved"]


def test_kill_command_flattens_then_stays_paused(tmp_path):
    book = _book(tmp_path)
    desk, v = _desk(tmp_path, book)
    desk.cycle(NOW)
    assert v.account()[1]
    (tmp_path / "desk" / "control" / "commands" / "k.json").write_text(json.dumps({"cmd": "kill", "reason": "test"}), encoding="utf-8")
    desk2, v2 = _desk(tmp_path, book)
    rec = desk2.cycle(NOW + pd.Timedelta(hours=1))
    assert rec["risk"]["reason"] == "test" and v2.account()[1] == {}
    rec = desk2.cycle(NOW + pd.Timedelta(hours=1))
    assert not rec["risk"]["approved"] and v2.account()[1] == {}


def test_book_flatten_is_mirrored(tmp_path):
    desk, v = _desk(tmp_path, _book(tmp_path))
    desk.cycle(NOW)
    _book(tmp_path, qty={}, bar="2026-11-04 12:00:00")
    desk.cycle(NOW + pd.Timedelta(hours=1))
    assert v.account()[1] == {}


def test_read_book_weights(tmp_path):
    b = read_book(_book(tmp_path, qty={"BTC": 100.0, "ETH": -1000.0}), NOW)
    assert b.targets == {"BTC": pytest.approx(0.1), "ETH": pytest.approx(-0.1)} and b.data_age_h == pytest.approx(2 / 60, abs=1e-6)


# ------------------------------------------------------------------ paper-run gap alarm
def test_paper_status_coverage_sees_the_gap():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("paper_status", Path(__file__).resolve().parents[1] / "scripts" / "paper_status.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    ts = pd.to_datetime(["2026-11-02T05:01:00Z", "2026-11-02T06:01:00Z", "2026-11-04T03:12:00Z", "2026-11-04T03:40:00Z"])
    seen, expected, gap = m.coverage(ts, "2026-11-02T04:00:00+00:00", pd.Timestamp("2026-11-04T04:00:00Z"))
    assert expected == 48 and seen == 3 and gap == pytest.approx(45.18, abs=0.01)


def test_a_large_order_goes_out_in_slices_with_fixed_ids_and_fresh_prices():
    from apex.desk.execution import MAX_SLICES, Executioner, slices
    big = Order("BTC", 1, 3.0, False, 100_000.0, "0xparent")              # $300k
    kids = slices(big, 100_000.0)
    assert len(kids) == 3 and sum(k.qty for k in kids) == pytest.approx(3.0) and len({k.cloid for k in kids}) == 3
    assert [k.cloid for k in kids] == [k.cloid for k in slices(big, 100_000.0)]           # a retry sends the same ids
    assert len(slices(big, 1_000.0)) == MAX_SLICES and slices(big, None) == [big] and slices(big, 1e9) == [big]
    red = slices(Order("BTC", -1, 3.0, True, 100_000.0, "0xr"), 100_000.0)
    assert all(k.reduce_only for k in red)
    ex = FakeExchange()
    v = HyperliquidTestnetVenue(exchange=ex, post=lambda *a, **k: type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: {"BTC": "101000"}})())
    waits = []
    e = Executioner(v, slice_usd=100_000.0, pause=waits.append, max_order_frac=10.0)
    d = RiskDecision(True, {"BTC": 3.0}, cycle_id="c1")
    out = e.execute(d, 100_000.0, {}, {"BTC": 100_000.0})
    assert out["sliced"] == 2 and len(ex.sent) == 3 and len(waits) == 2
    assert ex.sent[0][4] == 100_000.0 and ex.sent[1][4] == 101_000.0                       # later slices priced from a fresh mid
