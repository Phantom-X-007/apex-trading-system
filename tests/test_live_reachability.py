"""AST check of the Lab vs. Live execution boundary (what it proves: no undisguised route, by import or by a child process the
live code or launchers start with a literal `-c`/`-m`, from the entry points below into offline research, and no dynamic code or
dynamic import that would hide one; it does not prove what the reached code computes. tests/test_live_signal_pins.py pins that for
the functions it names, run from here by test_live_signal_pins_hold_in_this_gate with that file's bytes pinned (PINS_TEST_SHA256)).

Derives live reachability directly from the Python import graph starting at the
real order-flow entry points rather than trusting agent-authored prose tags:
  - `apex/live/mainnet.py`, `apex/live/stack_testnet.py` (exchange execution loops)
  - `apex/live/fast_watch.py` (fast testnet watch/exit loop)
  - `scripts/fund_tick.py` (scheduled fund tick). Scripts are not packages: their
    `import apex...` / `from apex...` imports resolve against the repo root the same way.
  - `scripts/hl_tick.py` (the server's order process: paper plus the testnet copy), `deploy/mainnet_start.py` (the compose
    mainnet service, which becomes `python -m apex.live.mainnet`) and `apex/live/twin_exec.py` (paper twin executor), R-008.
  - Every child a walked module starts with a literal `python -c "<code>"` (its apex imports) or `-m <module>` is walked too, and
    every apex/scripts/deploy target a launcher (`*.bat`, `deploy/*`, `scripts/*.ps1|.sh`) starts must be an entry point, already
    in the graph, or a reviewed non-order process in `NON_ORDER_LAUNCH_TARGETS`.
  - NOT `scripts/run_master_all_stacks.py`: it is the paper-only research daemon that drives the
    offline engines (live=False everywhere, and stack_exec.hourly(omni=True, env={}) so no testnet
    copy). Importing research there is its job; test_master_runner_stays_paper_only pins that.
Every resolved module also pulls in its parent package `__init__.py` files, because
Python executes them on import.

Fails immediately when:
  1. Any offline research module (`apex/strategies/*`, `apex/options/*`, `apex/alpha/*`
     outside the reviewed `OFFLINE_PREFIX_ALLOWLIST`) or offline OMS twin silently
     enters the live import graph.
  2. Any unreachable module declares top-level `LIVE_ORDER_CAPABLE = True`.
  3. Any live-reachable module claims top-level `LIVE_ORDER_CAPABLE = False`
     or `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`.
  4. Any live-reachable module makes a dynamic import (`importlib.import_module`,
     `__import__`, `find_spec` / `module_from_spec` / `exec_module`, `runpy`) whose exact
     call is not in `DYNAMIC_IMPORT_ALLOWLIST`. String-literal `apex...` targets and the
     targets an allowlisted call declares are followed in the graph, so rules 1-3 still
     apply to whatever they load.
  5. Any live-reachable module uses dynamic code (`exec`, `eval`, `compile`, `__import__` or
     `__builtins__` other than as a rule-4 call, `getattr`/`vars`/`__dict__` on `importlib`,
     `runpy`, `builtins` or `pkgutil`, or a string subscript/getattr naming one of those builtins).
     Rule 5 is a static tripwire for undisguised spellings, not a sandbox: Python has other ways to run or import code chosen at run
     time (e.g. pickle, ctypes, a code object built by hand, a module object fetched through sys.modules), and it does not look for them.
  6. A launcher starts an apex/scripts/deploy target that is not walked and not reviewed (`-m mod`, a `.py` path, a `-c` string, or
     any bare dotted module token outside an inline comment, such as a YAML block-list `command:`).

Scope limit: `apex/app/*` is deliberately NOT an entry point. The UI server imports
research modules lazily inside request handlers to render offline panels; that is
legitimate and would drown this proof. App modules that an entry point above imports
(e.g. `scripts/fund_tick.py -> apex/app/data.py`) ARE in the graph and are checked.
The app's own order authority lives in `apex/app/controls.py`, which is Lane B in
`scripts/check_lane_guard.py`.
"""
from __future__ import annotations

import ast
import functools
import hashlib
import json
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]

LIVE_ENTRY_POINTS: Tuple[str, ...] = (
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/fast_watch.py",
    "scripts/fund_tick.py",
    "scripts/hl_tick.py",          # R-008: deploy/compose.yml's order process (stack_exec/hl_core_exec passes, the testnet copy)
    "deploy/mainnet_start.py",     # compose "mainnet" service: decides, then execv's python -m apex.live.mainnet --loop
    "apex/live/twin_exec.py",      # keepalive.ps1 / compose: the twin executor (paper venue only, but an apex/live order loop)
)

# Included only when present on disk (or supplied via overrides); a missing optional entry never fails.
# Empty today: scripts/run_master_all_stacks.py is a PAPER process, not an order-flow entry (see the docstring).
OPTIONAL_ENTRY_POINTS: Tuple[str, ...] = ()

CORE_LIVE_MODULES: Tuple[str, ...] = (
    "apex/live/mainnet.py",
    "apex/live/stack_testnet.py",
    "apex/live/stack_exec.py",
    "apex/live/hl_core_exec.py",
    "apex/live/order_gate.py",
    "apex/live/inflight.py",
    "apex/live/reconcile.py",
    "apex/live/exch_stops.py",
    "apex/live/dynamic.py",
    "apex/live/restart_on_boot.py",
    "apex/ratelimit.py",
    "apex/risk_guardrails.py",
    "apex/fsutil.py",
)

OFFLINE_ONLY_PREFIXES: Tuple[str, ...] = (
    "apex/strategies/",
    "apex/options/",
    "apex/alpha/",
)

