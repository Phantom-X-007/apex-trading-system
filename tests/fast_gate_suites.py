"""Fast Gate's Wave 58+ pytest suites, discovered at run time.

`python tests/fast_gate_suites.py [--shard I/N]` prints one path per line: every tests/test_waveNN_*.py and tests/test_wNN_*.py with NN >= 58,
minus the reasoned EXEMPT entries, plus the non-wave-named suites pinned to the same step. The "Wave 58+ live money-path suite"
step of .github/workflows/tests.yml runs exactly that list, so a new Wave 58+ test file is gated by Fast Gate the moment it lands
and an ordinary Lane A PR never has to edit `.github/` (Lane B) to add one. It exits non-zero on an empty list or a missing
MUST_RUN suite, so the step fails closed. tests/test_fast_gate_coverage.py pins the rules (reasons, MUST_RUN, Lane B exemptions).
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WAVE_FLOOR = 58
WAVE_FILE = re.compile(r"^test_w(?:ave)?(\d+)_(.+)\.py$")

# Wave 58+ suites left to the weekly full suite. Each reason starts with "playwright:" (needs a browser) or "slow:" (an
# offline benchmark/soak). A suite that tests Lane B code (lane_b_targets() is non-empty) may be exempted only for a browser.
EXEMPT: dict[str, str] = {
    "tests/test_wave59_ui_stage1_fleet_panel.py": "playwright: rendered Stage 1 fleet panel (browser suites stay weekly)",
    "tests/test_wave61_live_stack_status_panel.py": "playwright: rendered UI panel (browser suites stay weekly)",
    "tests/test_wave62_desk_feeds_panel.py": "playwright: rendered desk feeds panel (browser suites stay weekly)",
    "tests/test_w65_soak_full_window_gate.py": "slow: Lane A 24h soak-gate replay (~25 s), imports no Lane B module",
}

# Suites without a wave number in their name that run in the same step.
EXTRA: tuple[str, ...] = (
    "tests/test_couplings_and_telegram_killswitch.py",
)

# W65 audit R-006/R-029: the suites the independent audit named (live signers, kill switch, readiness doctor). A planted break in
# the three signer files reached zero Fast Gate outputs while these caught it. Each must be in suites() and never in EXEMPT.
MUST_RUN: tuple[str, ...] = (
    # R-006 live signers (EVM, Solana, Sui)
    "tests/test_wave58_evm_live_signers.py",
    "tests/test_wave58_solana_live_signers.py",
    "tests/test_wave58_sui_live_signer.py",
    "tests/test_wave62_live_signers_hardening.py",
    # R-006 kill switch (Telegram, phone, GLOBAL_HALT)
    "tests/test_couplings_and_telegram_killswitch.py",
    "tests/test_wave59_stage1_telemetry_and_killswitch.py",
    "tests/test_wave62_phone_killswitch_replay_diskfull.py",
    # R-029 readiness doctor
    "tests/test_wave59_full_app_readiness_doctor.py",
    "tests/test_wave62_readiness_doctor.py",
)


def wave_files(root: Path | None = None) -> list[str]:
    """Every tests/test_waveNN_*.py / tests/test_wNN_*.py with NN >= WAVE_FLOOR, sorted, as repo-relative posix paths."""
    base = (root or ROOT) / "tests"
    out = []
    for path in sorted(base.glob("test_w*.py")):
        m = WAVE_FILE.match(path.name)
        if m and int(m.group(1)) >= WAVE_FLOOR:
            out.append(f"tests/{path.name}")
    return out


def suites(root: Path | None = None) -> list[str]:
    """The Wave 58+ step's pytest arguments: discovered wave files minus EXEMPT, then EXTRA."""
    found = [t for t in wave_files(root) if t not in EXEMPT]
    return found + [t for t in EXTRA if t not in found]


WEIGHTS_FILE = ROOT / "tests" / "fast_gate_weights.json"
DEFAULT_WEIGHT_S = 3.0   # a file with no recorded weight


def _weights(root: Path | None = None) -> dict[str, float]:
    path = (root or ROOT) / "tests" / "fast_gate_weights.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))["seconds"]
        return {str(k): float(v) for k, v in data.items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}   # missing or corrupt weights only unbalance the shards; they never drop a suite


def shard(tests: list[str], index: int, count: int, weights: dict[str, float] | None = None) -> list[str]:
    """The `index`-th (1-based) of `count` shards of `tests`: longest-processing-time-first onto the lightest shard.

    Deterministic (ties broken by path) and a true partition: the union of the shards is `tests` and no file is in two shards,
    whatever the weights say. tests/test_fast_gate_coverage.py pins that.
    """
    if count < 1 or not 1 <= index <= count:
        raise ValueError(f"shard {index}/{count} is out of range")
    w = _weights() if weights is None else weights
    loads = [0.0] * count
    bins: list[list[str]] = [[] for _ in range(count)]
    for t in sorted(tests, key=lambda t: (-w.get(t, DEFAULT_WEIGHT_S), t)):
        i = loads.index(min(loads))
        bins[i].append(t)
        loads[i] += w.get(t, DEFAULT_WEIGHT_S)
    return sorted(bins[index - 1])


