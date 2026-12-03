"""Wave 58 PR-B9 (lane-b): Solana full-live Ed25519 signer + Jito sendBundle for sol_jito_bot and meme_jito_bot.

Neutral gate over the two Lane B bot folders: both Node unit suites pass (signer, broadcaster, armed runtimes), the
M2 meme signal flows end to end through simulation, signing and a mocked Jito sendBundle, Drift is refused before
signing, every live flag ships "0", the disarmed default never builds a live path, the runners themselves contain no
signing / broadcast call, and every relative import of the live code stays inside Lane B.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

SOL = ROOT / "sol_jito_bot"
MEME = ROOT / "meme_jito_bot"
LIVE_MODULES = (
    "sol_jito_bot/sol_live_tx_signer.mjs",
    "sol_jito_bot/jito_bundle_broadcaster.mjs",
    "sol_jito_bot/sol_live_executor.mjs",
    "meme_jito_bot/meme_live_executor.mjs",
)
RUNNERS = ("sol_jito_bot/sol_jito_runner.mjs", "meme_jito_bot/meme_jito_runner.mjs")
DRIFT = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not re.search(r"(?:RPC|URL|KEY|TOKEN|SECRET|PASSWORD|MNEMONIC|ARMED|KEYPAIR)", k, re.IGNORECASE)
        and k != "NODE_TEST_CONTEXT"
    }
    env.update(extra or {})
    return env


def _node(args: list[str], *, extra: dict[str, str] | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [NODE, *args], cwd=ROOT, env=_clean_env(extra), capture_output=True, text=True, encoding="utf-8", timeout=timeout
    )


def _suite(folder: Path) -> subprocess.CompletedProcess:
    files = sorted(str(p.relative_to(ROOT)) for p in (folder / "test" / "unit").glob("*.test.mjs"))
    assert files, folder
    return _node(["--test", "--test-reporter=tap", *files])


@pytest.fixture(scope="module")
def sol_suite() -> subprocess.CompletedProcess:
    return _suite(SOL)


@pytest.fixture(scope="module")
def meme_suite() -> subprocess.CompletedProcess:
    return _suite(MEME)


def _tap_ok(proc: subprocess.CompletedProcess, title_fragment: str) -> bool:
    return any(line.startswith("ok ") and title_fragment in line for line in proc.stdout.splitlines())


@needs_node
def test_sol_jito_node_suite_passes_including_wave58_signer(sol_suite):
    assert sol_suite.returncode == 0, sol_suite.stdout[-4000:] + sol_suite.stderr[-2000:]
    assert re.search(r"^# fail 0$", sol_suite.stdout, re.MULTILINE)
    for title in (
        "PDA derivation reproduces all 8 public Jito tip accounts",
        "Ed25519 signer matches RFC 8032 test 1",
        "atomic KLend flash arb: exact v0 header",
        "Hard Line 5: Drift in a program id, account, ALT key, unreferenced ALT entry",
        "durable journal BEFORE sendBundle",
        "restart: lookup first, never blindly resend",
        "lookup-first: unreconciled entry past lastValidBlockHeight + 32 is never resent before reconcile()",
        "concurrency: overlapping submit() calls for the same intentKey serialize",
        "reconcile: processed status stays pending",
        "armed preflight refuses cleanly",
        "exclusive signer lock state/paper/.signer_lock_sol_<pubkey>.lock",
        "gas telemetry: exact lamports string + gasObservedAtMs only while fresh",
    ):
        assert _tap_ok(sol_suite, title), title


@needs_node
def test_meme_jito_node_suite_passes_and_m2_is_preserved_end_to_end(meme_suite):
    assert meme_suite.returncode == 0, meme_suite.stdout[-4000:] + meme_suite.stderr[-2000:]
    assert re.search(r"^# fail 0$", meme_suite.stdout, re.MULTILINE)
    assert _tap_ok(meme_suite, "M2 preserved: decoded frame -> M2 entry_intent -> simulate(sigVerify)")
    assert _tap_ok(meme_suite, "max-hold exit is reduce-only and still runs under HALT")
    assert _tap_ok(meme_suite, "exit safety: simulate/guard refusal leaves position OPEN")
    assert _tap_ok(meme_suite, "concurrency: overlapping tick() calls on a half take-profit exit serialize")
    assert _tap_ok(meme_suite, "reconcile: processed exit keeps position PENDING_EXIT")
    assert _tap_ok(meme_suite, "M2 disables at equal medians")  # the pre-existing M2 strategy test still passes


def test_m2_and_competitive_tip_logic_are_untouched_in_source():
    snipe = (MEME / "snipe_and_copy.mjs").read_text(encoding="utf-8")
    assert "signal('M2', view.launch.ref" in snipe and "speedQualified" in snipe
    runner = (MEME / "meme_jito_runner.mjs").read_text(encoding="utf-8")
    assert "pending.strategy === 'M2'" in runner and "row.position?.signal.strategy === 'M2'" in runner
    live = (MEME / "meme_live_executor.mjs").read_text(encoding="utf-8")
    assert 'action?.kind === "entry_intent"' in live, "every entry intent (any strategy) goes live when armed"
    assert "calibrateTip(" in live and "maxTipLamports" in live


def test_drift_is_hard_blocked_before_signing_in_the_live_builder():
    src = (SOL / "sol_live_tx_signer.mjs").read_text(encoding="utf-8")
    body = src[src.index("export function buildSignedV0Transaction"):]
    assert body.index("assertNoDrift(") < body.index("validateAtomicLayout(") < body.index("s.sign(messageBytes)")
    assert "messageBytes.includes(DRIFT_BYTES)" in body
    assert DRIFT in (SOL / "sol_rpc_safety.mjs").read_text(encoding="utf-8")
    for rel in LIVE_MODULES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "isBlockedProtocol" in text or "DriftBlockedError" in text or "assertNoDrift" in text, rel


def test_every_live_flag_ships_disarmed():
    sol_env = (SOL / "env.example").read_text(encoding="utf-8")
    meme_env = (MEME / "env.example").read_text(encoding="utf-8")
    assert re.search(r"^SOL_JITO_LIVE_ARMED=0$", sol_env, re.MULTILINE)
    assert re.search(r"^MEME_JITO_LIVE_ARMED=0$", meme_env, re.MULTILINE)
    armed_true = re.compile(r"^\s*(?:export\s+)?[A-Z][A-Z0-9_]*_ARMED\s*=\s*['\"]?(?:1|true)\b", re.IGNORECASE | re.MULTILINE)
    assert not armed_true.search(sol_env) and not armed_true.search(meme_env)
    for rel in (*LIVE_MODULES, *RUNNERS):
        code = (ROOT / rel).read_text(encoding="utf-8")
        assert not re.search(r"\b[A-Z][A-Z0-9_]*_ARMED\b\s*(?:\?\?|\|\|)\s*(?:true\b|1\b|['\"]1['\"])", code), rel
        assert not re.search(r"\b(?:const|let|var)\s+[A-Z][A-Z0-9_]*_ARMED\s*=(?!=)\s*(?:true\b|1\b|['\"]1['\"])", code), rel
    broadcaster = (SOL / "jito_bundle_broadcaster.mjs").read_text(encoding="utf-8")
    assert 'if (raw === undefined || raw === "0") return false;' in broadcaster
    assert 'if (raw === "1") return true;' in broadcaster


def test_runners_never_sign_or_broadcast_themselves():
    for rel in RUNNERS:
        text = (ROOT / rel).read_text(encoding="utf-8")
        code = re.sub(r"//[^\n]*", "", re.sub(r"/\*[\s\S]*?\*/", "", text))
        for forbidden in ("sendBundle(", "sendTransaction(", "signTransaction(", "crypto.sign(", "eth_sendRawTransaction"):
            assert forbidden not in code, (rel, forbidden)
        assert "readLiveArmFlag(" in code and "deriveScannerEnv(" in code, rel


_REL_REF = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*(['"`])(\.\.?/[^'"`]+)\1|(['"`])(\.\.?/[^'"`\s]+?\.(?:mjs|cjs|js))\3""")