# Reviewed exceptions under OFFLINE_ONLY_PREFIXES that may be live-reachable.
OFFLINE_PREFIX_ALLOWLIST: frozenset[str] = frozenset({
    "apex/alpha/__init__.py",        # package marker (empty); executed whenever any sleeve is imported
    "apex/alpha/base.py",            # shared sleeve base class
    # The 4 early-Nov paper-book sleeves AGENTS.md allows
    "apex/alpha/asia_breakout.py",
    "apex/alpha/trend_vt.py",
    "apex/alpha/frama_regime.py",
    "apex/alpha/fast_hull.py",
    # FLAGGED FOR OWNER: smc is NOT one of the sleeves AGENTS.md allows. It is live-reachable today via
    #   apex/live/mainnet.py -> apex/live/stack_exec.py -> apex/perp_book.py -> apex/config.py -> apex/alpha/smc.py
    # (config.py imports it at top level; stack_testnet/fast_watch reach it through stack_exec, and
    # scripts/fund_tick.py through apex/fund/hl_shadow.py -> apex/portfolio.py -> apex/config.py).
    "apex/alpha/smc.py",
})

OFFLINE_OMS_TWINS: frozenset[str] = frozenset({
    "apex/ops_reconcile.py",
    "apex/desk/external_settlement_reconciler.py",
    "apex/desk/ws_order_lifecycle_mirror.py",
    "apex/desk/priority_ratelimit_governor.py",
    "apex/desk/cex_adapters.py",
    "apex/desk/intafaced_adapter.py",
    "apex/desk/venue_spine.py",
})

DYNAMIC_IMPORT_CALLS: frozenset[str] = frozenset({
    "__import__",
    "import_module",
    "find_spec",
    "spec_from_file_location",
    "spec_from_loader",
    "module_from_spec",
    "exec_module",
    "run_module",
    "run_path",
})

# Throne backtest strategies `apex/throne_test.py::build` can load; pinned to its STRATEGIES map by a test below.
THRONE_DYNAMIC_TARGETS: Tuple[str, ...] = tuple(
    f"apex/throne/strategies/{m}.py"
    for m in (
        "liquidity_sweep",
        "trend_continuation",
        "breakout_strategy",
        "momentum_strategy",
        "mean_reversion_strategy",
        "scalping_strategy",
        "sr_fibo_wrapper",
    )
)

# Reviewed dynamic-import call sites in live-reachable modules:
#   module -> {exact call source (ast.unparse): extra modules it can load, followed in the graph}.
# String-literal `apex...` targets are followed automatically, so their extra-target tuple is empty.
# Changing a call's text, or adding a new call, makes it unreviewed again.
DYNAMIC_IMPORT_ALLOWLIST: Dict[str, Dict[str, Tuple[str, ...]]] = {
    # Locates certifi's cacert.pem path without importing it (stdlib-only token verification). Third party; no apex code.
    "apex/fund/ledger_verify.py": {"importlib.util.find_spec('certifi')": ()},
    # Status page: kill-switch flag lines. Literal target; kill_status imports only stdlib + pandas.
    "apex/hl_status.py": {"__import__('apex.app.kill_status', fromlist=['status_lines'])": ()},
    # Strategies page: static OVERVIEW help text (guide.py imports only typing). Reached via scripts/fund_tick.py.
    "apex/app/data.py": {"__import__('apex.app.guide', fromlist=['OVERVIEW'])": ()},
    # FLAGGED FOR OWNER: the target IS offline research (the 7 Throne backtest strategies). Reachable via
    #   apex/live/mainnet.py -> apex/live/dynamic.py (lazy, line ~501) -> apex/fund/estate_shadow.py (lazy)
    #   -> apex/chassis_lab.py -> apex/throne_lab.py (lazy) -> apex/throne_test.py
    # and scripts/fund_tick.py -> apex/desk/shadow.py -> apex/throne_test.py. Allowed only with its targets declared
    # (so they are in the graph and checked) and pinned to throne_test.STRATEGIES.
    "apex/throne_test.py": {"importlib.import_module(f'apex.throne.strategies.{mod}')": THRONE_DYNAMIC_TARGETS},
}


# Rule 5 (R-008): names that run or import code chosen at run time, and the modules that expose import machinery.
DYNAMIC_CODE_NAMES: frozenset[str] = frozenset({"exec", "eval", "compile", "__import__", "__builtins__"})
IMPORT_MACHINERY: frozenset[str] = frozenset({"importlib", "runpy", "builtins", "pkgutil", "imp", "zipimport"})

# Rule 6 (R-008): launcher files; `python -m <mod>`, `python <path>.py`, `python -c "<code>"` and keepalive's `Launch "apex.<mod> ..."`.
LAUNCHER_SUFFIXES: Tuple[str, ...] = (".ps1", ".sh", ".bat", ".cmd", ".service", ".timer", ".yml", ".yaml", ".template", ".mjs")
CHILD_PREFIXES: Tuple[str, ...] = ("apex", "scripts", "deploy")
_LAUNCH_MODULE = re.compile(r"""(?:-m\s+|["']-m["']\s*,\s*["']|["'])((?:apex|scripts|deploy)(?:\.\w+)+)(?=[\s"',]|$)""")
_LAUNCH_PATH = re.compile(r"""(?<![\w.])((?:apex|scripts|deploy)(?:[/\\]\w+)+\.py)\b""")
_LAUNCH_CODE = re.compile(r"""-c\s+(["'])(.+?)\1""")
# Any bare dotted module token (a YAML block-list `- apex.mod` under `command:`, an argument array split over lines), read after inline
# comments are dropped (_INLINE_COMMENT). Only tokens that resolve to a repo module count.
_LAUNCH_BARE = re.compile(r"(?<![\w./\\-])((?:apex|scripts|deploy)(?:\.\w+)+)(?![\w/\\])")
_INLINE_COMMENT = re.compile(r"(?:^|\s)(?:#|//).*$", re.M)

# Started by a launcher, not walked: each a reviewed process that is not meant to place orders. A new launched target fails rule 6 until
# it is walked (LIVE_ENTRY_POINTS) or reviewed here, in this Lane B file. P2-4: most of these reach apex/live/ (mainnet.py, stack_exec.py,
# hl_core_exec.py, stack_testnet.py) in their import closure, through lazy imports in shared app/desk/fund modules; this test does not show
# what such a process does at run time, so each of those carries REACHES_LIVE, and test_non_order_reasons_are_truthful_about_apex_live
# keeps the wording honest as the closures move.
REACHES_LIVE = ("; FLAGGED FOR OWNER: does not place orders by design, but its import closure reaches apex.live (incl. mainnet.py) "
                "through lazy imports, which this test cannot rule out at run time")
