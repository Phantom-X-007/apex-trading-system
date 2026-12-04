"""W62 B15 LB11: relay pool probes near T0 + 24 h make `dead_at_24h.v1` labels determinate.

Drives the real `deploy/solana_laserstream_relay.mjs` (with `deploy/shield_calibration_probe.mjs`) in node on
the clean label fixture, with a fake read-only pool reader, then decodes the relay's `feed.jsonl` through
`feed_frame_bridge` and labels the mint with `shield_outcomes.label_dead_at_24h`. Without probes the label
stays `UNDETERMINED` (`NO_TERMINAL_LIQUIDITY`); with them it is `DEAD` or `ALIVE` as the pool says.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from apex import meme_shield as shield
from apex.meme_desk import feed_frame_bridge as bridge
from apex.meme_desk import shield_outcomes as outcomes

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
DRIVER = r"""
import { pathToFileURL } from "node:url";
const [root, frameJson, feed, stateRoot, mode] = process.argv.slice(1);
const { SolanaLaserstreamRelay } = await import(pathToFileURL(root + "/deploy/solana_laserstream_relay.mjs").href);
const frame = JSON.parse(frameJson);
const t0 = frame.launch.at.ms;
let now = frame.decision.ms;
const pool = async ({ dueMs }) => ({
  slot: frame.decision.slot + Math.floor((dueMs - t0) / 400), receivedMs: dueMs + 250,
  liquidity: { fdvLamports: mode === "dead" ? "1000" : "400000000000000", realLamports: mode === "dead" ? "0" : "55000000000000" },
  holders: { balances: Array.from({ length: mode === "dead" ? 3 : 25 }, (_, i) => ["h" + i, String(1000 + i)]), excluded: [] },
});
const relay = new SolanaLaserstreamRelay({ root, stateRoot, memeFeedPath: feed, feedDurability: "sync-fsync",
  nowFn: () => now, env: {}, ...(mode === "none" ? {} : { calibrationProbePool: pool }) });
const first = relay.ingestMemeFrame(frame);
if (!first.ok) throw new Error(first.reason + " " + first.detail);
now = t0 + 24 * 3_600_000;
const run = await relay.runCalibrationProbes();
console.log(JSON.stringify({ run, calibration: relay.getStatus().calibration }));
"""


def _drive(tmp_path: Path, mode: str):
    feed = tmp_path / f"feed_{mode}.jsonl"
    frame = bridge.encode_frame(shield.build_clean_launch_fixture())
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", DRIVER, ROOT.as_posix(), json.dumps(frame), feed.as_posix(),
         (tmp_path / f"state_{mode}").as_posix(), mode],
        capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    frames = bridge.read_feed(feed).frames
    launch = frames[0].view.launch
    tape = [event for frame in frames for event in frame.view.events]
    label = outcomes.label_dead_at_24h(launch, tape, as_of_ms=launch.at.ms + outcomes.HORIZON_MS)
    return json.loads(proc.stdout.strip().splitlines()[-1]), frames, label


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_without_probes_the_label_stays_undetermined(tmp_path):
    report, frames, label = _drive(tmp_path, "none")
    assert report["run"] is None and report["calibration"] is None and len(frames) == 1
    assert label.status == outcomes.UNDETERMINED and "NO_TERMINAL_LIQUIDITY" in label.reasons


@pytest.mark.skipif(NODE is None, reason="node not installed")
@pytest.mark.parametrize("mode,status,reasons", (
    ("alive", outcomes.ALIVE, set()),
    ("dead", outcomes.DEAD, {"LIQUIDITY_DRAINED", "PRICE_COLLAPSE", "HOLDERS_GONE"}),
))
def test_probe_frames_decode_and_make_the_label_determinate(tmp_path, mode, status, reasons):
    report, frames, label = _drive(tmp_path, mode)
    assert report["run"]["emitted"] == 2 and report["calibration"]["pending"] == 0
    assert len(frames) == 3  # launch frame + two probe frames, all through the bridge's strict decoder
    probe_events = [e for f in frames[1:] for e in f.view.events]
    assert {type(e) for e in probe_events} == {shield.Liquidity, shield.Holders}
    horizon = frames[0].view.launch.at.ms + outcomes.HORIZON_MS
    assert all(e.available.ms <= horizon for e in probe_events)
    assert label.status == status and set(label.reasons) == reasons
    assert len(label.evidence) >= 2
