"""W62 B15 LB3: JS `meme_jito_bot/bundler_unload.mjs` stays byte-identical to the Python H2 tape tracker.

Vectors: the Wave 61 A7 bundler tests plus the four shared label fixtures ($KIMCHI, V2 factory, $LIBRA,
clean) encoded through the relay wire contract (`feed_frame_bridge.encode_frame`). This test rebuilds
`meme_jito_bot/test/fixtures/w62_bundler_unload_parity.json` from `apex.meme_desk.wash_bundler_tape` and
fails when the committed copy differs; `meme_jito_bot/test/unit/bundler_unload_parity.test.mjs` replays it.
Regenerate with `python tests/test_w62_b15_bundler_unload_parity.py --write`.
"""
from __future__ import annotations

from decimal import Decimal as D
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import meme_shield as shield  # noqa: E402
from apex.meme_desk import feed_frame_bridge as bridge  # noqa: E402
from apex.meme_desk import wash_bundler_tape as tape  # noqa: E402

FIXTURE = ROOT / "meme_jito_bot" / "test" / "fixtures" / "w62_bundler_unload_parity.json"
T0 = 1_800_000_000_000


def _st(ms: int, slot: int) -> shield.Stamp:
    return shield.Stamp(slot, T0 + ms, 0)


def _view(frames, *, transfers=(), decision_ms=7_200_000):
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
    return shield.Holders(at=_st(ms, 5_000 + ms // 400), ref=ref,
                          balances=tuple((w, D(q)) for w, q in balances), excluded=("pool",))


def _cases():
    handoff = shield.Transfer(at=_st(1_000, 5_002), ref="t1", sender="bund2", recipient="fresh", quantity=D(150))
    relay = shield.Transfer(at=_st(2_000, 5_005), ref="t2", sender="fresh", recipient="fresh2", quantity=D(40))
    to_pool = shield.Transfer(at=_st(2_500, 5_006), ref="t3", sender="bund1", recipient="pool", quantity=D(10))
    unload = (
        _holders("h1", 3_600_000, [("bund1", 200), ("fresh", 150), ("retail", 50), ("pool", 400)]),
        _holders("h2", 7_200_000, [("bund1", 150), ("fresh", 100), ("retail", 50), ("pool", 500)]),
    )
    cover = (
        _holders("h1", 3_600_000, [("bund1", 200), ("bund2", 150)]),
        _holders("h2", 7_200_000, [("bund1", 20), ("retail", 50)]),
    )
    late = shield.Holders(at=_st(7_200_000, 5_000 + 18_000), seen=_st(9_000_000, 5_000 + 22_500), ref="late",
                          balances=(("bund1", D(1)),))
    late_view = _view((_holders("h1", 3_600_000, [("bund1", 200)]), late))
    yield "handoff_unload", _view(unload, transfers=(handoff,)), {"perp_listed": True}
    yield "two_hop_handoff_pool_excluded", _view(
        (_holders("h1", 3_600_000, [("bund1", 190), ("fresh", 110), ("fresh2", 40), ("pool", 400)]),
         _holders("h2", 5_400_000, [("bund1", 100), ("fresh", 50), ("fresh2", 40), ("pool", 600)])),
        transfers=(handoff, relay, to_pool)), {}
    yield "cover_when_stack_gone", _view(cover), {"perp_listed": True, "short_open": True}
    yield "single_frame", _view(cover[:1], decision_ms=3_600_000), {}
    yield "receipt_cut", shield.snapshot_at(late_view.launch, late_view.decision, late_view.events), {}
    yield "no_holder_frame", _view(()), {}
    yield "kimchi", shield.build_kimchi_fixture(), {}
    yield "v2_factory", shield.build_v2_factory_fixture(include_3s_dump=True), {}
    yield "libra", shield.build_libra_fixture(), {}
    yield "clean", shield.build_clean_launch_fixture(), {}


def _q(value: D) -> str:
    return format(D(value).quantize(D("1e-12")), "f")


def _int(value: D) -> str:
    assert value == value.to_integral_value()
    return str(int(value))


def _expected(report: tape.BundlerUnloadReport) -> dict:
    engine = report.engine_h2_inputs
    return {
        "bundleBuyers": list(report.bundle_buyers), "cluster": list(report.cluster),
        "series": [[ms, _q(share)] for ms, share in report.series],
        "remainingShare": _q(report.remaining_share), "largestWalletShare": _q(report.largest_wallet_share),
        "unloadSharePerHour": _q(report.unload_share_per_hour),
        "estimatedExitMs": report.projection.estimated_exit_ms if report.projection else None,
        "engineH2Inputs": None if engine is None else {
            "totalSupply": _int(engine["total_supply"]), "prevClusterBalance": _int(engine["prev_cluster_balance"]),
            "clusterBalance": _int(engine["cluster_balance"]),
            "largestWalletBalance": _int(engine["largest_wallet_balance"]),
            "previousMs": engine["previous_ms"], "observedMs": engine["observed_ms"],
            "perpListed": engine["perp_listed"], "shortOpen": engine["short_open"],
        },
    }


def build_fixture() -> dict:
    rows = []
    for name, view, options in _cases():
        try:
            expected = _expected(tape.track_bundler_unload(view, **options))
        except tape.TapeError as exc:
            expected = {"error": str(exc)}
        rows.append({"name": name, "frame": bridge.encode_frame(view),
                     "options": {"perpListed": options.get("perp_listed", False),
                                 "shortOpen": options.get("short_open", False)},
                     "expected": expected})
    return {"schema": "apex.w62_b15.bundler_unload_parity.v1", "source": "apex.meme_desk.wash_bundler_tape",
            "cases": rows}


def _text(fixture: dict) -> str:
    def dump(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    rows = ",\n".join("  " + dump(row) for row in fixture["cases"])
    return ("{\n " + dump("cases") + ": [\n" + rows + "\n ],\n " + dump("schema") + ": " + dump(fixture["schema"])
            + ",\n " + dump("source") + ": " + dump(fixture["source"]) + "\n}\n")


def test_committed_fixture_matches_python_tracker():
    assert FIXTURE.read_bytes().decode("utf-8") == _text(build_fixture())


def test_fixture_pins_the_a7_vectors_and_label_fixtures():
    rows = {row["name"]: row["expected"] for row in build_fixture()["cases"]}
    handoff = rows["handoff_unload"]
    assert handoff["cluster"] == ["bund1", "bund2", "fresh"] and handoff["remainingShare"] == "0.250000000000"
    assert handoff["estimatedExitMs"] == T0 + 7_200_000 + 9_000_000
    assert rows["two_hop_handoff_pool_excluded"]["cluster"] == ["bund1", "bund2", "fresh", "fresh2"]
    assert rows["cover_when_stack_gone"]["remainingShare"] == "0.020000000000"
    assert rows["single_frame"]["estimatedExitMs"] is None and rows["single_frame"]["engineH2Inputs"] is None
    assert rows["receipt_cut"]["series"] == [[T0 + 3_600_000, "0.200000000000"]]
    assert rows["no_holder_frame"] == {"error": "missing bundler holder observation"}
    assert sum("error" not in rows[name] for name in ("kimchi", "v2_factory", "libra", "clean")) >= 2


def test_wire_frames_decode_back_to_the_python_views():
    for row, (_, view, _) in zip(build_fixture()["cases"], _cases()):
        assert bridge.decode_frame(row["frame"]).view == view


if __name__ == "__main__":
    if "--write" in sys.argv:
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_bytes(_text(build_fixture()).encode("utf-8"))
        print(f"wrote {FIXTURE}")