NON_ORDER_LAUNCH_TARGETS: Dict[str, str] = {
    "apex/app/__main__.py": "the UI server; scoped out on purpose (docstring); its order authority is Lane B apex/app/controls.py" + REACHES_LIVE,
    "scripts/run_master_all_stacks.py": "paper research daemon; test_master_runner_stays_paper_only pins it" + REACHES_LIVE,
    "apex/fullrate.py": "public BBO/trade recorder (HL + Binance USD-M); no key, no order; its closure has no apex.live module",
    "apex/fund/grand_main_live_shadow.py": "PAPER_SHADOW_ONLY forward shadow, off by default; live=True raises" + REACHES_LIVE,
    "apex/security_audit.py": "offline static scanner (verify.ps1, preflight health); imports no apex module",
    "scripts/check_lane_guard.py": "Two-Lane PR path guard (verify.ps1, CI Fast Gate); imports no apex module",
    "apex/full_app_readiness_doctor.py": "read-only Stage 1-7 readiness doctor (verify.ps1, CI Fast Gate); PAPER_SHADOW_ONLY, LIVE_ORDER_CAPABLE=False" + REACHES_LIVE,
    "apex/telegram_killswitch_bot.py": "kill switch: writes HALT files and reads status; places and cancels nothing; imports no apex module",
    "scripts/check_lock_wheels.py": "dependency tooling (install_deps.ps1); imports no apex module",
    "scripts/make_lock.py": "dependency tooling (Dockerfile, install_deps.ps1); imports no apex module",
    "scripts/verify_image_pins.py": "offline image / lockfile check (preflight health); imports no apex module",
    "scripts/evidence_backup.py": "copies state/ evidence to the evidence branch; imports no apex module",
    "scripts/prune_data.py": "deletes compacted raw data files (Dockerfile cron); imports no apex module",
    "scripts/paper_tick.py": "crypto paper book's hourly cycle" + REACHES_LIVE,
    "scripts/run_carry_book.py": "carry forward book, paper-shadow only" + REACHES_LIVE,
    "scripts/refresh_live_master_app.py": "public feeds into the app's state; its docstring says it imports no apex.live, but" + REACHES_LIVE,
    "scripts/refresh_multi_venue_feeds.py": "read-only public closed-bar feeds, zero keys" + REACHES_LIVE,
    "scripts/scan_edge_opportunities.py": "read-only edge scanner, zero keys" + REACHES_LIVE,
    "apex/intel_aggregator.py": "named in benchmark_solana_relay.mjs help text; paper shadow intel, LIVE_ORDER_CAPABLE=False" + REACHES_LIVE,
    # FLAGGED FOR OWNER: no order process, but it writes hl_core_sameday_targets.json, which apex.live.mainnet.carry_targets trades while
    # carry_sameday is on (a file route into live targets, RUNS-1; not pinned by tests/test_live_signal_pins.py). Only dry-run command
    # strings in tomorrow_golive_launch.mjs name it.
    "scripts/write_hl_sameday_targets.py": "same-day carry target writer CLI (PAPER_SHADOW_ONLY); see the flag above" + REACHES_LIVE,
    "apex/fund/hl_sameday_writer.py": "same-day carry target writer (PAPER_SHADOW_ONLY); see the flag above" + REACHES_LIVE,
}

# Rule 3 exception, R-008 (FLAGGED FOR OWNER, found by following -c children): PAPER_SHADOW_ONLY modules that only a child process of a
# live entry runs (never imported in-process). Checked: each must stay out of the import-only graph.
CHILD_ONLY_PAPER_MODULES: Dict[str, str] = {
    # scripts/fund_tick.py -> apex/llm_desk.py -> apex/idea_mill.py runs _GUARD_WORKER (`from apex import idea_generator_guard`) in a
    # separate interpreter, JSON over stdin/stdout, so the research guard is kept out of the fund tick's process on purpose.
    "apex/idea_generator_guard.py": "apex/idea_mill.py _GUARD_WORKER child (stdin/stdout JSON, no provider, no order path)",
}

# Rule 5 reviewed sites (FLAGGED FOR OWNER, found by rule 5 in the real tree): module -> exact call source (ast.unparse).
DYNAMIC_CODE_ALLOWLIST: Dict[str, frozenset] = {
    # Fingerprints the loaded module against its own file on disk: compiles that file's bytes only to hash the code objects; never runs them.
    "apex/runtime_release.py": frozenset({"compile(source, str(path), 'exec', dont_inherit=True, optimize=sys.flags.optimize)"}),
}

# R-007 (test_live_signal_pins_hold_in_this_gate): the pins (apex/live/, Lane B), the tolerance, and the SHA-256 of the shared pins test
# file (LF line endings) whose fixture, `compute` and `differences` this gate runs. A side must match exactly; a weight within
# SIGNAL_PIN_TOL x max(1, |pinned|), i.e. absolute 1e-6 for weights below 1. Re-pin (python tests/test_live_signal_pins.py --write) and
# update the digest only in a lane-b PR.
SIGNAL_PINS = ROOT / "apex" / "live" / "signal_pins.json"
SIGNAL_PIN_TOL = 1e-6
PINS_TEST_SHA256 = "152805a656f47ceadd1e59884ca2267ecb46ca100460e539f238da32bd3184ad"


def live_entry_points(root: Path = ROOT, overrides: Optional[Dict[str, str]] = None) -> Tuple[str, ...]:
    optional = tuple(p for p in OPTIONAL_ENTRY_POINTS if (root / p).is_file() or (overrides and p in overrides))
    return LIVE_ENTRY_POINTS + optional


def _resolve_module(root: Path, mod_name: str, prefixes: Tuple[str, ...] = ("apex",), main: bool = False) -> Optional[str]:
    """`main`: the module is run with -m, so a package runs its __main__.py."""
    parts = [p for p in mod_name.split(".") if p]
    if not parts or parts[0] not in prefixes:
        return None
    py_path = root.joinpath(*parts).with_suffix(".py")
    if py_path.is_file():
        return py_path.relative_to(root).as_posix()
    for name in (("__main__.py", "__init__.py") if main else ("__init__.py",)):
        pkg = root.joinpath(*parts, name)
        if pkg.is_file():
            return pkg.relative_to(root).as_posix()
    return None


