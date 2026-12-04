"""Wave 61 A7: relay feed -> Python Meme Shield bridge, and H1/H2 raw-tape extractors (paper only)."""
from __future__ import annotations

import ast
from decimal import Decimal as D
import json
from pathlib import Path

import pytest

from apex import meme_shield as shield
from apex.meme_desk import feed_frame_bridge as bridge
from apex.meme_desk import wash_bundler_tape as tape
from apex.meme_desk.recorder import Recorder, ScoredSnapshot

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = (
    shield.build_kimchi_fixture,
    lambda: shield.build_v2_factory_fixture(include_3s_dump=True),
    shield.build_libra_fixture,
    shield.build_clean_launch_fixture,
)


def _decision_tuple(report: shield.ShieldReport):
    return (report.flags, report.evidence, report.metrics, report.score, report.allowed, report.exit_required)


# ----------------------------------------------------------------------------- module safety
@pytest.mark.parametrize("module", (bridge, tape))
def test_modules_ship_paper_only_flags(module):
    assert module.PAPER_SHADOW_ONLY is True
    assert module.LIVE_ORDER_CAPABLE is False
    assert module.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert module.MEME_DESK_LIVE_ARMED is False


@pytest.mark.parametrize("rel", ("apex/meme_desk/feed_frame_bridge.py", "apex/meme_desk/wash_bundler_tape.py"))
def test_modules_never_import_live_path_network_or_keys(rel):
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    banned = ("apex.live", "apex.desk.execution", "socket", "urllib", "requests", "http", "solders", "nacl")
    assert not [m for m in imported if any(m == b or m.startswith(b + ".") for b in banned)]


# ----------------------------------------------------------------------------- feed bridge
@pytest.mark.parametrize("build", FIXTURES)
def test_feed_roundtrip_preserves_every_shield_decision(build):
    view = build()
    frame = bridge.decode_frame(bridge.parse_feed_line(bridge.encode_feed_line(view)))
    assert frame.view == view
    assert frame.market == view.launch.instrument
    assert _decision_tuple(shield.evaluate_fast_gate(frame.view)) == _decision_tuple(shield.evaluate_fast_gate(view))
    assert _decision_tuple(shield.evaluate_exit_triggers(frame.view)) == _decision_tuple(
        shield.evaluate_exit_triggers(view))


def test_label_fixtures_through_the_feed_contract():
    """Section 2 label check, now via the relay wire format: traps blocked, clean control allowed."""
    kimchi, v2, libra, clean = (bridge.decode_frame(bridge.parse_feed_line(bridge.encode_feed_line(b()))).view
                                for b in FIXTURES)
    assert not shield.evaluate_fast_gate(kimchi).allowed
    assert {"supply_handoff", "fdv_to_real_liq"} <= set(shield.evaluate_exit_triggers(kimchi).flags)
    assert {"deployer_history", "same_block_bundle"} <= set(shield.evaluate_fast_gate(v2).flags)
    assert "dump_clock" in shield.evaluate_exit_triggers(v2).flags
    assert "cluster_share" in shield.evaluate_exit_triggers(libra).flags
    assert shield.evaluate_fast_gate(clean).allowed and not shield.evaluate_exit_triggers(clean).exit_required


