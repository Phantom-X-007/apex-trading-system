import json
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from apex.desk.execution import Executioner, Order
from apex.desk.llm import ClaudeClient, LLMError, LLMReply, make_client
from apex.desk.risk import RiskDecision
from apex.fund import allocator, committee as cm, macro_shadow as ms
from apex.fund.fund import Book, FundVenue, Pod, book_limits, construct
from apex.perp_book import INVERTED, Venue, run_weights_perp, venue_from


def _rets(n=400, seed=0, cols=("a", "b", "c")):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="D")
    return pd.DataFrame(rng.normal(0.0005, 0.01, (n, len(cols))), index=idx, columns=list(cols))


# ------------------------------------------------------------------ allocator
def test_allocation_matches_the_paper_books_rule():
    R = _rets()
    a = allocator.allocate({c: R[c] for c in R}, target_vol=0.10, rule_active=False)
    sv = R.rolling(90, min_periods=30).std().iloc[-1]
    w = (1 / sv) / (1 / sv).sum()
    rv = (R * w).sum(axis=1).rolling(90, min_periods=30).std().iloc[-1] * np.sqrt(365)
    for c in R:
        assert a.budgets[c] == pytest.approx(w[c] * 0.10 / rv)


def test_drawdown_rule_only_logs_unless_adopted():
    assert allocator.DRAWDOWN_RULE_ADOPTED is False               # cluster 35 result
    R = _rets()
    R.iloc[-40:, 0] = -0.03
    off, on = allocator.allocate({c: R[c] for c in R}, rule_active=False), allocator.allocate({c: R[c] for c in R}, rule_active=True)
    assert off.drawdown_scale["a"] == 0.0 and on.drawdown_scale["a"] == 0.0
    assert off.budgets["a"] > 0 and on.budgets["a"] == 0
    assert any("logged only" in n for n in off.notes)


def test_drawdown_scale_uses_no_same_day_information():
    R = _rets(seed=2)
    s = allocator.drawdown_scales(R)
    R2 = R.copy()
    R2.iloc[300, 0] = -0.9                                         # a crash on day 300 can only change later scales
    s2 = allocator.drawdown_scales(R2)
    assert s.iloc[:301, 0].equals(s2.iloc[:301, 0])                # up to and including the day of the crash, nothing changes


def test_a_stopped_pod_can_come_back():
    r = np.r_[np.random.default_rng(1).normal(0.001, 0.01, 300), np.full(30, -0.02), np.full(200, 0.02)]
    R = pd.DataFrame({"a": r}, index=pd.date_range("2024-01-01", periods=len(r)))
    s = allocator.drawdown_scales(R)["a"]
    assert (s == 0).any() and s.iloc[-1] == 1.0


# ------------------------------------------------------------------ constructor and limits
def _alloc(**b):
    return allocator.Allocation(b, 1.0, {k: 1.0 for k in b}, False)


def test_constructor_nets_pods_and_reports_the_saving():
    pods = [Pod("a", pd.Series({"BTC": 0.5, "ETH": 0.1}), pd.Series(dtype=float)), Pod("b", pd.Series({"BTC": -0.3}), pd.Series(dtype=float))]
    b = construct(pods, _alloc(a=1.0, b=1.0))
    assert b.targets["BTC"] == pytest.approx(0.2) and b.gross == pytest.approx(0.3) and b.gross_before_netting == pytest.approx(0.9)


def test_constructor_caps_gross():
    pods = [Pod("a", pd.Series({"BTC": 2.0, "ETH": -2.0}), pd.Series(dtype=float))]
    b = construct(pods, _alloc(a=1.0), max_gross=3.0)
    assert b.gross == pytest.approx(3.0) and b.targets["BTC"] == pytest.approx(1.5)


def test_book_limits_only_reduce():
    t = {"BTC": 0.2, "xyz:SP500": 0.8, "xyz:GOLD": -0.7}
    out, notes = book_limits(t, 100_000, {"BTC": 1e6})
    assert out["BTC"] == pytest.approx(0.2)                        # 20k is 2 % of 1M: at the limit, not over
    assert abs(out["xyz:SP500"]) + abs(out["xyz:GOLD"]) == pytest.approx(1.0) and notes
    out, _ = book_limits({"BTC": 0.2}, 100_000, {"BTC": 5e5})
    assert out["BTC"] == pytest.approx(0.1)
    assert all(abs(out[k]) <= abs(t[k]) for k in out)


