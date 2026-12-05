"""Wave 58 PR-B8 (lane-b) — EVM EOA / ApexAtomicFlashExecutorV3 live signers across the 5 Stage 1 EVM bots.

Neutral gate test (offline, no network):
  * every bot's Node unit suite passes (including the new wave58 live-signer suites, which drive the armed paths
    end to end against an in-memory chain + private relay);
  * every bot ships strictly disarmed (`<KEY>=0` in env.example, never `<KEY>=1`);
  * every runner refuses `<KEY>=1` without a complete live preflight with exit 2 and LIVE_ARMED_REFUSED, before any
    state is written;
  * the shared signer / encoder are zero-dependency (node: built-ins only) and every relative import of the 5 folders'
    live code stays inside Lane B.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
has_node = pytest.mark.skipif(NODE is None, reason="node binary is not installed")

BOTS = (
    # folder, armed key, env prefix, runner
    ("keepers_evm", "KEEPER_LIVE_ARMED", "KEEPER", "keeper_runner.mjs"),
    ("evm_hidden_edges_bot", "HIDDEN_EDGES_LIVE_ARMED", "HIDDEN_EDGES", "hidden_edges_runner.mjs"),
    ("univ4_fluid_bot", "UNIV4_FLUID_LIVE_ARMED", "UNIV4_FLUID", "univ4_fluid_runner.mjs"),
    ("oracle_rebase_bot", "ORACLE_REBASE_LIVE_ARMED", "ORACLE_REBASE", "oracle_rebase_runner.mjs"),
    ("stablecoin_depeg_bot", "STABLE_DEPEG_LIVE_ARMED", "STABLE_DEPEG", "depeg_runner.mjs"),
)
ARMED_KEYS = [b[1] for b in BOTS] + ["APEX_FLEET_LIVE_ARMED", "APEX_MEV_LIVE_ARMED"]
_SENSITIVE_ENV_RE = re.compile(r"(?:RPC|URL|KEY|TOKEN|SECRET|PASSWORD|PASSPHRASE|MNEMONIC|ARMED|RELAY|SEQUENCER|EXECUTOR)", re.I)
_JS_SPEC_RE = re.compile(r"""(?:\bfrom|\bimport|\brequire)\s*\(?\s*(['"`])(\.\.?/[^'"`]+)\1""")


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "NODE_TEST_CONTEXT" and not _SENSITIVE_ENV_RE.search(k)}
    for key in ARMED_KEYS:
        env[key] = "0"
    env.update(extra)
    return env


def _suite_files(folder: str) -> list[str]:
    files = sorted((ROOT / folder / "test" / "unit").glob("*.test.mjs"))
    assert files, f"{folder} has no Node unit suites"
    return [str(f) for f in files]


@has_node
@pytest.mark.parametrize("folder", [b[0] for b in BOTS])
def test_bot_node_suites_pass_including_live_signer_suites(folder: str) -> None:
    files = _suite_files(folder)
    assert any("wave58" in Path(f).name and "live" in Path(f).name for f in files), f"{folder} lacks its wave58 live-signer suite"
    proc = subprocess.run(
        [NODE, "--test", "--test-reporter=tap", *files], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        env=_clean_env({}), timeout=900, check=False,
    )
    tail = (proc.stdout or "")[-4000:] + (proc.stderr or "")[-2000:]
    assert proc.returncode == 0, tail
    assert re.search(r"^# fail 0$", proc.stdout, re.M), tail
    passed = int(re.search(r"^# pass (\d+)$", proc.stdout, re.M).group(1))
    assert passed > 0


@pytest.mark.parametrize("folder,armed_key,prefix", [(b[0], b[1], b[2]) for b in BOTS])
def test_env_example_ships_strictly_disarmed(folder: str, armed_key: str, prefix: str) -> None:
    text = (ROOT / folder / "env.example").read_text(encoding="utf-8")
    assert re.search(rf"^{re.escape(armed_key)}=0\s*$", text, re.M), f"{folder}/env.example must ship {armed_key}=0"
    assert not re.search(rf"^{re.escape(armed_key)}\s*=\s*['\"]?(?:1|true)\b", text, re.M | re.I)
    assert not re.search(r"^[A-Z0-9_]*_ARMED\s*=\s*['\"]?(?:1|true)\b", text, re.M | re.I), "no armed default of any kind"
    assert not re.search(r"(PRIVATE_KEY|SECRET|MNEMONIC|SEED)\s*=\s*\S", text), "no key material, only *_PRIVATE_KEY_FILE paths in comments"
    assert not re.search(r"0x[0-9a-fA-F]{64}", text)
    assert f"{prefix}_RELAYS_1=" in text and f"{prefix}_LIVE_RPC_URLS_1=" in text


@has_node
@pytest.mark.parametrize("folder,armed_key,prefix,runner", BOTS)
def test_runner_refuses_armed_without_complete_preflight(tmp_path: Path, folder: str, armed_key: str, prefix: str, runner: str) -> None:
    state = tmp_path / "state"
    extra = {
        armed_key: "1",
        # explicit empty key variables: a local untracked .env can never fill them in for this test
        f"{prefix}_PRIVATE_KEY_FILE": "", f"{prefix}_PRIVATE_KEY": "",
        "APEX_EVM_OPERATOR_PRIVATE_KEY_FILE": "", "APEX_EVM_OPERATOR_PRIVATE_KEY": "",
    }
    proc = subprocess.run(
        [NODE, str(ROOT / folder / runner), "--once", "--state-dir", str(state)], cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", env=_clean_env(extra), timeout=120, check=False,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 2, out[-2000:]
    assert "LIVE_ARMED_REFUSED" in out, out[-2000:]
    assert not (state / "keeper_status.json").exists()
    assert not list(tmp_path.rglob(".signer_lock_*")), "no signer lock without a key"


def test_shared_signer_and_encoder_are_zero_dependency() -> None:
    for name in ("evm_live_signer.mjs", "executor_v3_encoder.mjs"):
        src = (ROOT / "keepers_evm" / name).read_text(encoding="utf-8")
        specs = re.findall(r"""^\s*import\b[^;]*?from\s+["']([^"']+)["']""", src, re.M)
        assert specs, name
        for spec in specs:
            assert spec.startswith(("node:", "./")), f"{name} imports {spec}"
        assert "child_process" not in src and "require(" not in src
    pkg = (ROOT / "keepers_evm" / "package.json").read_text(encoding="utf-8")
    assert '"dependencies"' not in pkg


def test_live_code_imports_stay_inside_lane_b() -> None:
    all_bot_files: list[str] = []
    for folder, *_ in BOTS:
        assert LG.is_lane_b(f"{folder}/x.mjs"), folder
        for p in sorted((ROOT / folder).rglob("*")):
            if p.is_file():
                all_bot_files.append(p.relative_to(ROOT).as_posix())
        for path in sorted((ROOT / folder).rglob("*.mjs")):
            rel = path.relative_to(ROOT).as_posix()
            if "/test/" in f"/{rel}" or ".test." in path.name:
                continue
            for _q, spec in _JS_SPEC_RE.findall(path.read_text(encoding="utf-8", errors="replace")):
                target = os.path.normpath(os.path.join(os.path.dirname(rel), spec)).replace("\\", "/")
                assert LG.is_lane_b(target), f"{rel} imports non-Lane-B {target}"
    eval_res = LG.evaluate_paths(all_bot_files, pr_labels=["lane-b"], require_lane_b_label=True)
    assert eval_res["ok"] is True
    assert eval_res["verdict"] == "PASS_LANE_B"
    assert eval_res["lane_a_files"] == []
    # the four other bots reach the shared signer through ../keepers_evm (Lane B), never through a Lane A path
    for folder in ("evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot"):
        live_srcs = "".join(p.read_text(encoding="utf-8") for p in (ROOT / folder).glob("*_live_plans.mjs"))
        assert "../keepers_evm/executor_v3_encoder.mjs" in live_srcs, folder


def test_keeper_runner_dry_run_plane_constant_is_unchanged() -> None:
    # the disarmed scan plane's broadcast guard keeps its Lane A constant; live sends exist only in the armed session
    src = (ROOT / "keepers_evm" / "keeper_runner.mjs").read_text(encoding="utf-8")
    assert "export const LIVE_BROADCAST_CAPABLE = false;" in src
    assert "resolveLiveArming(env, keeperLiveSpec(env))" in src
