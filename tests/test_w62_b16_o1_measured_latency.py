"""W62 B16 (W61_LIQ_LANE_B_GAPS B2): the keepers' measured-latency file feeds the O1 shadow log as MEASURED_EXTERNAL.

Cross-language contract: node writes the file with `keepers_evm/o1_measured_latency.mjs`; the Lane A reader
`o1_liquidation_shadow_log.measure_latency` relabels only the keys it was given and keeps every other input ASSUMED.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from apex.liq_desk.o1_liquidation_shadow_log import O1LogConfig, measure_latency

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

SCRIPT = """
import { updateO1LatencyFile } from "./keepers_evm/o1_measured_latency.mjs";
const [fp, n] = process.argv.slice(1);
const add = { detect_ms: Array.from({ length: Number(n) }, (_, i) => ({ ms: 40 + i, what: "contract" })) };
const res = updateO1LatencyFile(fp, { chain: "ethereum", nowMs: 1764806400000, add });
if (!res.ok) process.exit(3);
"""


IDLE_SCRIPT = """
import { recordO1ScanLatency } from "./keepers_evm/keeper_runner.mjs";
const [dir] = process.argv.slice(1);
for (let i = 0; i < 20; i++) recordO1ScanLatency(dir, { curve_pegkeeper_v2: { ms: 4, simulated: false } }, 1764806400000 + i);
"""


def _write(tmp_path: Path, n: int) -> dict:
    fp = tmp_path / "o1_measured_latency_ethereum.json"
    subprocess.run([NODE, "--input-type=module", "-e", SCRIPT, str(fp), str(n)], cwd=ROOT, check=True, timeout=60)
    return json.loads(fp.read_text(encoding="utf-8"))


def _lat(overrides: dict) -> dict:
    rpc = SimpleNamespace(rtts_ms=[])
    hdr = {"timestamp": hex(1_764_806_400)}
    return measure_latency(rpc, hdr, 1_764_806_400_500, O1LogConfig(), overrides)


def test_enough_samples_relabel_detect_ms_measured(tmp_path: Path) -> None:
    doc = _write(tmp_path, 10)
    lat = _lat(doc)
    assert lat["detect_ms"] == {"ms": 48, "source": "MEASURED_EXTERNAL"}          # nearest-rank p90 of 40..49
    assert lat["builder_cutoff_ms"]["source"] == "ASSUMED"
    assert lat["submit_ms"]["source"] == "ASSUMED"                                  # never claimed by the keepers


def test_too_few_samples_leave_o1_assumed(tmp_path: Path) -> None:
    doc = _write(tmp_path, 3)
    assert "detect_ms" not in doc
    assert _lat(doc)["detect_ms"] == {"ms": O1LogConfig().detect_ms_assumed, "source": "ASSUMED"}


def test_idle_scan_proxy_is_never_read_by_o1(tmp_path: Path) -> None:
    """P1-b: idle whole-scan wall time (one multicall) is written as `detect_ms_proxy_scan`, which O1 ignores."""
    subprocess.run([NODE, "--input-type=module", "-e", IDLE_SCRIPT, str(tmp_path)], cwd=ROOT, check=True, timeout=60)
    doc = json.loads((tmp_path / "o1_measured_latency_ethereum.json").read_text(encoding="utf-8"))
    assert doc["detect_ms_proxy_scan"] == 4
    assert "detect_ms" not in doc
    assert _lat(doc)["detect_ms"] == {"ms": O1LogConfig().detect_ms_assumed, "source": "ASSUMED"}