def test_live_code_imports_stay_inside_lane_b():
    for folder in (SOL, MEME):
        for path in folder.rglob("*.mjs"):
            rel = path.relative_to(ROOT).as_posix()
            if "/test/" in f"/{rel}" or ".test." in path.name:
                continue
            for m in _REL_REF.finditer(path.read_text(encoding="utf-8")):
                spec = m.group(2) or m.group(4)
                target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
                assert LG.is_lane_b(target), (rel, target)
    for rel in LIVE_MODULES:
        text = (ROOT / rel).read_text(encoding="utf-8")
        for spec in re.findall(r"""^\s*import\s[^;]*?from\s+["']([^"']+)["']""", text, re.MULTILINE):
            assert spec.startswith(("node:", "./", "../")), (rel, spec)
        assert LG.is_lane_b(rel)


@needs_node
def test_disarmed_default_cli_runs_shadow_only_and_armed_without_config_exits_2(tmp_path):
    sol_dir = tmp_path / "sol"
    meme_dir = tmp_path / "meme"
    shadow = _node(["sol_jito_bot/sol_jito_runner.mjs", "--sample", "--state-dir", str(sol_dir)], timeout=120)
    assert shadow.returncode == 0, shadow.stderr
    status = json.loads((sol_dir / "keeper_status.json").read_text(encoding="utf-8"))
    assert status["mode"] == "DISARMED_DRY_RUN_ONLY" and status["liveArmed"] is False and status["broadcastsAttempted"] == 0
    assert "gas_balance_base_units" not in status
    meme = _node(["meme_jito_bot/meme_jito_runner.mjs", "--sample", "--state-dir", str(meme_dir)], timeout=120)
    assert meme.returncode == 0, meme.stderr
    sample = json.loads((meme_dir / "keeper_status.sample.json").read_text(encoding="utf-8"))
    assert sample["liveArmed"] is False and sample["liveOrderCapable"] is False
    assert any(a.get("strategy") for a in sample["sampleActions"])

    for script, key, state in (
        ("sol_jito_bot/sol_jito_runner.mjs", "SOL_JITO_LIVE_ARMED", tmp_path / "sol_armed"),
        ("meme_jito_bot/meme_jito_runner.mjs", "MEME_JITO_LIVE_ARMED", tmp_path / "meme_armed"),
    ):
        armed = _node([script, "--once", "--state-dir", str(state)], extra={key: "1"}, timeout=120)
        assert armed.returncode == 2, (script, armed.stdout, armed.stderr)
        assert "ARMED PREFLIGHT REFUSED" in armed.stdout + armed.stderr
        assert not (state / "keeper_status.json").exists()
        ambiguous = _node([script, "--once", "--state-dir", str(state)], extra={key: "true"}, timeout=120)
        assert ambiguous.returncode == 2
