"""W62 B15 LB1/LB2: JS `meme_jito_bot/wash_tape.mjs` stays byte-identical to the Python H1 tape extractor.

The vectors are the Wave 61 A7 tests (`tests/test_w61_meme_feed_bridge_and_tape.py`). This test rebuilds
`meme_jito_bot/test/fixtures/w62_wash_tape_parity.json` from `apex.meme_desk.wash_bundler_tape` and fails
when the committed copy differs; `meme_jito_bot/test/unit/wash_tape_parity.test.mjs` replays the same file
through the JavaScript twin. Regenerate with `python tests/test_w62_b15_wash_tape_parity.py --write`.
"""
from __future__ import annotations

from decimal import Decimal as D
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import meme_shield as shield  # noqa: E402
from apex.meme_desk import wash_bundler_tape as tape  # noqa: E402

FIXTURE = ROOT / "meme_jito_bot" / "test" / "fixtures" / "w62_wash_tape_parity.json"
T0 = 1_800_000_000_000


def _st(ms: int, slot: int | None = None) -> shield.Stamp:
    return shield.Stamp(slot if slot is not None else 1_000 + ms // 400, T0 + ms, 0)


def _trade(ref, ms, buyer, seller, sol):
    return shield.WashTrade(at=_st(ms), ref=ref, buyer=buyer, seller=seller, notional_sol=D(sol))


def _move(ref, ms, sender, recipient, qty):
    return shield.Transfer(at=_st(ms), ref=ref, sender=sender, recipient=recipient, quantity=D(qty))


def _windows(prev_tape, cur_tape, prev_holders, cur_holders):
    prev = tape.wash_window_from_tape(prev_tape, start_ms=T0, end=_st(60_000), holder_count=prev_holders, ref="p")
    cur = tape.wash_window_from_tape(cur_tape, start_ms=T0 + 60_000, end=_st(120_000), holder_count=cur_holders,
                                     ref="c")
    return prev, cur


def _flagged_pair(offset_ms: int, tag: str):
    start = T0 + offset_ms
    prev = shield.WashWindow(at=_st(offset_ms + 60_000), ref=f"{tag}p", start_ms=start, holder_count=40,
                             trades=(_trade(f"{tag}p1", offset_ms + 1_000, "q", "r", "0.5"),))
    trades = tuple(_trade(f"{tag}c{i}", offset_ms + 61_000 + i * 1_000, "A" if i % 2 else "B",
                          "B" if i % 2 else "A", "12") for i in range(6))
    moves = (_move(f"{tag}m1", offset_ms + 70_000, "A", "B", "1"),
             _move(f"{tag}m2", offset_ms + 71_000, "B", "A", "1"))
    cur = shield.WashWindow(at=_st(offset_ms + 120_000), ref=f"{tag}c", start_ms=start + 60_000, holder_count=40,
                            trades=trades, transfers=moves)
    links = (shield.FundingLink(at=_st(offset_ms), ref=f"{tag}fa", sender="hub", recipient="A"),
             shield.FundingLink(at=_st(offset_ms, 1_000 + offset_ms // 400 + 1), ref=f"{tag}fb", sender="hub",
                                recipient="B"))
    return cur.at, prev, cur, links


def _cases():
    cases = {}
    prev, cur = _windows(
        [_trade("p1", 10_000, "x", "y", "1.3")],
        [_trade("c1", 70_000, "A", "B", "2.7"), _trade("c2", 80_000, "B", "A", "2.7"),
         _trade("c3", 90_000, "C", "D", "0.4")], 10, 12)
    cases["trade_round_trip"] = (_st(120_000), prev, cur, ())
    prev, cur = _windows(
        [_trade("p1", 10_000, "x", "y", "1")],
        [_trade("c1", 61_000, "A", "A", "5"), _trade("c2", 62_000, "B", "C", "5"),
         _trade("c3", 63_000, "D", "E", "5"), _trade("c4", 64_000, "F", "G", "0.37")], 50, 50)
    funding = (shield.FundingLink(at=_st(1_000), ref="f1", sender="hub", recipient="B"),
               shield.FundingLink(at=_st(1_000, 1_002), ref="f2", sender="hub", recipient="D"))
    cases["self_trade_repeat_shared_funder"] = (_st(120_000), prev, cur, funding)
    prev, cur = _windows(
        [_trade("p1", 10_000, "a1", "s1", "0.31")],
        [_trade(f"c{i}", 61_000 + i * 1_000, f"buyer{i}", f"seller{i}", f"0.{i + 11}") for i in range(8)],
        100, 130)
    cases["organic_clean"] = (_st(120_000), prev, cur, ())
    prev, cur = _windows([], [_trade("c1", 70_000, "A", "B", "3")], 0, 0)
    cases["no_prior_volume"] = (_st(120_000), prev, cur, ())
    prev, cur = _windows([_trade("p1", 10_000, "x", "y", "2")], [_trade("c1", 70_000, "A", "B", "1")], 40, 38)
    cases["shrinking_holders"] = (_st(120_000), prev, cur, ())
    for k in range(2):
        cases[f"flagged_w{k}"] = _flagged_pair(k * 120_000, f"w{k}")
    cases["flagged_still_washing"] = _flagged_pair(240_000, "w2")
    quiet_prev = shield.WashWindow(at=_st(420_000), ref="qp", start_ms=T0 + 360_000, holder_count=40)
    quiet_cur = shield.WashWindow(at=_st(480_000), ref="qc", start_ms=T0 + 420_000, holder_count=38,
                                  trades=(_trade("qc1", 430_000, "n1", "n2", "1"),))
    cases["quiet_after_wash"] = (_st(480_000), quiet_prev, quiet_cur, ())
    return cases


CESSATION = (
    ("ceased_after_two_flagged", ("flagged_w0", "flagged_w1"), "quiet_after_wash"),
    ("one_flagged_window_is_not_enough", ("flagged_w0",), "quiet_after_wash"),
    ("still_washing", ("flagged_w0", "flagged_w1"), "flagged_still_washing"),
    ("organic_history", ("trade_round_trip",), "quiet_after_wash"),
)


# ----------------------------------------------------------------------------- wire encoding (JS contract)
def _stamp(s: shield.Stamp) -> dict:
    return {"slot": s.slot, "ms": s.ms, "index": s.index}


def _lamports(sol: D) -> str:
    value = sol.scaleb(9)
    assert value == value.to_integral_value(), "fixture notional must be whole lamports"
    return str(int(value))


def _base(event, kind):
    out = {"kind": kind, "ref": event.ref, "at": _stamp(event.at)}
    if event.seen is not None:
        out["seen"] = _stamp(event.seen)
    return out


def _window(w: shield.WashWindow) -> dict:
    return {
        **_base(w, "wash_window"), "startMs": w.start_ms, "holderCount": w.holder_count,
        "trades": [{**_base(t, "wash_trade"), "buyer": t.buyer, "seller": t.seller,
                    "notionalLamports": _lamports(t.notional_sol)} for t in w.trades],
        "transfers": [{**_base(m, "transfer"), "sender": m.sender, "recipient": m.recipient,
                       "quantity": str(int(m.quantity))} for m in w.transfers],
    }


def _q(value: D) -> str:
    return format(D(value).quantize(D("1e-12")), "f")


def _features_wire(f: tape.WashTapeFeatures) -> dict:
    return {
        "volumeLamports": _lamports(f.volume_sol), "priorVolumeLamports": _lamports(f.prior_volume_sol),
        "tradeCount": f.trade_count, "uniqueTraders": f.unique_traders,
        "volumePerTraderSol": _q(f.volume_per_trader_sol), "selfTradeRatio": _q(f.self_trade_ratio),
        "circularFlowRatio": _q(f.circular_flow_ratio), "sharedFunderRatio": _q(f.shared_funder_ratio),
        "roundRepeatRatio": _q(f.round_repeat_ratio), "volumeMultiple": _q(f.volume_multiple),
        "holderGrowthRatio": _q(f.holder_growth_ratio), "flags": list(f.flags),
    }


def build_fixture() -> dict:
    cases = _cases()
    features = {name: tape.extract_wash_features(*case) for name, case in cases.items()}
    out = {"schema": "apex.w62_b15.wash_tape_parity.v1", "source": "apex.meme_desk.wash_bundler_tape",
           "features": [], "cessation": []}
    for name, (decision, prev, cur, funding) in cases.items():
        out["features"].append({
            "name": name, "decision": _stamp(decision), "previous": _window(prev), "current": _window(cur),
            "funding": [{**_base(link, "funding"), "sender": link.sender, "recipient": link.recipient}
                        for link in funding],
            "expected": _features_wire(features[name]),
        })
    for name, history, current in CESSATION:
        result = tape.detect_wash_cessation([features[h] for h in history], features[current])
        out["cessation"].append({"name": name, "history": list(history), "current": current, "expected": {
            "ceased": result.status.ceased, "flaggedWindows": result.flagged_windows,
            "flaggedMeanVolumeSol": _q(result.flagged_mean_volume_sol),
        }})
    return out


def _text(fixture: dict) -> str:
    """Stable JSON, one fixture row per line (reviewable diffs, small file)."""
    def dump(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    parts = []
    for key in sorted(fixture):
        value = fixture[key]
        if isinstance(value, list):
            rows = ",\n".join("  " + dump(row) for row in value)
            parts.append(f" {dump(key)}: [\n{rows}\n ]")
        else:
            parts.append(f" {dump(key)}: {dump(value)}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def test_committed_fixture_matches_python_extractor():
    assert FIXTURE.read_bytes().decode("utf-8") == _text(build_fixture())


def test_fixture_pins_the_a7_vectors():
    rows = {row["name"]: row["expected"] for row in build_fixture()["features"]}
    assert rows["trade_round_trip"]["circularFlowRatio"] == "0.931034482759"
    assert rows["self_trade_repeat_shared_funder"]["selfTradeRatio"] == "0.325309043591"
    assert {"self_trades", "round_size_repeat", "shared_funder", "flat_holders_rising_volume"} <= set(
        rows["self_trade_repeat_shared_funder"]["flags"])
    assert rows["organic_clean"]["flags"] == [] and rows["organic_clean"]["holderGrowthRatio"] == "0.300000000000"
    assert rows["shrinking_holders"]["holderGrowthRatio"] == "-0.050000000000"
    ceased = {row["name"]: row["expected"]["ceased"] for row in build_fixture()["cessation"]}
    assert ceased == {"ceased_after_two_flagged": True, "one_flagged_window_is_not_enough": False,
                      "still_washing": False, "organic_history": False}


def test_js_wire_lamports_are_exact():
    with pytest.raises(AssertionError):
        _lamports(D("0.0000000001"))


if __name__ == "__main__":
    if "--write" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_bytes(_text(build_fixture()).encode("utf-8"))
        print(f"wrote {FIXTURE}")