def test_js_style_frame_decodes_camelcase_lamports_and_strings():
    line = json.dumps({
        "provider": "helius-laserstream",
        "launch": {"kind": "launch", "ref": "L", "at": {"slot": 100, "ms": 1_800_000_000_000, "index": 0},
                   "chain": "Solana", "venue": "bonk.fun", "asset": "mint", "deployer": "dev",
                   "supply": "1000000000000000000", "metadataBps": "9000", "earlierSuccess": True,
                   "socialsPresent": True},
        "decision": {"slot": 101, "ms": 1_800_000_000_400, "index": 3},
        "events": [
            {"kind": "authority", "ref": "a", "at": {"slot": 100, "ms": 1_800_000_000_000, "index": 1},
             "mintLive": False, "freezeLive": False, "lpLocked": True},
            {"kind": "buy", "ref": "b", "at": {"slot": 100, "ms": 1_800_000_000_100, "index": 2},
             "seen": {"slot": 101, "ms": 1_800_000_000_300, "index": 0}, "buyer": "w", "quantity": "5000",
             "ownFill": False, "sniper": True},
            {"kind": "liquidity", "ref": "q", "at": {"slot": 101, "ms": 1_800_000_000_200, "index": 0},
             "fdvLamports": "1500000000", "realLamports": 250_000_000},
            {"kind": "social", "ref": "s", "at": {"slot": 99, "ms": 1_799_999_990_000, "index": 0},
             "signal": "matching_viral"},
        ],
        "complete": True,
        "quote": {"ref": "qt", "at": {"slot": 101, "ms": 1_800_000_000_350, "index": 0},
                  "askLamports": "3", "bidLamports": "2", "priceUnits": "1000", "lotUnits": "10",
                  "askDepthUnits": "500", "bidDepthUnits": "400", "feeBps": "100",
                  "networkFeeLamports": "5000", "tipLamports": "1000000"},
    })
    frame = bridge.decode_frame(bridge.parse_feed_line(line))
    launch = frame.view.launch
    assert (launch.chain, launch.venue, launch.metadata_quality) == ("solana", "letsbonk", D("0.9"))
    assert launch.supply == D("1000000000000000000")
    buy = next(e for e in frame.view.events if isinstance(e, shield.Buy))
    assert buy.quantity == D(5000) and buy.sniper and buy.seen == shield.Stamp(101, 1_800_000_000_300, 0)
    liq = next(e for e in frame.view.events if isinstance(e, shield.Liquidity))
    assert (liq.fdv, liq.real_liquidity) == (D("1.5"), D("0.25"))
    q = frame.quote
    assert q.ask == D("0.000000000003") and q.bid == D("0.000000000002")
    assert (q.lot_size, q.ask_depth, q.bid_depth) == (D(10), D(500), D(400))
    assert (q.venue_fee_fraction, q.priority_fee_sol, q.jito_tip_sol) == (D("0.01"), D("0.000005"), D("0.001"))
    assert shield.evaluate_fast_gate(frame.view).allowed in (True, False)  # scores without error


def _clean_frame() -> dict:
    return bridge.encode_frame(shield.build_clean_launch_fixture())


@pytest.mark.parametrize("bad", (
    '{"provider":"relay","x":1.0}',
    '{"provider":"relay","x":1e3}',
    '{"provider":"relay","provider":"relay"}',
    '{"provider":"relay","x":9007199254740993}',
    '{"provider":"relay","x":NaN}',
    '[1,2]',
    '{"provider":',
))
def test_parse_rejects_inexact_or_malformed_lines(bad):
    with pytest.raises(bridge.FeedFrameError):
        bridge.parse_feed_line(bad)


def test_parse_rejects_drift_identifiers():
    frame = _clean_frame()
    frame["events"][1]["buyer"] = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
    with pytest.raises(bridge.FeedFrameError, match="blocked protocol"):
        bridge.parse_feed_line(json.dumps(frame))


@pytest.mark.parametrize("mutate,match", (
    (lambda f: f["events"][1].__setitem__("seen", {"slot": f["decision"]["slot"] + 5,
                                                   "ms": f["decision"]["ms"] + 5, "index": 0}), "future"),
    (lambda f: f["events"][1].__setitem__("seen", {"slot": 1, "ms": 1, "index": 0}), "receipt precedes"),
    (lambda f: f["events"][1].__setitem__("kind", "mystery"), "unknown shield observation"),
    (lambda f: f["launch"].__setitem__("venue", "nowhere.fun"), "unsupported launchpad"),
    (lambda f: f.__setitem__("provider", "rogue"), "provider"),
    (lambda f: f["events"][1].__setitem__("quantity", -5), "non-negative"),
    (lambda f: f["events"][0].__setitem__("mintLive", "false"), "boolean"),
    (lambda f: f["launch"].__setitem__("metadataBps", 10_001), "metadataBps"),
))
def test_decode_fails_closed(mutate, match):
    frame = _clean_frame()
    mutate(frame)
    with pytest.raises(bridge.FeedFrameError, match=match):
        bridge.decode_frame(frame)