def test_fund_venue_charges_real_funding_once(tmp_path):
    v = FundVenue(tmp_path, lambda: {"BTC": 100.0}, equity=1000.0)
    v.s["qty"], v.s["px"] = {"BTC": 1.0}, {"BTC": 100.0}
    i = pd.to_datetime(["2026-11-05 01:00", "2026-11-05 02:00", "2026-11-05 03:00"])
    F = pd.DataFrame({"BTC": [0.01, 0.01, 0.01]}, index=i)
    assert v.settle_funding(F, pd.Timestamp("2026-11-05 00:30")) == 0.0
    assert v.settle_funding(F, pd.Timestamp("2026-11-05 02:30")) == pytest.approx(2.0)     # long pays on 100 notional, two settlements
    assert v.settle_funding(F, pd.Timestamp("2026-11-05 02:30")) == 0.0                    # no double charge
    assert v.s["equity"] == pytest.approx(998.0)


# ------------------------------------------------------------------ the perp book
def test_inverted_market_flips_funding_in_venue():
    snap = {"markets": {"FXY": {"coin": "xyz:JPY", "growth": True, "half_spread_bp": 1.0, "funding_ann": 0.02}, "SPY": {"coin": "xyz:SP500", "growth": True, "half_spread_bp": 1.0, "funding_ann": 0.02}}}
    v = venue_from(snap)
    assert "FXY" in INVERTED and v.carry_ann["FXY"] == pytest.approx(-0.02) and v.carry_ann["SPY"] == pytest.approx(0.02 + 0.015)
    assert v.side_bp["SPY"] == pytest.approx(0.9 + 1.0 + 2.0)
    assert venue_from(snap, stress=True).side_bp["SPY"] == pytest.approx(9.0 + 1.0 + 2.0)


def test_perp_weights_are_causal_and_pay_their_costs():
    idx = pd.date_range("2025-01-01", periods=6, freq="B")
    P = pd.DataFrame({"X": [100.0, 110.0, 110.0, 110.0, 110.0, 110.0]}, index=idx)
    W = pd.DataFrame({"X": [0.0, 0.0, 1.0, 1.0, 1.0, 1.0]}, index=idx)      # entered after the 10 % move
    s = run_weights_perp("x", W, P, Venue({"X": 10.0}, {"X": 0.0}))
    assert s.returns.sum() == pytest.approx(0.0)                          # sees no return; the cost lands on the day of the change, before `active`
    s2 = run_weights_perp("x", W, P, Venue({"X": 0.0}, {"X": 0.252}))
    assert s2.returns.iloc[-1] == pytest.approx(-0.01 * 0.001)            # 25.2 %/yr on 1 % notional for one of 252 days


# ------------------------------------------------------------------ macro shadow
def test_shadow_flips_inverted_markets_and_charges_funding():
    days = pd.date_range(ms.START, periods=3, freq="D")
    H = pd.DataFrame({"FXY": [0.5, 0.5, 0.5], "SPY": [1.0, 1.0, 1.0]}, index=days)
    px = {"FXY": pd.Series([100.0, 110.0, 110.0], index=days), "SPY": pd.Series([100.0, 110.0, 110.0], index=days)}
    f = {"FXY": pd.Series([0.0, 0.01, 0.0], index=days), "SPY": pd.Series([0.0, 0.01, 0.0], index=days)}
    d = ms.score(H, px, f, {"FXY": 0.0, "SPY": 0.0})
    assert d.loc[days[1], "gross"] == pytest.approx(1.0 * 0.1 - 0.5 * 0.1)      # USD/JPY rises: long FXY loses
    assert d.loc[days[1], "fund"] == pytest.approx(0.01 - 0.005)                # the short perp receives
    assert d["net"].iloc[1] == pytest.approx(0.05 - 0.005)


def test_shadow_costs_only_on_changes():
    days = pd.date_range(ms.START, periods=3, freq="D")
    H = pd.DataFrame({"SPY": [1.0, 1.0, 0.0]}, index=days)
    d = ms.score(H, {"SPY": pd.Series([100.0, 100.0, 100.0], index=days)}, {}, {"SPY": 10.0})
    assert d["cost"].tolist() == pytest.approx([1e-3, 0.0, 1e-3])


def test_shadow_position_cannot_see_later_prices():
    days = pd.date_range(ms.START, periods=4, freq="D")
    px = {"SPY": pd.Series([100.0, 100.0, 120.0, 120.0], index=days)}
    H = pd.DataFrame({"SPY": [0.0, 0.0, 0.0, 1.0]}, index=days)                 # held only after the jump
    assert ms.score(H, px, {}, {"SPY": 0.0})["gross"].sum() == pytest.approx(0.0)


def test_shadow_verdict_needs_a_year():
    rng = np.random.default_rng(4)
    i = pd.date_range(ms.START, periods=500, freq="D")
    good = pd.Series(rng.normal(0.003, 0.005, 500), index=i)
    assert ms.verdict(good.iloc[:100])["verdict"] == "COLLECTING"
    assert ms.verdict(good)["verdict"] == "CANDIDATE"
    assert ms.verdict(-good)["verdict"] == "FAILED"