def _per_tree(fn):
    """Memoise a pure function of one parsed tree. Disk trees are parsed once per run (_parse_disk), so every audit and every
    graph walk after the first reuses these results; an override's fresh tree gets its own entry (kept, so its id is never reused)."""
    memo: Dict[int, tuple] = {}

    def wrapper(tree):
        hit = memo.get(id(tree))
        if hit is None or hit[0] is not tree:
            hit = memo[id(tree)] = (tree, fn(tree))
        return hit[1]
    return wrapper


@_per_tree
def _nodes(tree: ast.Module) -> Dict[type, list]:
    """One ast.walk per tree: its nodes by exact type, in walk order, shared by the import, child and dynamic-import scans."""
    out: Dict[type, list] = {}
    for node in ast.walk(tree):
        out.setdefault(type(node), []).append(node)
    return out


def _nodes_of(tree: ast.Module, *types: type) -> list:
    idx = _nodes(tree)
    return [n for t in types for n in idx.get(t, ())]


def _code_imports(code: str) -> List[str]:
    """Absolute apex/scripts/deploy modules a `python -c` string imports; [] when it is not Python."""
    if "import" not in code or not any(p in code for p in CHILD_PREFIXES):
        return []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    out: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            out += [node.module] + [f"{node.module}.{a.name}" for a in node.names]
    return [m for m in out if m.split(".")[0] in CHILD_PREFIXES]


@_per_tree
def _child_process_targets(tree: ast.Module) -> List[Tuple[str, bool]]:
    """(module, run_with_-m) for each child a module can start: literal code strings (`-c`, f-strings with their holes filled)
    and `"-m", "<module>"` in a list or tuple."""
    out: List[Tuple[str, bool]] = []
    for node in _nodes_of(tree, ast.Constant, ast.JoinedStr, ast.List, ast.Tuple):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out += [(m, False) for m in _code_imports(node.value)]
        elif isinstance(node, ast.JoinedStr):
            code = "".join(v.value if isinstance(v, ast.Constant) else "0" for v in node.values)
            out += [(m, False) for m in _code_imports(str(code))]
        elif isinstance(node, (ast.List, ast.Tuple)):
            el = node.elts
            for a, b in zip(el, el[1:]):
                if isinstance(a, ast.Constant) and a.value == "-m" and isinstance(b, ast.Constant) and isinstance(b.value, str):
                    out.append((b.value, True))
    return out