def test_decode_rejects_crossed_quote():
    frame = _clean_frame()
    frame["quote"] = {"ref": "q", "at": frame["decision"], "askLamports": 1, "bidLamports": 2, "priceUnits": 1,
                      "lotUnits": 1, "askDepthUnits": 1, "bidDepthUnits": 1, "feeBps": 0,
                      "networkFeeLamports": 0, "tipLamports": 0}
    with pytest.raises(bridge.FeedFrameError, match="bid exceeds ask"):
        bridge.decode_frame(frame)


def test_read_feed_leaves_torn_tail_and_resumes(tmp_path):
    path = tmp_path / "feed.jsonl"
    lines = [bridge.encode_feed_line(b()) for b in FIXTURES]
    path.write_bytes(("".join(lines[:3]) + lines[3][:40]).encode("utf-8"))
    first = bridge.read_feed(path)
    assert len(first.frames) == 3 and first.torn_tail_bytes == 40
    assert first.next_offset == len("".join(lines[:3]).encode("utf-8"))
    path.write_bytes("".join(lines).encode("utf-8"))
    rest = bridge.read_feed(path, start_offset=first.next_offset)
    assert [f.view.launch.asset for f in rest.frames] == ["CLEANMEME"] and rest.torn_tail_bytes == 0
    with pytest.raises(bridge.FeedFrameError, match="truncated"):
        bridge.read_feed(path, start_offset=10**9)


def test_read_feed_reports_bad_line_offset(tmp_path):
    path = tmp_path / "feed.jsonl"
    good = bridge.encode_feed_line(shield.build_clean_launch_fixture())
    path.write_bytes((good + '{"provider":"relay","launch":1.5}\n').encode("utf-8"))
    with pytest.raises(bridge.FeedFrameError, match=f"byte {len(good.encode())}"):
        bridge.read_feed(path)


def test_score_feed_records_replayable_scored_snapshots(tmp_path):
    path = tmp_path / "feed.jsonl"
    path.write_bytes("".join(bridge.encode_feed_line(b()) for b in FIXTURES).encode("utf-8"))
    recorder = Recorder(tmp_path / "meme_desk.jsonl")
    run = bridge.score_feed(path, recorder=recorder)
    assert (len(run.rows), run.markets, run.allowed, run.exit_required) == (4, 4, 1, 3)
    assert dict(run.flag_counts)["same_block_bundle"] == 2
    assert run.paper_shadow_only and not run.live_order_capable
    rows = list(recorder)
    assert len(rows) == 4 and all(isinstance(r, ScoredSnapshot) for r in rows)
    assert [r.report.exit_required for r in rows] == [row.exit_required for row in run.rows]
    again = bridge.score_feed(path)
    assert again.run_sha256 == run.run_sha256  # deterministic, recorder-independent


# ----------------------------------------------------------------------------- H1 raw tape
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


def test_trade_tape_round_trip_is_caught_where_transfer_only_check_misses_it():
    prev, cur = _windows(
        [_trade("p1", 10_000, "x", "y", "1.3")],
        [_trade("c1", 70_000, "A", "B", "2.7"), _trade("c2", 80_000, "B", "A", "2.7"),
         _trade("c3", 90_000, "C", "D", "0.4")],
        10, 12,
    )
    features = tape.extract_wash_features(_st(120_000), prev, cur)
    assert features.circular_flow_ratio == D("0.931034482759")  # 5.4 / 5.8
    assert "circular_flows" in features.flags
    legacy = shield.score_wash_volume(_st(120_000), prev, cur)
    assert "circular_flows" not in legacy.flags  # the gap this module closes


def test_self_trade_and_round_repeat_and_shared_funder():
    prev, cur = _windows(
        [_trade("p1", 10_000, "x", "y", "1")],
        [_trade("c1", 61_000, "A", "A", "5"), _trade("c2", 62_000, "B", "C", "5"),
         _trade("c3", 63_000, "D", "E", "5"), _trade("c4", 64_000, "F", "G", "0.37")],
        50, 50,
    )
    funding = (shield.FundingLink(at=_st(1_000), ref="f1", sender="hub", recipient="B"),
               shield.FundingLink(at=_st(1_000, 1_002), ref="f2", sender="hub", recipient="D"))
    f = tape.extract_wash_features(_st(120_000), prev, cur, funding)
    assert f.self_trade_ratio == D("0.325309043591")  # 5 / 15.37
    assert f.round_repeat_ratio == D("0.75") and f.shared_funder_ratio == D("0.5")
    assert {"self_trades", "round_size_repeat", "shared_funder", "flat_holders_rising_volume"} <= set(f.flags)
    assert f.volume_multiple == D("15.37") and f.holder_growth_ratio == 0