def test_refresh_crypto_uses_closed_bars_only(tmp_path):
    base = tmp_path / "b"
    base.mkdir()
    pd.DataFrame({"time": ["2026-10-30 00:00:00"], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1.0]}).to_csv(base / "BTCUSDT_H1.csv", index=False)
    pd.DataFrame({"time": ["2026-10-30 00:00:00"], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1.0]}).to_csv(base / "ETHUSDT_H1.csv", index=False)
    t0 = int(pd.Timestamp("2026-10-30 01:00").timestamp() * 1000)
    now = t0 + 3_600_000 + 60_000                                                # one bar closed, one still open
    post = lambda body: [{"t": t0 + i * 3_600_000, "o": "2", "h": "2", "l": "2", "c": "2", "v": "1"} for i in range(2)]
    ms.refresh_crypto(tmp_path / "o", base, now, post)
    d = pd.read_csv(tmp_path / "o" / "BTCUSDT_H1.csv", index_col=0)
    assert len(d) == 2 and d["close"].iloc[-1] == 2.0


# ------------------------------------------------------------------ committee
class FakeLLM:
    provider = "fake"

    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.seen = reply, fail, []

    def complete(self, system, user, search=False):
        self.seen.append((system, user, search))
        if self.fail:
            raise LLMError("boom")
        return LLMReply(self.reply or '{"calls":[{"coin":"BTC","view":"long","confidence":0.6,"horizon_h":4,"thesis":"x"},{"coin":"ETH","view":"flat","confidence":0.1,"horizon_h":4,"thesis":"y"}]}', "fake", "m1", {"input_tokens": 1})


NOW = datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
SNAP = {"BTC": {"price": 100.0}, "ETH": {"price": 10.0}}


def test_committee_runs_every_role_and_only_event_can_search(tmp_path):
    llm = FakeLLM()
    c = cm.Committee(llm, tmp_path)
    r = c.round(SNAP, {"BTC": {"funding_now_ann_pct": 11}}, {"xyz:SP500": {"ret_1d_pct": 1.0}}, {"BTC": 100.0, "ETH": 10.0}, NOW)
    assert r["status"] == "ok" and set(r["roles"]) == set(cm.ROLES) | set(cm.ADVOCATES)
    assert [s for (_, _, s) in llm.seen].count(True) == 1 and llm.seen[3][2] is True
    assert {x["role"] for x in c.calls()} == set(cm.ROLES) | set(cm.ADVOCATES)
    assert all(x["mid"] for x in c.calls())


def test_committee_inputs_stay_in_their_lanes(tmp_path):
    llm = FakeLLM()
    cm.Committee(llm, tmp_path).round({"BTC": {"price": 123.25}}, {"BTC": {"open_interest_musd": 777.5}}, {"xyz:GOLD": {"ret_5d_pct": 3.25}}, {"BTC": 123.25}, NOW)
    by = {s.split("Your only job: ")[1][:10]: u for (s, u, _) in llm.seen if "Your only job" in s}
    assert "123.25" in by["read price"] and "777.5" not in by["read price"]
    assert "777.5" in by["read crowd"] and "123.25" not in by["read crowd"]
    assert "3.25" in by["read cross"] and "777.5" not in by["read cross"]


def test_no_prompt_holds_account_data(tmp_path):
    llm = FakeLLM()
    cm.Committee(llm, tmp_path).round(SNAP, {}, {}, {"BTC": 100.0, "ETH": 10.0}, NOW)
    for s, u, _ in llm.seen:
        assert not any(w in u.lower() for w in ("qty", "leverage", "budget", "balance", "drawdown"))
    import inspect
    assert set(inspect.signature(cm.Committee.round).parameters) == {"self", "snapshot", "positioning", "macro", "mids", "now"}   # no account argument exists


def test_committee_cadence_and_failure_isolated(tmp_path):
    c = cm.Committee(FakeLLM(fail=True), tmp_path)
    r = c.round(SNAP, {}, {}, {}, NOW)
    assert r["status"] == "all_failed" and set(r["roles"].values()) == {"error"} and r["errors"]["macro"] == "boom"
    assert c.round(SNAP, {}, {}, {}, NOW)["status"] == "not_due"                 # failures use up the slot: they can cost money
    assert c.calls() == []


def test_committee_is_off_without_a_named_provider(tmp_path):
    env = {"ANTHROPIC_API_KEY": "k", "XAI_API_KEY": "k"}
    c = cm.build(env, tmp_path)
    assert c.client is None and cm.run_round(c) == {"status": "off"}
    assert cm.build({"APEX_COMMITTEE_PROVIDER": "grok"}, tmp_path).client is None    # named, but no key: no substitution


