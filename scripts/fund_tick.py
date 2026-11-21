"""One hourly cycle of the fund, for Windows Task Scheduler (HH:06:30, after the paper book's HH:01:30).

Replaces desk_tick. Runs the fund, then the shadow book, the macro shadow, the Hyperliquid shadow books and the committee. Each of those is isolated: none can stop the fund.
Modes (Audit Y05 / E13):
  --mode all       (default) full monolithic hourly cycle, 100% backwards-compatible
  --mode trading   fast trading/limits/ledger/alerts/heartbeat/paper_ideas cycle (skips long research & fwd_desk)
  --mode research  research steps & fwd_desk on its own lock (does not contend with :06 trading)
  --mode fwd_desk  standalone fast task for fwd_desk (wallet/vault/gate/twap recorders) on its own lock
Venue:      APEX_DESK_VENUE = paper (default) | hl_testnet (needs HL_TESTNET_ADDRESS, HL_TESTNET_KEY)
Committee:  APEX_COMMITTEE_PROVIDER = claude | grok | groq. Unset: off, and nothing is spent, whatever keys exist.
Never touches state/crypto_book except to read it. Log: logs/fund_tick.log. State: state/fund/.
"""
import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHILD_ERRORS = ROOT / "logs" / "child_errors"          # a failed step's whole stderr; tests point it elsewhere
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)
LOG = LOGS / "fund_tick.log"
STATE = ROOT / "state" / "fund"
STATE.mkdir(parents=True, exist_ok=True)
LOCK = STATE / "tick.lock"
HEALTH = STATE / "health.json"
LOCK_STALE_S = 50 * 60      # past the task's 45-minute limit: a lock younger than that may belong to a cycle still placing orders
DEADLINE_S = 42 * 60        # the scheduler ends this process at 45 minutes but not its children, which then overlapped the next hour
                            # (2026-11-11 12:06 UTC: learner files still being written 49.8 minutes in). Every child is gone before then.
LEDGER_LIMIT_S = 15 * 60    # the ledger's own allowance, not cut by the deadline: it runs early, and a cut can leave a half-written input
                            # copy or anchor file that the chain's checks then refuse (apex/fund/ledger.py archive and stamp)
LATENCY_LIMIT_S = 150       # the probe's own socket timeouts add up to about five minutes if every call hangs: an hour's line is not worth that
VENUES_LIMIT_S = 45         # the funding recorder's own process limit: its calls have 6 s timeouts and run side by side, so a dead network costs seconds; this is the backstop for a hung DNS lookup
PAPER_IDEAS_LIMIT_S = 10 * 60      # audit forward paper records (apex/fund/paper_ideas.py)
SHOCKS_LIMIT_S = 120        # the shock scan reads hours of tape and snapshots: its own process, so a slow disk cannot hold the tick
ESTATE_BUDGET_S = 120       # the estate step's reads stop here: it runs before the stack passes, and stored bars stand in for the rest
STARTED = time.monotonic()
KRONOS_LOCK = ROOT / "state" / "kronos_fwd" / "running.json"
KRONOS_ARGS = ("apex.fwd_desk", "kronos")      # the forecast fwd_desk starts detached (section 58) keeps running when its parent is cut