def test_organic_window_is_clean():
    prev, cur = _windows(
        [_trade("p1", 10_000, "a1", "s1", "0.31")],
        [_trade(f"c{i}", 61_000 + i * 1_000, f"buyer{i}", f"seller{i}", f"0.{i + 11}") for i in range(8)],
        100, 130,
    )
    f = tape.extract_wash_features(_st(120_000), prev, cur)
    assert f.flags == ()
    assert f.circular_flow_ratio == f.self_trade_ratio == f.round_repeat_ratio == 0
    assert f.holder_growth_ratio == D("0.3")


def test_extract_rejects_future_and_non_adjacent_windows():
    prev, cur = _windows([_trade("p1", 10_000, "x", "y", "1")], [_trade("c1", 70_000, "A", "B", "1")], 1, 1)
    with pytest.raises(ValueError):
        tape.extract_wash_features(_st(100_000), prev, cur)  # current window ends after the decision
    shifted = shield.WashWindow(at=cur.at, ref="c", start_ms=T0 + 61_000, holder_count=1, trades=cur.trades)
    with pytest.raises(tape.TapeError, match="adjacent"):
        tape.extract_wash_features(_st(120_000), prev, shifted)


def test_no_prior_volume_is_neutral_not_a_surge():
    prev, cur = _windows([], [_trade("c1", 70_000, "A", "B", "3")], 0, 0)
    f = tape.extract_wash_features(_st(120_000), prev, cur)
    assert f.volume_multiple == 1 and f.holder_growth_ratio == 0


