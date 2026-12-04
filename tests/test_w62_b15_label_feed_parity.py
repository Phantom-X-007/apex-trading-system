"""W62 B15 LB4: cross-language Meme Shield parity on one golden relay `feed.jsonl`.

`meme_jito_bot/test/fixtures/w62_label_feed.jsonl` holds the four Python label fixtures ($KIMCHI,
V2 factory, $LIBRA, clean) exactly as `feed_frame_bridge.encode_feed_line` writes them (the relay contract).
`w62_label_feed_expected.json` pins what the Python gate and exit triggers decide on each line. This test
fails when either file drifts from Python; `meme_jito_bot/test/unit/label_feed_parity.test.mjs` asserts the
JavaScript `fastShield` / `exitTriggers` (and the runner on the whole file) decide identically.
Regenerate with `python tests/test_w62_b15_label_feed_parity.py --write`.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import meme_shield as shield  # noqa: E402
from apex.meme_desk import feed_frame_bridge as bridge  # noqa: E402

FIXTURES = ROOT / "meme_jito_bot" / "test" / "fixtures"
FEED = FIXTURES / "w62_label_feed.jsonl"
EXPECTED = FIXTURES / "w62_label_feed_expected.json"
LABELS = (
    ("kimchi", shield.build_kimchi_fixture),
    ("v2_factory", lambda: shield.build_v2_factory_fixture(include_3s_dump=True)),
    ("libra", shield.build_libra_fixture),
    ("clean", shield.build_clean_launch_fixture),
)


def _report(report: shield.ShieldReport, *, exit_side: bool) -> dict:
    out = {"flags": list(report.flags), "score": report.score,
           "evidence": {name: sorted(refs) for name, refs in sorted(report.evidence.items())}}
    out["exitRequired" if exit_side else "allowed"] = report.exit_required if exit_side else report.allowed
    return out


def build() -> tuple[str, str]:
    lines, rows = [], []
    for name, factory in LABELS:
        view = factory()
        lines.append(bridge.encode_feed_line(view))
        rows.append({"name": name, "gate": _report(shield.evaluate_fast_gate(view), exit_side=False),
                     "exit": _report(shield.evaluate_exit_triggers(view), exit_side=True)})
    expected = "[\n" + ",\n".join(" " + json.dumps(r, sort_keys=True, separators=(",", ":")) for r in rows) + "\n]\n"
    return "".join(lines), expected


def test_golden_feed_and_expected_match_python():
    feed, expected = build()
    assert FEED.read_bytes().decode("utf-8") == feed
    assert EXPECTED.read_bytes().decode("utf-8") == expected


def test_golden_feed_decodes_to_the_label_fixtures_and_labels_hold():
    frames = bridge.read_feed(FEED).frames
    assert [f.view for f in frames] == [factory() for _, factory in LABELS]
    rows = {row["name"]: row for row in json.loads(EXPECTED.read_text(encoding="utf-8"))}
    assert not rows["kimchi"]["gate"]["allowed"] and "supply_handoff" in rows["kimchi"]["exit"]["flags"]
    assert {"deployer_history", "same_block_bundle"} <= set(rows["v2_factory"]["gate"]["flags"])
    assert "cluster_share" in rows["libra"]["exit"]["flags"]
    assert rows["clean"]["gate"]["allowed"] and not rows["clean"]["exit"]["exitRequired"]
    decisions = [f.view.decision.ms for f in frames]
    assert decisions == sorted(decisions)  # the runner replays the file in order


if __name__ == "__main__":
    if "--write" in sys.argv:
        feed, expected = build()
        FEED.parent.mkdir(parents=True, exist_ok=True)
        FEED.write_bytes(feed.encode("utf-8"))
        EXPECTED.write_bytes(expected.encode("utf-8"))
        print(f"wrote {FEED} and {EXPECTED}")