# Audit Y05 / E13: opt-in tick mode split (default --mode all preserves monolithic hourly order).
MODES = ("all", "trading", "research", "fwd_desk")
TRADING_STEPS = frozenset({
    "beat",
    "hl_limits", "stack_limits", "stack_c_limits", "stack_n_limits",
    "stack_max_limits", "stack_max_1k_limits", "stack_all_limits",
    "stack_best_limits", "stack_dyn_limits", "stack_combo_limits",
    "stack_lab_limits", "stack_core_limits",
    "mainnet_quiet", "fund", "shadow", "macro", "hl_books", "hl_core_exec",
    "unlocks", "estate",
    "stack", "stack_c", "stack_n", "stack_max", "stack_max_1k",
    "stack_all", "stack_best", "stack_dyn", "stack_combo",
    "profit_lock", "mainnet_readiness", "notices",
    "stack_lab", "stack_core", "alloc_shadow", "ledger_recon",
    "ledger_band_targets", "ledger",
    "hl_health", "heartbeat", "daily_summary", "paper_ideas",
})
RESEARCH_STEPS = frozenset({
    "whale_exit", "copy_book",
    "hl_outcomes", "outcome_taker", "hl_xyz", "statarb", "xyz_orb",
    "latency", "venue_funding",
    "tape_lab", "execution_audit", "testnet_gap",
    "committee", "memo", "shocks", "llm_desk",
    "fwd_desk",
})
FWD_DESK_STEPS = frozenset({"fwd_desk"})
ALL_STEPS = TRADING_STEPS | RESEARCH_STEPS
_ACTIVE_MODE = "all"


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="APEX hourly fund tick (Audit Y05/E13 mode-aware).")
    ap.add_argument(
        "--mode",
        choices=MODES,
        default="all",
        help="all (default): full cycle; trading: fast limits/trading/ledger/alerts/heartbeat/paper_ideas; "
             "research: research steps & fwd_desk; fwd_desk: standalone wallet/vault/gate/twap recorders.",
    )
    return ap.parse_args(argv)


def steps_for_mode(mode: str) -> frozenset:
    if mode == "all":
        return ALL_STEPS
    if mode == "trading":
        return TRADING_STEPS
    if mode == "research":
        return RESEARCH_STEPS
    if mode == "fwd_desk":
        return FWD_DESK_STEPS
    raise ValueError(f"unknown fund_tick mode: {mode!r}; expected one of {MODES}")


def step_enabled(label: str, mode=None) -> bool:
    active = _ACTIVE_MODE if mode is None else mode
    if active == "all":
        return True
    return label in steps_for_mode(active)


def lock_for_mode(mode: str) -> Path:
    if mode in ("all", "trading"):
        return LOCK
    if mode == "research":
        return LOCK.parent / "tick_research.lock"
    if mode == "fwd_desk":
        return LOCK.parent / "tick_fwd_desk.lock"
    raise ValueError(f"unknown fund_tick mode: {mode!r}; expected one of {MODES}")


class TimedOut(RuntimeError):
    pass


def remaining() -> float:
    return DEADLINE_S - (time.monotonic() - STARTED)