def _flagged_pair(offset_ms: int, tag: str):
    start = T0 + offset_ms
    prev = shield.WashWindow(at=_st(offset_ms + 60_000), ref=f"{tag}p", start_ms=start, holder_count=40,
                             trades=(_trade(f"{tag}p1", offset_ms + 1_000, "q", "r", "0.5"),))
    trades = tuple(_trade(f"{tag}c{i}", offset_ms + 61_000 + i * 1_000, "A" if i % 2 else "B",
                          "B" if i % 2 else "A", "12") for i in range(6))
    moves = (_move(f"{tag}m1", offset_ms + 70_000, "A", "B", "1"), _move(f"{tag}m2", offset_ms + 71_000, "B", "A", "1"))
    cur = shield.WashWindow(at=_st(offset_ms + 120_000), ref=f"{tag}c", start_ms=start + 60_000, holder_count=40,
                            trades=trades, transfers=moves)
    links = (shield.FundingLink(at=_st(offset_ms), ref=f"{tag}fa", sender="hub", recipient="A"),
             shield.FundingLink(at=_st(offset_ms, 1_000 + offset_ms // 400 + 1), ref=f"{tag}fb", sender="hub",
                                recipient="B"))
    return prev, cur, links


def test_cessation_feeds_the_shield_short_and_the_engine_h1_score():
    history = []
    for k in range(2):
        prev, cur, links = _flagged_pair(k * 120_000, f"w{k}")
        history.append(tape.extract_wash_features(cur.at, prev, cur, links))
    assert all(len(h.flags) >= 3 for h in history)
    quiet_prev = shield.WashWindow(at=_st(300_000), ref="qp", start_ms=T0 + 240_000, holder_count=40)
    quiet_cur = shield.WashWindow(at=_st(360_000), ref="qc", start_ms=T0 + 300_000, holder_count=38,
                                  trades=(_trade("qc1", 310_000, "n1", "n2", "1"),))
    quiet = tape.extract_wash_features(_st(360_000), quiet_prev, quiet_cur)
    cessation = tape.detect_wash_cessation(history, quiet)
    assert cessation.status.ceased and cessation.flagged_windows == 2
    # Pair the tape-derived status with the last blacklist-grade windows: the shield now shorts the fake.
    prev, cur, links = _flagged_pair(120_000, "w1")
    report = shield.score_wash_volume(_st(360_000), prev, cur, links, cessation.status, perp_listed=True)
    assert report.blacklist and report.short_signal
    not_listed = shield.score_wash_volume(_st(360_000), prev, cur, links, cessation.status, perp_listed=False)
    assert not_listed.blacklist and not not_listed.short_signal
    scored = tape.evaluate_h1_from_tape(history[-1], sol_usd=D("150"), baseline_volume_per_trader_usd=D("100"),
                                        perp_listed=True)
    assert scored["hole"] == "H1" and scored["result"]["action"] in {"SHORT_PERP_AND_BLACKLIST", "VETO_LONG_ONLY"}
    assert scored["paper_shadow_only"] is True and scored["live_order_capable"] is False


def test_cessation_needs_history_and_a_real_collapse():
    prev, cur, links = _flagged_pair(0, "w0")
    flagged = tape.extract_wash_features(cur.at, prev, cur, links)
    later_prev, later_cur, later_links = _flagged_pair(120_000, "w1")
    still_washing = tape.extract_wash_features(later_cur.at, later_prev, later_cur, later_links)
    assert not tape.detect_wash_cessation([flagged], still_washing).status.ceased
    with pytest.raises(tape.TapeError, match="precede"):
        tape.detect_wash_cessation([still_washing], flagged)


def test_engine_h1_mapping_validates_inputs():
    prev, cur = _windows([], [], 0, 0)
    empty = tape.extract_wash_features(_st(120_000), prev, cur)
    with pytest.raises(tape.TapeError, match="trader"):
        tape.to_engine_h1_inputs(empty, sol_usd=D(1), baseline_volume_per_trader_usd=D(1), perp_listed=False)
    prev, cur = _windows([], [_trade("c1", 70_000, "A", "B", "3")], 0, 0)
    f = tape.extract_wash_features(_st(120_000), prev, cur)
    with pytest.raises(tape.TapeError, match="enforcement"):
        tape.to_engine_h1_inputs(f, sol_usd=D(1), baseline_volume_per_trader_usd=D(1), perp_listed=False,
                                 enforcement_published_ms=T0 + 10**9)
    with pytest.raises(ValueError):
        tape.to_engine_h1_inputs(f, sol_usd=1.5, baseline_volume_per_trader_usd=D(1), perp_listed=False)


def test_h1_tape_causality_prefix_proof():
    events = [
        _trade("e1", 5_000, "A", "B", "4"), _trade("e2", 65_000, "B", "A", "4"),
        _move("e3", 66_000, "A", "B", "9"), _trade("e4", 125_000, "C", "D", "2"),
        _trade("e5", 185_000, "A", "B", "4"), _trade("e6", 245_000, "B", "A", "4"),
        shield.WashTrade(at=_st(170_000), seen=_st(200_000), ref="late", buyer="Q", seller="Q",
                         notional_sol=D("50")),
    ]
    decisions = [_st(120_000), _st(180_000), _st(240_000), _st(300_000)]
    funding = [shield.FundingLink(at=_st(1_000), ref="fx", sender="hub", recipient="A")]
    proof = tape.prove_tape_causality(events, funding=funding, holder_counts={T0 + 120_000: 5},
                                      decisions=decisions, cutoff=_st(180_000))
    assert proof["passed"] and proof["prefix_decisions"] == 2
    with pytest.raises(tape.TapeError):
        tape.prove_tape_causality(events, funding=funding, holder_counts={}, decisions=decisions[2:],
                                  cutoff=_st(180_000))


# ----------------------------------------------------------------------------- H2 bundler unload
def _bundler_view(frames, *, transfers=(), decision_ms=7_200_000):
    launch = shield.Launch(_st(0, 5_000), "L", "TOK", "dev", D(1_000), bundle="jb")
    buys = (
        shield.Buy(at=_st(100, 5_000), ref="b1", buyer="bund1", quantity=D(200), bundle="jb"),
        shield.Buy(at=_st(100, 5_000), ref="b2", buyer="bund2", quantity=D(150), bundle="jb"),
        shield.Buy(at=_st(500, 5_001), ref="b3", buyer="retail", quantity=D(50)),
        shield.Buy(at=_st(100, 5_000), ref="own", buyer="apex", quantity=D(10), bundle="jb", own_fill=True),
    )
    return shield.ShieldSnapshot(launch, _st(decision_ms, 5_000 + decision_ms // 400),
                                 (*buys, *transfers, *frames), complete=True)


def _holders(ref, ms, balances):
    return shield.Holders(at=_st(ms, 5_000 + ms // 400), ref=ref, balances=tuple((w, D(q)) for w, q in balances),
                          excluded=("pool",))


def test_bundler_unload_follows_handoffs_and_projects_exit():
    handoff = shield.Transfer(at=_st(1_000, 5_002), ref="t1", sender="bund2", recipient="fresh", quantity=D(150))
    frames = (
        _holders("h1", 3_600_000, [("bund1", 200), ("fresh", 150), ("retail", 50), ("pool", 400)]),
        _holders("h2", 7_200_000, [("bund1", 150), ("fresh", 100), ("retail", 50), ("pool", 500)]),
    )
    view = _bundler_view(frames, transfers=(handoff,))
    report = tape.track_bundler_unload(view, perp_listed=True)
    assert report.bundle_buyers == ("bund1", "bund2") and report.cluster == ("bund1", "bund2", "fresh")
    assert report.series == ((T0 + 3_600_000, D("0.35")), (T0 + 7_200_000, D("0.25")))
    assert report.unload_share_per_hour == D("0.1") and report.largest_wallet_share == D("0.6")
    assert report.projection.estimated_exit_ms == T0 + 7_200_000 + 9_000_000  # 250 left at 100/h
    legacy = shield.track_bundler_overhang(view, report.projection, perp_listed=True)
    assert legacy.remaining_share == D("0.15")  # bundle buyers only: misses the 100 parked in "fresh"
    assert report.engine_h2_inputs["cluster_balance"] == D(250)
    scored = tape.evaluate_h2_from_tape(report)
    assert scored["hole"] == "H2" and scored["result"]["signal"] == "SHORT_AHEAD_OF_UNLOAD"


def test_bundler_cover_when_stack_is_gone_and_single_frame_has_no_velocity():
    frames = (
        _holders("h1", 3_600_000, [("bund1", 200), ("bund2", 150)]),
        _holders("h2", 7_200_000, [("bund1", 20), ("retail", 50)]),
    )
    report = tape.track_bundler_unload(_bundler_view(frames), perp_listed=True, short_open=True)
    assert report.remaining_share == D("0.02")
    assert tape.evaluate_h2_from_tape(report)["result"]["signal"] == "COVER_INTO_DUMP"
    single = tape.track_bundler_unload(_bundler_view(frames[:1], decision_ms=3_600_000))
    assert single.projection is None and single.engine_h2_inputs is None and single.unload_share_per_hour == 0
    with pytest.raises(tape.TapeError, match="two holder frames"):
        tape.evaluate_h2_from_tape(single)


def test_bundler_unload_is_receipt_causal_and_fails_closed():
    late = shield.Holders(at=_st(7_200_000, 5_000 + 18_000), seen=_st(9_000_000, 5_000 + 22_500), ref="late",
                          balances=(("bund1", D(1)),))
    view = _bundler_view((_holders("h1", 3_600_000, [("bund1", 200)]), late))
    with pytest.raises(ValueError, match="future observation"):
        tape.track_bundler_unload(view)
    cut = shield.snapshot_at(view.launch, view.decision, view.events)
    assert tape.track_bundler_unload(cut).series == ((T0 + 3_600_000, D("0.2")),)
    with pytest.raises(tape.TapeError, match="missing bundler holder"):
        tape.track_bundler_unload(_bundler_view(()))
    with pytest.raises(tape.TapeError, match="bools"):
        tape.track_bundler_unload(_bundler_view((_holders("h1", 3_600_000, [("bund1", 1)]),)), perp_listed=1)