def junit_file_seconds(junit_xml: Path) -> dict[str, float]:
    """Seconds per test FILE from a pytest --junitxml report (summed over its tests). CI prints this per shard so the weights in
    tests/fast_gate_weights.json can be refreshed from real runner timings (`--junit-summary FILE`)."""
    import xml.etree.ElementTree as ET

    out: dict[str, float] = {}
    for tc in ET.parse(junit_xml).getroot().iter("testcase"):
        parts = (tc.get("classname") or "").split(".")
        if len(parts) >= 2 and parts[0] == "tests":
            key = f"tests/{parts[1]}.py"
            out[key] = out.get(key, 0.0) + float(tc.get("time") or 0.0)
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def _lane_guard():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts import check_lane_guard

    return check_lane_guard


def _module_paths(module: str) -> list[str]:
    parts = module.split(".")
    return ["/".join(parts) + ".py", "/".join(parts) + "/__init__.py", "/".join(parts) + "/"]


def _call_name(node: ast.Call) -> str:
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _div_operands(node: ast.expr) -> list[ast.expr]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _div_operands(node.left) + _div_operands(node.right)
    return [node]


def lane_b_targets(test: str, root: Path | None = None, _seen: set[str] | None = None) -> list[str]:
    """Lane B paths (LANE_B_EXACT / LANE_B_PREFIXES in scripts/check_lane_guard.py) a test file exercises.

    Read from the AST only, so the answer is deterministic: the modules it imports (`import`, `from ... import`, at any depth,
    `import_module("...")`, and transitively through any tests.* module it imports) and the paths it builds from string
    literals (`ROOT / "keepers_evm" / ...`, `Path("deploy/fleet_supervisor.mjs")`), which is how the node-driving suites reach
    the bot folders. A string that is only compared against (a forbidden-import list, a sleeve name) is not a target.
    """
    lg = _lane_guard()
    base = root or ROOT
    seen = _seen if _seen is not None else set()
    if test in seen:
        return []
    seen.add(test)
    path = base / test
    if not path.is_file():
        return []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=test)
    hits: set[str] = set()
    nested: list[str] = []

    def module(name: str) -> None:
        if name.startswith("tests."):
            nested.append(name.replace(".", "/") + ".py")
        hits.update(p for p in _module_paths(name) if lg.is_lane_b(p))

    def fs_path(parts: list[str]) -> None:
        p = lg.normalize_path("/".join(parts)).rstrip("/")
        if p and (lg.is_lane_b(p) or lg.is_lane_b(p + "/")):
            hits.add(p)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            module(node.module)
            for alias in node.names:
                module(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str):
            name = _call_name(node)
            if name in {"import_module", "__import__"}:
                module(node.args[0].value)
            elif name in {"Path", "PurePath", "PurePosixPath"}:
                fs_path([node.args[0].value])
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = [o.value for o in _div_operands(node) if isinstance(o, ast.Constant) and isinstance(o.value, str)]
            if parts:
                fs_path(parts)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "/" in node.value \
                and len(node.value) < 200 and not re.search(r"\s", node.value):
            # A repo-relative path to an existing Lane B file, e.g. a `_src("keepers_evm/keeper_runner.mjs")` helper argument.
            rel = lg.normalize_path(node.value)
            if lg.is_lane_b(rel) and (base / rel).is_file():
                hits.add(rel)
    for child in nested:
        hits.update(lane_b_targets(child, base, seen))
    return sorted(hits)


def main(argv: list[str] | None = None) -> int:
    args = list(argv or [])
    which = None
    if len(args) == 2 and args[0] == "--junit-summary":
        print(json.dumps({k: round(v, 1) for k, v in junit_file_seconds(Path(args[1])).items()}))
        return 0
    if args:
        m = args[0] == "--shard" and len(args) == 2 and re.fullmatch(r"(\d+)/(\d+)", args[1])
        if not m:
            print("usage: fast_gate_suites.py [--shard I/N]", file=sys.stderr)
            return 2
        which = (int(m.group(1)), int(m.group(2)))
    found = suites()
    missing = [t for t in MUST_RUN if t not in found or not (ROOT / t).is_file()]
    if not found or missing:
        print(f"fast_gate_suites: empty suite list or missing audit suites: {', '.join(missing) or '(none found)'}",
              file=sys.stderr)
        return 1
    if which is not None:
        try:
            found = shard(found, *which)
        except ValueError as exc:
            print(f"fast_gate_suites: {exc}", file=sys.stderr)
            return 2
        if not found:
            print(f"fast_gate_suites: shard {which[0]}/{which[1]} is empty", file=sys.stderr)
            return 1
    # Bytes with LF endings on every OS, so `mapfile -t` never keeps a trailing CR on a path.
    sys.stdout.buffer.write(("\n".join(found) + "\n").encode("utf-8"))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