def _spared(procs) -> set:
    """The detached forecast and whatever it started: found by the pid in its lock and by its command line."""
    import psutil
    try:
        lock_pid = int(json.loads(KRONOS_LOCK.read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        lock_pid = None
    keep = set()
    for p in procs:
        try:
            args = p.cmdline()
            if p.pid == lock_pid or all(a in args for a in KRONOS_ARGS):
                keep |= {p.pid} | {c.pid for c in p.children(recursive=True)}
        except psutil.Error:
            continue
    return keep


def kill_tree(pid: int) -> dict:
    """Ends a child and every process under it, except the detached forecast. taskkill /T or a job object would end that too: it is a
    descendant of fwd_desk and, started without breakaway, would be in fwd_desk's job."""
    try:
        import psutil
    except ImportError:                                            # without psutil only the child itself can be found
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        return {"killed": [pid], "spared": [], "alive": [], "note": "no psutil: grandchildren not reached"}
    try:
        root = psutil.Process(pid)
        try:
            root.suspend()                                         # it can start nothing more while its tree is read
        except psutil.Error:
            pass
        procs = [root] + root.children(recursive=True)
    except psutil.NoSuchProcess:
        return {"killed": [], "spared": [], "alive": []}
    keep = _spared(procs)
    victims = [p for p in procs if p.pid not in keep]
    if pid in keep:
        try:
            root.resume()
        except psutil.Error:
            pass
    for p in victims:
        try:
            p.kill()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(victims, timeout=15)
    return {"killed": [p.pid for p in victims], "spared": sorted(keep), "alive": [p.pid for p in alive]}


def run_child(label: str, code: str, limit_s: float, own_allowance: bool = False) -> str:
    """code in its own process, for at most limit_s and never past the deadline unless own_allowance. Past it, the child's whole tree is
    ended (kill_tree), the kill is logged and the step raises TimedOut."""
    import subprocess
    budget = limit_s if own_allowance else min(limit_s, remaining())
    if budget <= 0:
        raise TimedOut(f"not started: {-remaining():.0f} s past the {DEADLINE_S // 60}-minute deadline")
    p = subprocess.Popen([sys.executable, "-X", "faulthandler", "-c", code], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                         text=True, encoding="utf-8", errors="replace")
    try:
        out, err = p.communicate(timeout=budget)
    except subprocess.TimeoutExpired:
        k = kill_tree(p.pid)
        try:
            p.communicate(timeout=30)
        except subprocess.TimeoutExpired:                          # a survivor still holds the pipes; the child itself is gone
            pass
        print(f"{label} killed at {budget:.0f} s, {time.monotonic() - STARTED:.0f} s into the tick:", json.dumps(k))
        raise TimedOut(f"killed after {budget:.0f} s")
    if p.returncode:
        # A native crash prints its stack first and the extension module list last, so the tail alone hid where it happened (2026-11-12 03:06)
        keep = Path(CHILD_ERRORS) / f"{label}_{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}.txt"
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text(f"exit {p.returncode}\n{err}", encoding="utf-8")
        head = err[:600] if "Fatal Python error" in err or "Windows fatal exception" in err else err[-600:]
        raise RuntimeError(f"exit {p.returncode}, full stderr in {keep}: {head}")
    return out.strip()[-400:]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def acquire_lock(lock_path=None) -> bool:
    lock = LOCK if lock_path is None else Path(lock_path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {now_iso()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            if time.time() - lock.stat().st_mtime > LOCK_STALE_S:
                lock.unlink(missing_ok=True)
                continue
            return False
    return False


def write_health(ok: bool, info: dict):
    from apex.fsutil import read_json_safe, write_durable
    h = read_json_safe(HEALTH, {}) if HEALTH.exists() else {}
    if not isinstance(h, dict):
        h = {}
    h["last_attempt"] = now_iso()
    if _STEP_TIMES:
        steps = h.get("steps_s") if isinstance(h.get("steps_s"), dict) else {}
        steps.update(_STEP_TIMES)
        h["steps_s"] = steps
    if ok:
        h.update(last_ok=h["last_attempt"], consecutive_errors=0, **info)
    else:
        h.update(last_error=h["last_attempt"], error=info.get("error"), consecutive_errors=int(h.get("consecutive_errors", 0)) + 1)
    write_durable(HEALTH, json.dumps(h, indent=2))


def build_fund():
    from apex.desk.execution import HyperliquidTestnetVenue
    from apex.fund.fund import BOOK_COST_BP, Fund, FundVenue
    from apex.live.crypto_book import HyperliquidFeed, _post
    choice = os.environ.get("APEX_DESK_VENUE", "paper").lower()
    if choice == "paper":
        venue = FundVenue(STATE, HyperliquidFeed().mids, cost_bp=BOOK_COST_BP)
    elif choice == "hl_testnet":
        venue = HyperliquidTestnetVenue()
    else:
        raise ValueError(f"unknown APEX_DESK_VENUE {choice!r}; use paper or hl_testnet")

    def volumes():
        meta, ctx = _post({"type": "metaAndAssetCtxs"})
        return {m["name"]: float(c["dayNtlVlm"]) for m, c in zip(meta["universe"], ctx)}
    return Fund(venue, volumes=volumes)


def mainnet_quiet():
    """The watcher of the armed mainnet loop (apex/live/quiet_alert.py) has its own loop, looking every minute. This is its backstop:
    while that loop is not running the same check is made here once an hour. Reads state files only; nothing is sent unless mainnet is armed."""
    from apex.live import quiet_alert
    return quiet_alert.backstop()


def latency():
    """One line an hour in state/app/latency.jsonl: how long this PC takes to reach Hyperliquid (apex/app/latency_log.py). Public reads only.
    Its own process with a short limit, so a network that hangs costs the hour's line and nothing else."""
    return run_child("latency", "import json; from apex.app import latency_log; print(json.dumps(latency_log.record(), default=str))", LATENCY_LIMIT_S)


def note_step(label, error=None):
    """Keeps HEALTH's failed_steps: {step: {at, type, count}} for every step whose last run raised, removed when it next succeeds
    (apex/hl_status.py reports them). A failed step used to be a traceback in the log and nothing else. With nothing failing and nothing
    recorded the file is not written. The exception's type only: its text can hold an address or a path."""
    try:
        h = json.loads(HEALTH.read_text(encoding="utf-8")) if HEALTH.exists() else {}
        failed = h.get("failed_steps") if isinstance(h, dict) and isinstance(h.get("failed_steps"), dict) else {}
        if error is None:
            if label not in failed:
                return
            failed.pop(label)
        else:
            before = failed.get(label) if isinstance(failed.get(label), dict) else {}
            failed[label] = {"at": now_iso(), "type": type(error).__name__, "count": int(before.get("count") or 0) + 1}
            from apex.netcause import net_caused
            if net_caused(error):                                      # the status page folds these into one "internet" line
                failed[label]["net"] = True
                from apex.netcause import dns_caused
                if dns_caused(error):                                  # named as the PC's DNS, not the internet
                    failed[label]["dns"] = True
        if not isinstance(h, dict):
            h = {}
        h["failed_steps"] = failed
        from apex.fsutil import write_durable
        write_durable(HEALTH, json.dumps(h, indent=2))
    except Exception as e:                                             # bookkeeping: it must never stop a step or the tick
        print("step record not written:", type(e).__name__)


def max1k_live(path: Path = Path("state/testnet/runner.txt")) -> bool:
    """stack_max_1k is retired (2026-11-20): its paper twin runs only while the testnet copy runs it, so a switch back still works."""
    try:
        return path.read_text(encoding="utf-8").strip() == "stack_max_1k"
    except OSError:
        return False


_STEP_TIMES: dict = {}


def _record_step_time(label: str, secs: float) -> None:
    """Audit Y02 (PC): record per-step wall-clock durations in memory; flushed once into health.json['steps_s']."""
    _STEP_TIMES[label] = round(float(secs), 2)


def flush_step_times() -> None:
    """Persist accumulated _STEP_TIMES into health.json['steps_s'] durably."""
    if not _STEP_TIMES:
        return
    try:
        from apex.fsutil import read_json_safe, write_durable
        h = read_json_safe(HEALTH, {}) if HEALTH.exists() else {}
        if not isinstance(h, dict):
            h = {}
        steps = h.get("steps_s") if isinstance(h.get("steps_s"), dict) else {}
        steps.update(_STEP_TIMES)
        h["steps_s"] = steps
        write_durable(HEALTH, json.dumps(h, indent=2))
    except Exception:
        pass


def isolated(label, fn):
    if not step_enabled(label):
        return
    t0 = time.monotonic()
    try:
        print(label, json.dumps(fn(), default=str)[:800])
    except TimedOut as e:
        print(label, "timed out:", e)
        note_step(label, e)
        _record_step_time(label, time.monotonic() - t0)
        return
    except Exception as e:
        print(label, "failed")
        traceback.print_exc()
        note_step(label, e)
        _record_step_time(label, time.monotonic() - t0)
        return
    note_step(label)
    _record_step_time(label, time.monotonic() - t0)


def main(argv=None, *, redirect_log: bool = True) -> int:
    global _ACTIVE_MODE, STARTED
    args = parse_args(argv)
    mode = args.mode
    if redirect_log:
        try:                                                               # a full disk or a locked log must not stop the tick, or its alerts (lane E1)
            if LOG.exists() and LOG.stat().st_size > 5_000_000:
                LOG.replace(LOG.with_suffix(".log.1"))
            log = open(LOG, "a", encoding="utf-8", buffering=1)
        except OSError:
            log = open(os.devnull, "w", encoding="utf-8")
        sys.stdout = sys.stderr = log
    STARTED = time.monotonic()
    _STEP_TIMES.clear()
    print(f"--- {now_iso()} fund tick" if mode == "all" else f"--- {now_iso()} fund tick (mode={mode})")
    lock_path = lock_for_mode(mode)
    if not acquire_lock(lock_path):
        print("another cycle is running; skipped" if mode == "all" else f"another {mode} cycle is running; skipped")
        return 0
    prev_mode = _ACTIVE_MODE
    _ACTIVE_MODE = mode
    try:
        def beat():
            from apex.alert_config import beat as b
            return b("tick")                                           # at the start too: the quiet_alert loop and an outside check see the tick alive
        isolated("beat", beat)

        def hl_limits():
            from apex.live import hl_core_exec as hx
            return hx.hourly(limits_only=True)
        isolated("hl_limits", hl_limits)                               # first: the older fund cycle below can raise, and scoring can take 15 minutes

        def stack_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True)
        isolated("stack_limits", stack_limits)

        def stack_c_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, capped=True)
        isolated("stack_c_limits", stack_c_limits)

        def stack_n_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, netted=True)
        isolated("stack_n_limits", stack_n_limits)

        def stack_max_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, maxed=True)
        isolated("stack_max_limits", stack_max_limits)

        def stack_max_1k_limits():
            from apex.live import stack_exec
            if not max1k_live():                                        # retired 2026-11-20 unless the testnet copy runs it
                return {"status": "retired", "why": "stack_max_1k runs only while state/testnet/runner.txt names it"}
            return stack_exec.hourly(limits_only=True, max1k=True)
        isolated("stack_max_1k_limits", stack_max_1k_limits)

        def stack_all_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, everything=True)
        isolated("stack_all_limits", stack_all_limits)

        def stack_best_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, best=True)
        isolated("stack_best_limits", stack_best_limits)

        def stack_dyn_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, dyn=True)
        isolated("stack_dyn_limits", stack_dyn_limits)

        def stack_combo_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, combo=True)
        isolated("stack_combo_limits", stack_combo_limits)

        def stack_lab_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, lab=True)
        isolated("stack_lab_limits", stack_lab_limits)

        def stack_core_limits():
            from apex.live import stack_exec
            return stack_exec.hourly(limits_only=True, core=True)
        isolated("stack_core_limits", stack_core_limits)
        isolated("mainnet_quiet", mainnet_quiet)                       # before the older fund cycle, which can raise and end the tick

        fund_rec: dict = {}

        def fund():
            """The older fund cycle, isolated like every other step: one 502 or reset on its allMids read used to end the whole hour."""
            try:
                rec = build_fund().cycle()
            except Exception as e:
                write_health(False, {"error": repr(e)[:400]})
                raise
            fund_rec["rec"] = rec
            write_health(True, {"reason": rec["risk"]["reason"], "failed_orders": rec["execution"]["failed"], "equity": rec["equity_after"]})
            return {"approved": rec["risk"]["approved"], "reason": rec["risk"]["reason"], "orders": len(rec["execution"]["orders"]), "failed": rec["execution"]["failed"], "equity": rec["equity_after"]}
        isolated("fund", fund)

        def shadow_book():
            from apex.desk import shadow
            return shadow.run()["last_bar"] if shadow.due() else "not_due"

        def macro():
            from apex.fund import macro_shadow
            return macro_shadow.run() if macro_shadow.due() else "not_due"

        def hl_books():
            from apex.fund import hl_shadow
            return hl_shadow.run() if hl_shadow.due() else "not_due"

        def hl_core_exec():
            from apex.live import hl_core_exec as hx
            return hx.hourly()                                         # testnet only if switched on: this module has no mainnet path

        def committee():
            from apex.fund.committee import build, run_round
            return run_round(build(os.environ))

        def memo():
            from apex.desk.analyst import load_cached_panel
            from apex.fund.committee import build
            c = build(os.environ)
            if c.client is None:
                return {"status": "off"}
            rec = fund_rec.get("rec")
            if rec is None:
                return {"status": "no fund record this hour"}
            macro_summary = STATE / "macro_shadow" / "summary.json"
            book = ROOT / "state" / "crypto_book" / "health.json"
            return c.write_memo({"fund": {k: rec[k] for k in ("equity_after", "positions_after", "funding_paid", "level", "pods", "data_age_h")},
                                 "paper_book_health": json.loads(book.read_text(encoding="utf-8")) if book.exists() else None,
                                 "macro_shadow": json.loads(macro_summary.read_text(encoding="utf-8")) if macro_summary.exists() else None,
                                 "committee_scorecard": c.scorecard(load_cached_panel()[0])})
        isolated("shadow", shadow_book)
        isolated("macro", macro)
        isolated("hl_books", hl_books)
        isolated("hl_core_exec", hl_core_exec)
        def unlocks():
            from apex.data import unlocks as u
            if not u.stale():
                return "not_due"
            u.download()
            return "refreshed"
        isolated("unlocks", unlocks)

        def estate():
            from apex.fund import estate_shadow
            return estate_shadow.run(budget_s=ESTATE_BUDGET_S) if estate_shadow.due() else "not_due"     # rules from the owner's other projects, no capital
        isolated("estate", estate)                                     # before the stack passes: their bayes_band, chassis and superatr sleeves
                                                                       # read the bars it refreshes, and after them they traded an hour late

        def stack():
            from apex.live import stack_exec
            return stack_exec.hourly()                                 # paper; a testnet copy too only if APEX_STACK_TESTNET names it
        isolated("stack", stack)

        def stack_c():
            from apex.live import stack_exec
            return stack_exec.hourly(capped=True)                      # paper only, as above
        isolated("stack_c", stack_c)

        def stack_n():
            from apex.live import stack_exec
            return stack_exec.hourly(netted=True)                      # paper only, as above
        isolated("stack_n", stack_n)

        def stack_max():
            from apex.live import stack_exec
            return stack_exec.hourly(maxed=True)                       # full_stack_max, as above
        isolated("stack_max", stack_max)

        def stack_max_1k():
            from apex.live import stack_exec
            if not max1k_live():                                        # retired 2026-11-20 (APEX 2.0 build queue): its records are kept
                return {"status": "retired", "why": "stack_max_1k runs only while state/testnet/runner.txt names it"}
            return stack_exec.hourly(max1k=True)                       # stack_max concentrated at a fixed $1,000: the testnet copy's paper twin
        isolated("stack_max_1k", stack_max_1k)

        def stack_all():
            from apex.live import stack_exec
            return stack_exec.hourly(everything=True)                  # stack_max plus the chassis rules (HL_EDGE section 73)
        isolated("stack_all", stack_all)

        def stack_best():
            from apex.live import stack_exec
            return stack_exec.hourly(best=True)                        # stack_all plus the owner's three forward picks (HL_EDGE section 76)
        isolated("stack_best", stack_best)

        def stack_dyn():
            from apex.live import stack_exec
            return stack_exec.hourly(dyn=True)                         # every sleeve, governed shares (HL_EDGE section 77)
        isolated("stack_dyn", stack_dyn)

        def stack_combo():
            from apex.live import stack_exec
            return stack_exec.hourly(combo=True)                       # half stack_best fixed, half stack_dyn governed (HL_EDGE section 80)
        isolated("stack_combo", stack_combo)

        def profit_lock():
            from apex import profit_lock as pl
            return pl.tick()                                           # paper only, after stack_combo's pass: reads that book's files, writes its own, trades nothing
        isolated("profit_lock", profit_lock)

        def mainnet_readiness():
            from apex.live import mainnet
            return {"ready": mainnet.readiness().get("ready")}         # the Go live checklist stays current; reads only, signs nothing
        isolated("mainnet_readiness", mainnet_readiness)

        def notices():
            from apex.app import data
            return {"sent": data.announce()}                           # once each: strategies ready for review, admissions and cuts (HL_EDGE 82)
        isolated("notices", notices)

        def stack_lab():
            from apex.live import stack_exec
            return stack_exec.hourly(lab=True)                         # full_stack_c plus the lab's five rules, as above
        isolated("stack_lab", stack_lab)

        def stack_core():
            from apex.live import stack_exec
            return stack_exec.hourly(core=True)                        # carry at 3x, the hedge, the fade and bayes_band at 0.25 (HL_EDGE 109)
        isolated("stack_core", stack_core)

        def alloc_shadow():                                            # APEX 2.0, shadow only: clone guard and account net cap on paper shares (docs/HL_EDGE.md 112)
            return run_child("alloc_shadow", "import json; from apex.fund import alloc_shadow; print(json.dumps(alloc_shadow.tick(), default=str))", 120)
        isolated("alloc_shadow", alloc_shadow)

        def ledger_recon():                                            # APEX 2.0: the testnet account's journal against Hyperliquid's own fills,
            from apex.fund import ledger_recon as lr                   # funding and value, once a day at 00 UTC; alert line only
            addr = os.environ.get("HL_TESTNET_ADDRESS", "").strip()
            if time.gmtime().tm_hour != 0:
                return {"status": "not due"}
            if not addr:
                return {"status": "skipped", "why": "HL_TESTNET_ADDRESS is not set in this process"}
            runner = (Path("state/testnet/runner.txt").read_text(encoding="utf-8").strip() if Path("state/testnet/runner.txt").exists() else "stack")
            from apex import runner_names as rn
            if runner not in rn.STACK_RUNNERS:                         # a name from a file never goes into a path unchecked (security review)
                return {"status": "skipped", "why": f"runner.txt names no known runner ({runner[:40]!r})"}
            rep = lr.run(addr, Path(f"state/hl_core_exec/{runner}/testnet/journal.jsonl"), hours=24, testnet=True)
            return {"line": rep.get("line")}
        isolated("ledger_recon", ledger_recon)

        def whale_exit():                                              # HL_EDGE 110, cluster 281: shadow only, records stack_core's paper legs and scores events
            return run_child("whale_exit", "import json; from apex import whale_exit as we; print(json.dumps(we.tick(), default=str))", 10 * 60)
        isolated("whale_exit", whale_exit)

        def copy_book():                                               # HL_EDGE 113: paper only, rebuilt from the snapshots and vets; no network
            return run_child("copy_book", "import json; from apex import copy_book as cb; print(json.dumps(cb.run(), default=str))", 5 * 60)
        isolated("copy_book", copy_book)

        def ledger_band_targets():                                     # ESTATE task 34: bayes_band's legs at unit weight, for the ledger's band book
            from apex.fund import ledger
            b = ledger.write_band_targets()
            return {"legs": len(b["legs"]), "as_of": b["as_of"]}
        isolated("ledger_band_targets", ledger_band_targets)

        def ledger():
            """As in hl_tick: after the hour's targets and weekend legs are set, the forward ledger fixes what the books hold before it earns.
            Its own process with a time limit, since it calls outside time-stamp services and a hang must not stop later hours. The limit is
            its own (LEDGER_LIMIT_S), not the tick's deadline, so a slow hour before it can never cut it mid-write."""
            return run_child("ledger", "import json; from apex.fund import ledger; print(json.dumps(ledger.run(), default=str))", LEDGER_LIMIT_S, own_allowance=True)
        isolated("ledger", ledger)

        def hl_outcomes():
            from apex import hl_outcomes as ho
            return ho.tick()                                           # reads and scores only: it has no orders or keys
        isolated("hl_outcomes", hl_outcomes)

        def outcome_taker():
            # HL_EDGE section 70: the taker-flow paper book, from hl_outcomes' records only (no orders, no keys). Catches up every due hour.
            from apex import outcome_taker as ot
            return {"record": ot.record(), "settle": ot.settle()}
        isolated("outcome_taker", outcome_taker)

        def hl_xyz():
            from apex.fund import xyz_shadow
            return xyz_shadow.tick()
        isolated("hl_xyz", hl_xyz)
        def statarb():
            from apex.fund import statarb_shadow                     # HL_EDGE section 72: cross-asset spreads on paper, no capital, no orders
            return statarb_shadow.tick()                             # reads the builder bars hl_xyz just refreshed
        isolated("statarb", statarb)

        def xyz_orb():
            from apex import xyz_orb as orb, hl_xyz as xyz_data
            return orb.tick(funding_fetch=xyz_data._funding)
        isolated("xyz_orb", xyz_orb)                            # forward research after xyz refresh

        isolated("latency", latency)                                   # fast public latency probe before health check & long research steps
        def hl_health():
            from apex.hl_status import alert, record_clock
            record_clock()                                             # the PC clock against Hyperliquid's, for the check below; never raises
            return alert()
        isolated("hl_health", hl_health)                               # Audit Y05: health alerts & heartbeat run BEFORE long research steps (tape_lab/llm_desk/fwd_desk)

        def heartbeat():
            from scripts.hl_tick import heartbeat as hb
            return hb()                                                # the outside check that knows when this PC has stopped (HL_EDGE 85)
        isolated("heartbeat", heartbeat)

        def daily_summary():
            from apex.app import daily
            return daily.send_if_due()                                 # once a day after 00:00 UTC, 08:00 in Bali, when phone alerts are on
        isolated("daily_summary", daily_summary)

        def venue_funding():
            return run_child("venue_funding", "import json; from apex import venue_recorder; print(json.dumps(venue_recorder.record(), default=str))", VENUES_LIMIT_S)
        isolated("venue_funding", venue_funding)                       # Audit Y05: public funding snapshot runs before long research steps

        def tape_lab():
            return run_child("tape_lab", "import json; from apex import tape_lab; print(json.dumps(tape_lab.tick(), default=str))", 20 * 60)
                                                                       # reads the tape and scores fixed signals: no orders, no keys
        isolated("tape_lab", tape_lab)

        def fwd_desk():
            return run_child("fwd_desk", "import json; from apex import fwd_desk; print(json.dumps(fwd_desk.tick(), default=str))", 45 * 60)
                                                                       # records wallet positions, refits the learner, scores forward: public reads only

        def execution_audit():
            from scripts.hl_tick import execution_audit as audit
            return audit()
        isolated("execution_audit", execution_audit)

        def testnet_gap():
            from apex.live import testnet_gap as tg
            g = tg.gap(tg.live_runner())                               # why the testnet copy and its paper runner differ; public candles only
            return {k: g.get(k) for k in ("status", "gap_to_paper_prices", "parts")}
        isolated("testnet_gap", testnet_gap)
        isolated("committee", committee)
        isolated("memo", memo)

        def shocks():
            return run_child("shocks", "import json; from apex import shocks; print(json.dumps(shocks.scan(), default=str))", SHOCKS_LIMIT_S)
        isolated("shocks", shocks)                                     # reads the books, tape, notices and gates already recorded and writes state/shocks: no orders, no signals
        def paper_ideas():                                             # audit 2026-11-21: forward paper records, each OFF until state/fund/paper_ideas/ENABLED_<name>
            return run_child("paper_ideas", "import json; from apex.fund import paper_ideas; print(json.dumps(paper_ideas.tick(), default=str))", PAPER_IDEAS_LIMIT_S)
        isolated("paper_ideas", paper_ideas)                           # paper only: no orders, no keys; pilot_twin is the pilot's book on a paper venue

        def llm_desk():                                                # HL_EDGE 121: forward-scored LLM calls, no orders; off until `python -m apex.llm_desk enable`
            return run_child("llm_desk", "import json; from apex import llm_desk; print(json.dumps(llm_desk.tick(), default=str))", 25 * 60)
        isolated("llm_desk", llm_desk)
        isolated("fwd_desk", fwd_desk)                                 # last: on a Kronos hour it runs past the task's 45-minute limit, and the
                                                                       # scheduler then ends this process; the steps above must not wait behind it.
                                                                       # It gets what is left of DEADLINE_S, and its tree (not the forecast) is ended there
    except Exception as e:
        traceback.print_exc()
        try:
            write_health(False, {"error": repr(e)[:400]})
        except Exception:
            traceback.print_exc()
        return 1
    finally:
        _ACTIVE_MODE = prev_mode
        flush_step_times()
        lock_path.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