def test_consensus_rules():
    b = lambda role, coin, view: {"batch": "t", "role": role, "coin": coin, "view": view, "horizon_h": 4, "confidence": .5, "mid": 1.0}
    calls = [b("technical", "BTC", "long"), b("macro", "BTC", "long"), b("technical", "ETH", "long"), b("positioning", "ETH", "short"),
             b("technical", "SOL", "long"), b("bull", "SOL", "long"), b("technical", "ADA", "long"), b("macro", "ADA", "flat")]
    got = {c["coin"] for c in cm.consensus_calls(calls)}
    assert got == {"BTC"}                                                       # conflict, an advocate and a flat do not count
    assert cm.consensus_calls(calls, without="macro") == []


def test_scorecard_scores_each_role_and_consensus(tmp_path):
    c = cm.Committee(FakeLLM(), tmp_path)
    c.round(SNAP, {}, {}, {"BTC": 100.0, "ETH": 10.0}, NOW)
    idx = pd.date_range("2026-11-05 10:00", periods=12, freq="h")
    P = pd.DataFrame({"BTC": 101.0, "ETH": 10.0}, index=idx)
    rows = {r["role"]: r for r in c.scorecard(P)}
    assert rows["technical"]["mean_net_bp"] == pytest.approx(100 - 13, abs=0.1) and rows["technical"]["verdict"] == "COLLECTING"
    assert "consensus" in rows and "consensus_without_macro" in rows


def test_memo_once_a_day_gets_only_what_it_is_given(tmp_path):
    llm = FakeLLM(reply="memo text")
    c = cm.Committee(llm, tmp_path)
    assert c.write_memo({"equity": 1}, NOW)["status"] == "ok"
    assert c.write_memo({"equity": 1}, NOW)["status"] == "not_due" and len(llm.seen) == 1


def test_nothing_in_the_committee_can_reach_orders():
    import ast
    import inspect
    names = {n.name.split(".")[-1] for node in ast.walk(ast.parse(inspect.getsource(cm))) if isinstance(node, (ast.Import, ast.ImportFrom)) for n in node.names}
    assert not names & {"Executioner", "review", "RiskDecision", "PaperVenue", "HyperliquidTestnetVenue", "Fund"}
    from apex import fund as _f
    import apex.fund.fund as ff
    assert "committee" not in inspect.getsource(ff).replace("The committee runs beside it", "")


def test_executioner_still_refuses_anything_but_a_risk_decision(tmp_path):
    v = FundVenue(tmp_path, lambda: {"BTC": 100.0})
    with pytest.raises(PermissionError):
        Executioner(v).plan({"BTC": 1.0}, 1000.0, {}, {"BTC": 100.0}, {"BTC"})
    with pytest.raises(PermissionError):
        Executioner(v).plan(RiskDecision(False, {}), 1000.0, {}, {"BTC": 100.0}, {"BTC"})


# ------------------------------------------------------------------ Claude client
def _msg(text="ok", stop="end_turn", model="claude-opus-5-5"):
    return SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)], stop_reason=stop, model=model,
                           usage=SimpleNamespace(input_tokens=10, output_tokens=5, server_tool_use=SimpleNamespace(web_search_requests=2)))


class _Beta:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        return self.replies.pop(0)


def test_claude_client_asks_for_search_only_when_told_and_records_real_model():
    b = _Beta([_msg(model="claude-opus-4-8")])
    r = ClaudeClient("k", "claude-opus-5-5", client=b).complete("s", "u")
    assert r.text == "ok" and r.model == "claude-opus-4-8" and "tools" not in b.calls[0]
    assert b.calls[0]["extra_body"]["fallbacks"] == "default" and b.calls[0]["betas"] == ["server-side-fallback-2026-07-01"]
    b = _Beta([_msg()])
    ClaudeClient("k", "claude-opus-5-5", client=b).complete("s", "u", search=True)
    assert b.calls[0]["tools"][0]["type"] == "web_search_20260209"


def test_claude_client_resumes_a_paused_turn_and_sums_usage():
    b = _Beta([_msg(stop="pause_turn"), _msg(text="done")])
    r = ClaudeClient("k", "m", client=b).complete("s", "u", search=True)
    assert r.text == "done" and r.usage["input_tokens"] == 20 and r.usage["searches"] == 4 and len(b.calls) == 2
    assert b.calls[1]["messages"][-1]["role"] == "assistant"


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
def test_claude_client_raises_on_a_bad_stop(stop):
    with pytest.raises(LLMError):
        ClaudeClient("k", "m", client=_Beta([_msg(stop=stop)])).complete("s", "u")


def test_make_client_never_substitutes_a_provider():
    assert make_client("claude", {}) is None and make_client("grok", {"ANTHROPIC_API_KEY": "k"}) is None
    assert isinstance(make_client("claude", {"ANTHROPIC_API_KEY": "k"}), ClaudeClient)