@_per_tree
def _dynamic_code_uses(tree: ast.Module) -> List[Tuple[int, str]]:
    """Rule 5: uses of exec/eval/compile/__import__/__builtins__ (unless the module binds that name itself), and reflective access to
    the import machinery. A rule-4 call's own `__import__` name is rule 4's."""
    bound: Set[str] = set()
    machinery: Set[str] = {"__builtins__"}
    for node in _nodes_of(tree, ast.Name, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):    # (a parameter named `eval` exempts nothing)
            bound.add(node.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                (machinery if top in IMPORT_MACHINERY else bound).add(a.asname or top)
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            for a in node.names:
                name = a.asname or a.name
                if top in IMPORT_MACHINERY and (a.name in DYNAMIC_CODE_NAMES or a.name in ("util", "machinery")):
                    machinery.add(name)
                bound.add(name)
    bound -= machinery
    rule4 = {id(c.func) for _l, _s, c in _dynamic_import_calls(tree)}
    call_of = {id(c.func): c for c in _nodes_of(tree, ast.Call)}     # report `exec(x)`, not just `exec`
    out: List[Tuple[int, str]] = []
    for node in _nodes_of(tree, ast.Name, ast.Attribute, ast.ImportFrom, ast.Call, ast.Subscript):
        hit = False
        if isinstance(node, ast.Name) and node.id in DYNAMIC_CODE_NAMES:
            hit = node.id not in bound and id(node) not in rule4
        elif isinstance(node, ast.Attribute):
            on = node.value.id if isinstance(node.value, ast.Name) else None
            hit = on in machinery and (node.attr in DYNAMIC_CODE_NAMES or node.attr == "__dict__")
        elif isinstance(node, ast.ImportFrom) and node.module == "builtins":
            hit = any(a.name in DYNAMIC_CODE_NAMES for a in node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("getattr", "vars", "setattr", "hasattr"):
            a = node.args
            hit = bool(a) and ((isinstance(a[0], ast.Name) and a[0].id in machinery)
                               or (len(a) > 1 and isinstance(a[1], ast.Constant) and a[1].value in DYNAMIC_CODE_NAMES | {"import_module"}))
        elif isinstance(node, ast.Subscript):
            s = node.slice
            hit = isinstance(s, ast.Constant) and s.value in DYNAMIC_CODE_NAMES
        if hit:
            out.append((getattr(node, "lineno", 0), ast.unparse(call_of.get(id(node), node))))
    return out


def launcher_files(root: Path = ROOT) -> List[str]:
    found = list(root.glob("*.bat")) + list(root.glob("*.cmd")) + list((root / "scripts").glob("*"))
    found += [p for p in (root / "deploy").rglob("*") if p.name == "Dockerfile" or p.suffix in LAUNCHER_SUFFIXES]
    return sorted({p.relative_to(root).as_posix() for p in found if p.is_file() and (p.name == "Dockerfile" or p.suffix in LAUNCHER_SUFFIXES)})


def launched_targets(root: Path = ROOT, overrides: Optional[Dict[str, str]] = None) -> Dict[str, Set[str]]:
    """Each repo .py a launcher starts (or a `-c` it runs imports) -> the launchers that start it."""
    out: Dict[str, Set[str]] = {}
    for rel in sorted(set(launcher_files(root)) | {k for k in (overrides or {}) if k.endswith(LAUNCHER_SUFFIXES)}):
        text = overrides[rel] if overrides and rel in overrides else (root / rel).read_text(encoding="utf-8", errors="replace")
        text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().upper().startswith(("#", "REM ", "::", "//", "/*", "*")))   # comments start nothing
        hits = [_resolve_module(root, m, CHILD_PREFIXES, main=True) for m in _LAUNCH_MODULE.findall(text)]
        hits += [_resolve_module(root, m, CHILD_PREFIXES, main=True) for m in _LAUNCH_BARE.findall(_INLINE_COMMENT.sub("", text))]
        hits += [p.replace("\\", "/") for p in _LAUNCH_PATH.findall(text) if (root / p.replace("\\", "/")).is_file()]
        hits += [_resolve_module(root, m, CHILD_PREFIXES) for _q, code in _LAUNCH_CODE.findall(text) for m in _code_imports(code)]
        for h in hits:
            if h:
                out.setdefault(h, set()).add(rel)
    return out


def _with_package_inits(root: Path, rel: str) -> Set[str]:
    """`rel` plus every parent package `__init__.py` Python executes before it (apex/__init__.py, ...)."""
    out = {rel}
    parts = rel.split("/")[:-1]
    for i in range(1, len(parts) + 1):
        init = "/".join(parts[:i]) + "/__init__.py"
        if (root / init).is_file():
            out.add(init)
    return out


@functools.lru_cache(maxsize=None)
def _parse_disk(root: Path, rel_path: str) -> Optional[ast.Module]:
    p = root / rel_path
    if not p.is_file():
        return None
    return ast.parse(p.read_text(encoding="utf-8", errors="replace"), filename=rel_path)


def _parse_source(root: Path, rel_path: str, overrides: Optional[Dict[str, str]] = None) -> Optional[ast.Module]:
    if overrides and rel_path in overrides:
        return ast.parse(overrides[rel_path], filename=rel_path)
    return _parse_disk(root, rel_path)   # trees are only read, never mutated, so one parse per file per run


@_per_tree
def _dynamic_import_calls(tree: ast.Module) -> List[Tuple[int, str, ast.Call]]:
    """Every call to a dynamic-import function, including local aliases (`from importlib import import_module as im`)."""
    names = set(DYNAMIC_IMPORT_CALLS)
    for node in _nodes_of(tree, ast.ImportFrom):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in ("importlib", "runpy"):
            names.update(a.asname for a in node.names if a.asname and a.name in DYNAMIC_IMPORT_CALLS)
    out: List[Tuple[int, str, ast.Call]] = []
    for node in _nodes_of(tree, ast.Call):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
            if name in names:
                out.append((node.lineno, ast.unparse(node), node))
    return out


def _literal_dynamic_targets(call: ast.Call) -> List[str]:
    """Dotted module names a dynamic-import call names with string literals (first arg + literal fromlist)."""
    if not call.args or not isinstance(call.args[0], ast.Constant) or not isinstance(call.args[0].value, str):
        return []
    mod = call.args[0].value
    out = [mod]
    for kw in call.keywords:
        if kw.arg == "fromlist" and isinstance(kw.value, (ast.List, ast.Tuple)):
            out += [f"{mod}.{e.value}" for e in kw.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return out


def _direct_apex_imports(root: Path, rel_path: str, overrides: Optional[Dict[str, str]] = None, children: bool = True) -> Set[str]:
    tree = _parse_source(root, rel_path, overrides=overrides)
    if tree is None:
        return set()
    out: Set[str] = set()

    def add(mod_name: str) -> None:
        resolved = _resolve_module(root, mod_name)
        if resolved:
            out.update(_with_package_inits(root, resolved))

    pkg = rel_path[:-3].split("/")[:-1]
    for node in _nodes_of(tree, ast.Import, ast.ImportFrom):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("apex"):
                    add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = pkg[: max(0, len(pkg) - node.level + 1)]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            if mod.startswith("apex"):
                add(mod)
                for alias in node.names:
                    add(f"{mod}.{alias.name}")
    reviewed = DYNAMIC_IMPORT_ALLOWLIST.get(rel_path, {})
    for _lineno, src, call in _dynamic_import_calls(tree):
        for target in _literal_dynamic_targets(call):
            if target.startswith("apex"):
                add(target)
        for extra in reviewed.get(src, ()):
            if (root / extra).is_file():
                out.update(_with_package_inits(root, extra))
    for mod, as_main in (_child_process_targets(tree) if children else ()):     # R-008: a child started with -c / -m is walked too
        resolved = _resolve_module(root, mod, CHILD_PREFIXES, main=as_main)
        if resolved:
            out.update(_with_package_inits(root, resolved))
    return out


def compute_live_reachable(
    root: Path = ROOT,
    entries: Optional[Iterable[str]] = None,
    overrides: Optional[Dict[str, str]] = None,
    children: bool = True,
    edges: Optional[Dict[str, Set[str]]] = None,
) -> Set[str]:
    """`edges`: a caller's dict that keeps each module's direct imports across several walks of the same tree (same root, overrides
    and children), so walking many entries costs about one walk."""
    seen: Set[str] = set()
    queue = list(live_entry_points(root, overrides) if entries is None else entries)
    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        if edges is None:
            nxts = _direct_apex_imports(root, cur, overrides=overrides, children=children)
        else:
            nxts = edges.get(cur)
            if nxts is None:
                nxts = edges[cur] = _direct_apex_imports(root, cur, overrides=overrides, children=children)
        for nxt in nxts:
            if nxt not in seen:
                queue.append(nxt)
    return seen


def _top_level_flags(tree: ast.Module) -> Tuple[Optional[bool], Optional[str]]:
    live_cap: Optional[bool] = None
    exec_mode: Optional[str] = None
    for stmt in tree.body:
        names = []
        val = None
        if isinstance(stmt, ast.Assign):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            val = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            names = [stmt.target.id]
            val = stmt.value
        for name in names:
            low = name.lower()
            if low == "live_order_capable" and isinstance(val, ast.Constant) and isinstance(val.value, bool):
                live_cap = val.value
            elif low == "execution_mode" and isinstance(val, ast.Constant) and isinstance(val.value, str):
                exec_mode = val.value
    return live_cap, exec_mode


def audit_live_lab_boundary(
    root: Path = ROOT,
    overrides: Optional[Dict[str, str]] = None,
) -> list[str]:
    entries = live_entry_points(root, overrides)
    reachable = compute_live_reachable(root, entries=entries, overrides=overrides)
    violations: list[str] = []

    for mod in sorted(reachable):
        offline = mod.startswith(OFFLINE_ONLY_PREFIXES) and mod not in OFFLINE_PREFIX_ALLOWLIST
        if offline or mod in OFFLINE_OMS_TWINS:
            violations.append(f"OFFLINE_LEAK_INTO_LIVE: {mod} is reachable from {list(entries)}")
        tree = _parse_source(root, mod, overrides=overrides)
        if tree is None:
            continue
        reviewed = DYNAMIC_IMPORT_ALLOWLIST.get(mod, {})
        for lineno, src, _call in _dynamic_import_calls(tree):
            if src not in reviewed:
                violations.append(f"UNREVIEWED_DYNAMIC_IMPORT: {mod}:{lineno} {src}")
        for lineno, src in _dynamic_code_uses(tree):
            if src not in DYNAMIC_CODE_ALLOWLIST.get(mod, ()):
                violations.append(f"DYNAMIC_CODE_IN_LIVE: {mod}:{lineno} {src}")

    for target, launchers in sorted(launched_targets(root, overrides).items()):
        if target not in reachable and target not in NON_ORDER_LAUNCH_TARGETS:
            violations.append(f"UNCLASSIFIED_LAUNCH_TARGET: {target} (started by {sorted(launchers)}) is neither walked nor reviewed")

    child_only = set(CHILD_ONLY_PAPER_MODULES) & reachable
    if child_only:                                           # the exception holds only while no live process imports them in-process
        in_process = compute_live_reachable(root, entries=entries, overrides=overrides, children=False)
        child_only -= in_process

    all_apex = sorted(p.relative_to(root).as_posix() for p in (root / "apex").rglob("*.py"))
    for rel in all_apex:
        tree = _parse_source(root, rel, overrides=overrides)
        if tree is None:
            continue
        live_cap, exec_mode = _top_level_flags(tree)
        if live_cap is True and rel not in reachable:
            violations.append(
                f"FALSE_LIVE_CLAIM: {rel} sets LIVE_ORDER_CAPABLE=True but is NOT reachable from live entry points"
            )
        if rel in reachable and rel not in child_only and (live_cap is False or exec_mode == "PAPER_SHADOW_ONLY"):
            violations.append(
                f"MISLABELED_LIVE_MODULE: {rel} is live-reachable but claims PAPER_SHADOW_ONLY / LIVE_ORDER_CAPABLE=False"
            )

    return violations


def test_required_live_entry_points_exist():
    missing = [p for p in LIVE_ENTRY_POINTS if not (ROOT / p).is_file()]
    assert missing == [], f"Live entry points missing from the tree: {missing}"


def test_core_live_modules_are_reachable_from_live_entry_points():
    reachable = compute_live_reachable(ROOT)
    missing = [m for m in CORE_LIVE_MODULES if m not in reachable]
    assert missing == [], f"Expected live-path core modules to be reachable: {missing}"


def test_parent_package_inits_are_in_the_graph():
    # `import apex.live.mainnet` executes apex/__init__.py (which imports apex/netfix.py) first.
    reachable = compute_live_reachable(ROOT)
    for mod in ("apex/__init__.py", "apex/netfix.py", "apex/live/__init__.py"):
        assert mod in reachable, mod


def test_repo_live_lab_boundary_has_zero_violations():
    violations = audit_live_lab_boundary(ROOT)
    assert violations == [], "Live/Lab boundary violations:\n" + "\n".join(violations)


def test_reviewed_allowlists_have_no_stale_entries():
    for rel in OFFLINE_PREFIX_ALLOWLIST:
        assert (ROOT / rel).is_file(), f"stale OFFLINE_PREFIX_ALLOWLIST entry: {rel}"
    for rel, calls in DYNAMIC_IMPORT_ALLOWLIST.items():
        tree = _parse_source(ROOT, rel)
        assert tree is not None, f"stale DYNAMIC_IMPORT_ALLOWLIST module: {rel}"
        present = {src for _l, src, _c in _dynamic_import_calls(tree)}
        assert set(calls) <= present, f"{rel}: allowlisted call(s) no longer present: {set(calls) - present}"
        for extra in (t for targets in calls.values() for t in targets):
            assert (ROOT / extra).is_file(), f"{rel}: declared dynamic target missing: {extra}"


def test_throne_dynamic_targets_match_its_strategies_map():
    tree = _parse_source(ROOT, "apex/throne_test.py")
    assert tree is not None
    strategies = next(
        ast.literal_eval(s.value)
        for s in tree.body
        if isinstance(s, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "STRATEGIES" for t in s.targets)
    )
    derived = sorted(f"apex/throne/strategies/{mod}.py" for mod, _cls in strategies.values())
    assert derived == sorted(THRONE_DYNAMIC_TARGETS)
    reachable = compute_live_reachable(ROOT)
    assert set(THRONE_DYNAMIC_TARGETS) <= reachable  # declared targets are followed, not hidden


def test_mutation_catches_unreachable_module_claiming_live():
    # Pick any real offline strategy file on disk
    strat_files = sorted((ROOT / "apex" / "strategies").glob("*.py"))
    assert strat_files, "Expected offline strategy modules under apex/strategies/"
    target = strat_files[0].relative_to(ROOT).as_posix()
    violations = audit_live_lab_boundary(ROOT, overrides={target: "LIVE_ORDER_CAPABLE = True\n"})
    assert any(v.startswith(f"FALSE_LIVE_CLAIM: {target}") for v in violations), violations


def test_mutation_catches_live_module_claiming_paper_or_importing_offline():
    # 1. Live-reachable module falsely claiming PAPER_SHADOW_ONLY
    v1 = audit_live_lab_boundary(
        ROOT,
        overrides={"apex/live/order_gate.py": 'EXECUTION_MODE = "PAPER_SHADOW_ONLY"\nLIVE_ORDER_CAPABLE = False\n'},
    )
    assert any(v.startswith("MISLABELED_LIVE_MODULE: apex/live/order_gate.py") for v in v1), v1

    # 2. Live-reachable module importing an offline OMS twin
    v2 = audit_live_lab_boundary(
        ROOT,
        overrides={"apex/live/order_gate.py": "import apex.ops_reconcile\n"},
    )
    assert any(v.startswith("OFFLINE_LEAK_INTO_LIVE: apex/ops_reconcile.py") for v in v2), v2


def test_mutation_catches_unallowlisted_alpha_sleeve():
    others = sorted(
        p.relative_to(ROOT).as_posix()
        for p in (ROOT / "apex" / "alpha").glob("*.py")
        if p.relative_to(ROOT).as_posix() not in OFFLINE_PREFIX_ALLOWLIST
    )
    assert others, "Expected offline alpha modules outside the sleeve allowlist"
    mod = others[0][:-3].replace("/", ".")
    v = audit_live_lab_boundary(ROOT, overrides={"apex/live/order_gate.py": f"import {mod}\n"})
    assert any(x.startswith(f"OFFLINE_LEAK_INTO_LIVE: {others[0]}") for x in v), v


def test_mutation_catches_script_entry_point_leak():
    # scripts/fund_tick.py is not a package; its absolute apex imports must still be followed.
    v = audit_live_lab_boundary(ROOT, overrides={"scripts/fund_tick.py": "from apex import ops_reconcile\n"})
    assert any(x.startswith("OFFLINE_LEAK_INTO_LIVE: apex/ops_reconcile.py") for x in v), v


def test_master_runner_stays_paper_only():
    """The research daemon may import offline engines because it is not an order-flow entry. That only holds while it
    never asks for live or testnet execution: every engine call passes live=False and the stack_omni pass passes env={}
    (so stack_testnet.runner() is None and no testnet copy runs)."""
    assert "scripts/run_master_all_stacks.py" not in live_entry_points(ROOT)
    p = ROOT / "scripts" / "run_master_all_stacks.py"
    if not p.is_file():
        return
    src = p.read_text(encoding="utf-8")
    assert "live=True" not in src and "LIVE_ORDER_CAPABLE = True" not in src
    for line in src.splitlines():
        if "hourly(" in line and "def " not in line:
            assert "env={}" in line, f"stack_exec.hourly must be called with env={{}} (paper only): {line.strip()}"
    assert set(live_entry_points(ROOT)) >= set(LIVE_ENTRY_POINTS)


def test_mutation_catches_dynamic_imports_in_live_modules():
    # Literal target: flagged as unreviewed AND followed, so the offline leak is also caught.
    v1 = audit_live_lab_boundary(
        ROOT,
        overrides={"apex/live/order_gate.py": "import importlib\nm = importlib.import_module('apex.ops_reconcile')\n"},
    )
    assert any(x.startswith("UNREVIEWED_DYNAMIC_IMPORT: apex/live/order_gate.py:2") for x in v1), v1
    assert any(x.startswith("OFFLINE_LEAK_INTO_LIVE: apex/ops_reconcile.py") for x in v1), v1

    # Computed target, aliased function, __import__ and runpy are all caught.
    for src in (
        "from importlib import import_module as im\nname = 'x'\nm = im('apex.' + name)\n",
        "m = __import__(NAME)\n",
        "import runpy\nrunpy.run_module(NAME)\n",
        "import importlib.util as u\ns = u.spec_from_file_location('m', PATH)\n",
    ):
        v = audit_live_lab_boundary(ROOT, overrides={"apex/live/order_gate.py": src})
        assert any(x.startswith("UNREVIEWED_DYNAMIC_IMPORT: apex/live/order_gate.py") for x in v), (src, v)

    # Editing a reviewed call's text makes it unreviewed again.
    v3 = audit_live_lab_boundary(
        ROOT,
        overrides={"apex/fund/ledger_verify.py": "import importlib.util\nspec = importlib.util.find_spec('apex.strategies')\n"},
    )
    assert any(x.startswith("UNREVIEWED_DYNAMIC_IMPORT: apex/fund/ledger_verify.py") for x in v3), v3


# ------------------------------------------------------------------------------------------------ R-008 (phantom-review 2026-12-05)
def test_hl_tick_and_mainnet_start_are_walked_order_processes():
    for entry in ("scripts/hl_tick.py", "deploy/mainnet_start.py"):
        assert entry in LIVE_ENTRY_POINTS
        reach = compute_live_reachable(ROOT, entries=[entry])
        assert {"apex/live/stack_exec.py", "apex/live/hl_core_exec.py", "apex/live/order_gate.py"} <= reach, entry
    assert "apex/live/mainnet.py" in _direct_apex_imports(ROOT, "deploy/mainnet_start.py")   # its execv `-m apex.live.mainnet`


def test_dynamic_code_rule_catches_disguised_routes_and_spares_lookalikes():
    caught = (
        "exec('import apex.ops_reconcile')\n", "eval(src)\n", "compile(src, 'f', 'exec')\n", "run = exec\n",
        "import importlib\nm = getattr(importlib, 'import_' + 'module')('apex.ops_reconcile')\n",
        "import importlib as il\nf = vars(il)['import_module']\n", "import builtins\nbuiltins.exec(src)\n",
        "from builtins import exec as go\n", "g = globals()['__builtins__']\n", "f = __import__\n",
        "m = __builtins__.__import__(name)\n", "f = getattr(obj, 'exec')\n", "def f(eval=1):\n    return eval\ng = eval(src)\n",
    )
    for src in caught:
        assert _dynamic_code_uses(ast.parse(src)), src
    spared = ("import re\nr = re.compile('x')\n", "df.eval('a + b')\n", "def compile(x):\n    return x\ny = compile(1)\n",
              "from re import compile\nr = compile('x')\n", "m = __import__('apex.x')\n")    # the last is rule 4's
    for src in spared:
        assert not _dynamic_code_uses(ast.parse(src)), src


def test_mutations_in_a_live_research_file_child_and_launcher_are_caught():
    """The audit's counter-probe (refute/RUNS-2.md): evasive spellings in apex/hl_xyz.py (live-reached, not Lane B) were missed;
    a `-c` child of hl_tick and a launcher line starting an unreviewed module were never walked."""
    real = {p: (ROOT / p).read_text(encoding="utf-8") for p in ("apex/hl_xyz.py", "scripts/hl_tick.py", "deploy/compose.yml")}
    v = audit_live_lab_boundary(ROOT, overrides={
        "apex/hl_xyz.py": real["apex/hl_xyz.py"] + "\nimport importlib\n_m = getattr(importlib, 'import_' + 'module')\n_x = exec\n",
        "scripts/hl_tick.py": real["scripts/hl_tick.py"] + "\n\ndef _probe():\n    return limited('from apex import ops_reconcile; ops_reconcile.main()')\n",
        "deploy/compose.yml": real["deploy/compose.yml"] + "\n  probe:\n    command: [\"python\", \"-m\", \"apex.desk.cex_adapters\"]\n",
    })
    assert sum(x.startswith("DYNAMIC_CODE_IN_LIVE: apex/hl_xyz.py") for x in v) == 2, v
    assert any(x.startswith("OFFLINE_LEAK_INTO_LIVE: apex/ops_reconcile.py") for x in v), v
    assert any(x.startswith("UNCLASSIFIED_LAUNCH_TARGET: apex/desk/cex_adapters.py") for x in v), v


def test_bare_module_tokens_in_launchers_count_and_comments_do_not():
    """P2-3: a YAML block-list `command:` (one token per line, no `-m` before the module) starts a target; a module named only in an
    inline comment (deploy/compose.yml's volumes note names scripts.refresh_all_intel) does not."""
    real = (ROOT / "deploy/compose.yml").read_text(encoding="utf-8")
    assert "scripts.refresh_all_intel" in real and "scripts/refresh_all_intel.py" not in launched_targets(ROOT)
    probe = real + "\n  probe:\n    command:\n      - python\n      - -u\n      - apex.desk.cex_adapters\n    x: 1   # apex.ops_reconcile\n"
    got = launched_targets(ROOT, overrides={"deploy/compose.yml": probe})
    assert "deploy/compose.yml" in got.get("apex/desk/cex_adapters.py", set()) and "apex/ops_reconcile.py" not in got


def test_non_order_reasons_are_truthful_about_apex_live():
    """P2-4: a reviewed non-order target whose import closure reaches any apex/live/ module says so (REACHES_LIVE, flagged for the owner);
    one that says it imports no apex module imports none."""
    edges: Dict[str, Set[str]] = {}
    for rel, why in NON_ORDER_LAUNCH_TARGETS.items():
        closure = compute_live_reachable(ROOT, entries=[rel], edges=edges)
        live = sorted(m for m in closure if m.startswith("apex/live/") and not m.endswith("/__init__.py"))
        assert bool(live) == (REACHES_LIVE in why), (rel, live[:5])
        if "imports no apex module" in why:
            assert closure == {rel}, (rel, sorted(closure)[:5])


def test_launch_and_child_exceptions_are_live_and_exact():
    launched = launched_targets(ROOT)
    assert {"scripts/hl_tick.py", "apex/live/mainnet.py", "apex/live/fast_watch.py", "scripts/fund_tick.py"} <= set(launched)
    stale = sorted(set(NON_ORDER_LAUNCH_TARGETS) - set(launched))
    assert stale == [], f"NON_ORDER_LAUNCH_TARGETS no launcher starts any more: {stale}"
    walked = compute_live_reachable(ROOT)
    assert not set(NON_ORDER_LAUNCH_TARGETS) & set(LIVE_ENTRY_POINTS)
    in_process = compute_live_reachable(ROOT, children=False)
    for rel in CHILD_ONLY_PAPER_MODULES:
        assert rel in walked and rel not in in_process, rel
    for rel, calls in DYNAMIC_CODE_ALLOWLIST.items():
        tree = _parse_source(ROOT, rel)
        assert tree is not None and rel in walked, rel
        assert set(calls) <= {s for _l, s in _dynamic_code_uses(tree)}, f"{rel}: reviewed dynamic code no longer present"


def pins_test_digest(raw: bytes) -> str:
    """SHA-256 of the pins test file with CRLF read as LF, so a Windows checkout and Linux CI agree."""
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def test_live_signal_pins_hold_in_this_gate(monkeypatch):
    """R-007's pin check, run from this Lane B gate file: Fast Gate (.github/workflows/tests.yml) runs an explicit file list that
    tests/test_live_signal_pins.py is not on yet, and changing that list is a separate .github PR. That file is not Lane B, so its exact
    bytes are pinned here (PINS_TEST_SHA256): a Lane A edit to its fixture, `compute` or `differences` fails this test. The pins and the
    tolerance are read from this file's own constants, not through the shared module."""
    pins_file = ROOT / "tests" / "test_live_signal_pins.py"
    assert pins_test_digest(pins_file.read_bytes()) == PINS_TEST_SHA256, (
        "tests/test_live_signal_pins.py changed: it decides what the R-007 gate checks, so a change to it is reviewed in a lane-b PR that "
        "updates PINS_TEST_SHA256 here")
    from tests import test_live_signal_pins as pins
    assert Path(pins.__file__).resolve() == pins_file.resolve(), pins.__file__
    pinned = json.loads(SIGNAL_PINS.read_text(encoding="utf-8"))["pins"]
    diffs = pins.differences(pins.compute(monkeypatch), pinned, SIGNAL_PIN_TOL)
    assert diffs == [], "live signal output changed (R-007): run tests/test_live_signal_pins.py\n" + "\n".join(diffs[:40])


def test_a_weakened_pins_file_fails_this_gate(tmp_path):
    """P1-1 (Opus review of #667): the review's bypass (one line in `differences` that drops fade diffs) and a loosened TOL or pins
    path, each in a temp copy of the pins test file, no longer match the pinned digest; the unedited copy does."""
    src = (ROOT / "tests" / "test_live_signal_pins.py").read_bytes()
    assert pins_test_digest(src) == PINS_TEST_SHA256 and pins_test_digest(src.replace(b"\n", b"\r\n")) == PINS_TEST_SHA256
    text = src.decode("utf-8")
    for old, new in (("    return diffs\n", "    return [s for s in diffs if 'fade' not in s]\n"),
                     ("return abs(a - b) <= tol * max(1.0, abs(b))", "return abs(a - b) <= 1.0 * max(1.0, abs(b))"),
                     ("return json.loads(SIGNAL_PINS.read_text", "return json.loads((ROOT / 'tmp.json').read_text")):
        assert text.count(old) == 1, old
        weak = tmp_path / "test_live_signal_pins.py"
        weak.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
        assert pins_test_digest(weak.read_bytes()) != PINS_TEST_SHA256, new
