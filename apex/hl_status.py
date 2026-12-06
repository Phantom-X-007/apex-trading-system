"""One view of the Hyperliquid system: python -m apex.hl_status

Says what is healthy and what is not, from what is on disk. Reads only. The exit code is 1 if anything needs attention, so a scheduler can notice.
"""
from __future__ import annotations

import gzip
import json
from . import runner_names as _runner_names  # one runner list (apex/runner_names.py)
import math
import os
import re
import shutil
import subprocess
import sys
import zlib
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import pandas as pd

from apex.tape_io import hour_path, read_path

SHADOW = Path("state/fund/hl_shadow")
EXEC = Path("state/hl_core_exec")
TAPE = Path("data/hl/tape")
TICK_LOG = Path("logs/fund_tick.log")
LEDGER = Path("state/ledger")
ALERTS = Path("state/hl_alerts.json")
ALERT_LOG = Path("logs/hl_alerts.log")
BOOK_STALE_H = 30
RUNNER_STALE_H = 30
MIN_COVERAGE = 0.9
MIN_COVERAGE_HOURS = 24          # too early to judge before a day of tape
WATCH_STALE_H = 3               # the runner's limits are only as good as this hourly look
NOT_TRADING_H = 3               # a testnet copy that runs each hour but has not ended a pass ok for this long is alive, not trading
FLAG_PENDING_MIN = 90           # RESTART is read every 15 minutes and FORCE each hour: one still there after this was not acted on
EVIDENCE_STALE_H = 26           # the evidence copy runs once a day after 02:00 UTC
TESTNET_FLAGS = Path("state/testnet")
EVIDENCE = Path("reports/evidence")
ALERT_LAST = "last_delivery"    # in state/hl_alerts.json: which channels the last alert reached
MAINNET = Path("state/mainnet")
OUTBOX_LATE_MIN = 15            # a mainnet notice still not taken by the phone after this is a problem of its own
MAINNET_READ_STALE_H = 3        # readiness.json's account reading is used for "disarmed with positions open" only while this fresh
CLOCK_SKEW_S = 5.0              # the PC's clock against Hyperliquid's: orders carry a time the exchange checks, and every age here is the PC's.
CLOCK_SKEW_HARD_S = 10.0        # above CLOCK_SKEW_S an alert needs two readings in a row; above this one is enough (the Date header is to the second)
CLOCK_STALE_H = 3
DAILY_REMIND_H = 24             # a problem whose kind starts with one of DAILY_KINDS is sent again this often while it lasts
DAILY_KINDS = ("nothing outside this PC",)
# Real-money problems (audit R-063, 2026-12-05): told again on a timer while they last, 60 -> 120 -> 240 -> 360 min (QUIET's ladder in
# apex/live/quiet_alert.py), the ladder starting again once the problem clears; and listed first and in full in the morning summary.
# Everything else keeps the tell-once rule. Matched on the problem's own text, at its start, so the list is the sources' own wording:
#   mainnet_lines: unreadable risk file (TRIPPED), flat after a limit, DISARMED with positions open, legs near liquidation, reconcile
#     disagreement while armed ("mainnet: the venue and the book disagree"), mainnet notices the phone has not taken;
#   api_wallet_expiry_lines: the mainnet API wallet has EXPIRED (not the 14-day warning);
#   _adl_lines: a mainnet position in the top ADL-risk band;
#   kill_status.status_lines: mainnet ALARM (FLATTEN/HALT not picked up, FLATTEN incomplete, ARMED with a dead loop), carry_exec critical
#     (Stage 2 carry), Zero-cap fleet UNKNOWN fail-closed (Stage 1 fleet).
MONEY_REPEAT_MIN = (60, 120, 240, 360)
MONEY_REPEAT_SLACK_MIN = 5       # the tick is hourly and can start a little early: 55 min after the last reminder counts as the hour
MONEY_PATTERNS = (
    r"mainnet(?:'s |\s+is\s|\s+legs\s|:\s)",
    r"mainnet API wallet expired\b",
    r"\d+ mainnet notice\(s\) have not reached the phone",
    r"ALARM: (?:FLATTEN|HALT|mainnet)\b",
    r"carry_exec \(",
    r"Zero-cap fleet ",
    r"\S+ \S+ is in the top ADL-risk band",
)
_MONEY_RX = re.compile("|".join(f"(?:{p})" for p in MONEY_PATTERNS))
TAPE_STALE_MIN = 10
TRADE_STALE_H = 3
TARGET_TAPE_GRACE_H = 3          # the recorder looks hourly and this reads the last full hour, so a new coin can take two hours to show
MIN_DISK_GB = 40.0
MEMORY_WARN_GB = 15.0
MIN_COMMIT_GB = 8.0              # below this Python cannot reliably start, so scoring and the runner fail too
HEDGE_GAP_ALERT = 0.01
FADE_ALERT_SIZE = "10000"
MARGIN_ALERT = 1.0
FUNDING_STALE_H = 12             # bayes_band's record is charged funding to here; older and its stored days miss what was paid
RETIRED_RUNNERS = frozenset({"stack_max_1k"})  # retired 2026-11-20 in scripts/fund_tick.py unless state/testnet/runner.txt names it
XYZ_BOOKS = ("full_stack", "full_stack_7", "full_stack_w", "full_stack_c", "full_stack_c2", "full_stack_u", "full_stack_u30", "full_stack_n", "full_stack_m", "full_stack_b", "full_stack_90", "full_stack_max", "stack_guard", "multi_fade_25", "multi_fade_50", "multi_fade_100", "weekend_fade", "weekend_nh", "twin_gap", "lever_gap", "premium_fade", "night_fade", "overnight", "xyz_carry", "xyz_crowd", "dex_gap")
BOOKS = ("pm_core_n", "pm_core_m", "pm_core_b", "pm_core_band", "pm_core_slow", "pm_core_90", "unlock_30_hl", "unlock_hl", "xs_ml_net", "pm_core_10", "pm_core_15", "pm_core_20", "hl_core", "multi_10", "multi_20", "multi_30", "core_turbo_20", "core_turbo_30", "hype_carry", "binance_carry", "floor_carry", "rotation_calm")


def _json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _age_h(iso: Optional[str], now: pd.Timestamp) -> Optional[float]:
    if not iso:
        return None
    try:
        stamp = pd.Timestamp(iso)
        if stamp is pd.NaT:
            return None
        if stamp.tzinfo is not None:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        current = pd.Timestamp(now)
        if current.tzinfo is not None:
            current = current.tz_convert("UTC").tz_localize(None)
        return float((current - stamp) / pd.Timedelta(hours=1))
    except (ValueError, TypeError, OverflowError):            # a half-written or hand-edited file: no age, and the caller says which file
        return None


def _file_age(d: dict, key: str, name, now: pd.Timestamp, bad: List[str]) -> Optional[float]:
    """The age of d[key] in hours. One malformed summary used to raise TypeError and blank the whole health page ("hl_status.check
    failed", 2026-11-18): now it is one problem naming the file, and every other check still runs."""
    age = _age_h(d.get(key), now)
    if age is None:
        bad.append(f"{name} has no readable '{key}' time (malformed or half-written), so its age cannot be checked")
    return age


def _ago(age: Optional[float], unit: str = "h") -> str:
    return "at an unknown time" if age is None else f"{age:.1f} {unit} ago"


def commit_free_gb() -> Optional[float]:
    """Memory plus page file still available to programs. None where it cannot be read. apex/sysmem.py (lane E2) answers on Linux too
    (MemAvailable + SwapFree, capped by a container's limit); before that module is merged, Windows only as before."""
    try:
        from .sysmem import commit_free_gb as _sysmem
    except ImportError:
        _sysmem = None
    if _sysmem is not None:
        try:
            return _sysmem()
        except Exception:
            pass
    if sys.platform != "win32":
        return None
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in ("phys", "phys_free", "page", "page_free", "virt", "virt_free", "ext")]

    st = Status()
    st.length = ctypes.sizeof(Status)
    return st.page_free / 1e9 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) else None


def tape_coverage(hours, now: pd.Timestamp) -> Optional[float]:
    """Share of hours with any tape, from the first hour to now. hours are 'YYYY-MM-DD/HH', as filed."""
    stamps = []
    for h in hours:
        try:
            stamps.append(pd.Timestamp(h.replace("/", " ") + ":00"))
        except ValueError:
            continue
    if not stamps:
        return None
    span = int((now.floor("h") - min(stamps)) / pd.Timedelta(hours=1)) + 1
    return min(len(stamps) / max(span, 1), 1.0)


def untaped_targets(shadow: Path, tape: Path, now: pd.Timestamp) -> List[str]:
    """Markets the book wants that the last full hour of tape does not hold. New targets get time to reach the tape, and a missing hour is the recorder check's to report."""
    p = Path(shadow) / "hl_core_targets.json"
    t = _json(p)
    hour = now.floor("h") - pd.Timedelta(hours=1)
    f = hour_path(tape, "book", hour.strftime("%Y-%m-%d"), hour.strftime("%H"))
    if not t or not f.exists() or now - pd.Timestamp(p.stat().st_mtime, unit="s") < pd.Timedelta(hours=TARGET_TAPE_GRACE_H):
        return []
    try:
        seen = set(read_path(f, usecols=["coin"])["coin"])
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError, ValueError):
        return []
    from .hl_recorder import HYPE_SPOT                    # here because the recorder imports this module
    return sorted((set(t.get("binance_sleeve_perps", {})) | {"HYPE", HYPE_SPOT}) - seen)


def _jsonl(p: Path) -> List[dict]:
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return out


FUNDING_STOP_LATE_H = 1.5       # a funding-stopped leg still held this long after its stop was not cut


def _is_retired_runner(mode: str, flags_dir: Optional[Path] = None) -> bool:
    """True when `mode` is a retired stack runner that is not currently selected in state/testnet/runner.txt."""
    if mode not in RETIRED_RUNNERS:
        return False
    try:
        active = (Path(TESTNET_FLAGS if flags_dir is None else flags_dir) / "runner.txt").read_text(encoding="utf-8").strip()
    except OSError:
        active = ""
    return active != mode


def _is_skipped_fill(f: dict) -> bool:
    from .desk.execution import is_venue_skip
    return bool(f.get("skipped")) or is_venue_skip(f)


def failed_detail(journal: Path, look_back: int = 48) -> str:
    """Which orders failed in the latest cycle, why, and for how many cycles in a row (SPX, 2026-11-13: a close with no testnet seller
    inside the price band failed every hour and the alert never said which order or why). Empty when the journal cannot be read."""
    try:
        rows = [json.loads(s) for s in Path(journal).read_text(encoding="utf-8").splitlines()[-look_back:] if s.strip()]
    except (OSError, ValueError):
        return ""
    def failed(r):
        return {f.get("coin"): str(f.get("error") or "") for f in (r.get("fills") or [])
                if isinstance(f, dict) and not f.get("ok") and not _is_skipped_fill(f)}
    rows = [r for r in rows if r.get("fills")]
    if not rows or not failed(rows[-1]):
        return ""
    parts = []
    for coin, err in sorted(failed(rows[-1]).items()):
        n = 0
        for r in reversed(rows):
            if coin not in failed(r):
                break
            n += 1
        why = "no resting order inside the price band (thin testnet book), retried each cycle" if "could not immediately match" in err.lower() else err[:80]
        parts.append(f"{coin}: {why}, {n} cycle{'s' if n != 1 else ''} in a row")
    return " (" + "; ".join(parts) + ")"


STUCK_CLOSE_SHARE = 0.05


def stuck_closes_only(journal: Path, equity: float, share: float = STUCK_CLOSE_SHARE) -> bool:
    """True when every failed order of the latest cycle was a reduce-only order the testnet could not match, and together they are at most
    share of equity at their mids. Anything unreadable is False, so it alerts."""
    try:
        last = next(json.loads(s) for s in reversed(Path(journal).read_text(encoding="utf-8").splitlines()) if s.strip())
    except (OSError, ValueError, StopIteration):
        return False
    bad = [f for f in (last.get("fills") or []) if isinstance(f, dict) and not f.get("ok") and not _is_skipped_fill(f)]
    orders = {o.get("coin"): o for o in (last.get("orders") or []) if isinstance(o, dict)}
    if not bad or equity <= 0:
        return False
    total = 0.0
    for f in bad:
        o = orders.get(f.get("coin"))
        if not o or not o.get("reduce_only") or "could not immediately match" not in str(f.get("error") or "").lower():
            return False
        total += abs(float(o.get("qty") or 0.0)) * float(o.get("mid") or 0.0)
    return total <= share * equity


def funding_stop_lines(d: Path, now: pd.Timestamp, held: Optional[dict] = None, label: str = "") -> Tuple[List[str], List[str]]:
    """Coins a runner holds out under the funding stop (apex/live/stack_exec.py FUNDING_STOP_RATE), and an alert for one still held after it."""
    stopped = _json(Path(d) / "funding_stop.json").get("stopped") or {}
    if not stopped:
        return [], []
    parts = []
    for c, st in sorted(stopped.items()):
        since = _age_h(st.get("since"), now)
        calm = _age_h(st.get("calm_since"), now)
        parts.append(f"{c} {'short' if int(st.get('side', 0)) < 0 else 'long'} at {float(st.get('rate', 0)) * 100:.2f} %/h, "
                     f"{'?' if since is None else f'{since:.0f} h'} ago" + (f", calm {calm:.0f} of 24 h" if calm is not None else ""))
    bad = [f"{label}funding-stopped {c} is still held {(_age_h(stopped[c].get('since'), now) or 0):.1f} h after its stop"
           for c in sorted(stopped) if held and float(held.get(c) or 0) and (_age_h(stopped[c].get("since"), now) or 0) > FUNDING_STOP_LATE_H]
    return [f"  funding stopped (held out): {'; '.join(parts)}"], bad


TRIP_CLEAR = (' Once understood, remove "tripped" from risk.json by hand (and reset its "peak"); the account\'s own record, "real", '
              'starts afresh with it')


def exit_due_alerts(run: dict, skip: Sequence[str] = ()) -> List[str]:
    """Reductions (whole closes, trims, part fills) stack_exec has found not filled in full for EXIT_DUE_ALERT or more hourly passes, from
    a runner's last_run.json. A coin named in a line of skip (the testnet's stuck whole closes, which say more) is left to that line."""
    from .live import stack_exec
    out = []
    for c, n in sorted(stack_exec.exits_due_counts(run).items()):
        if n >= stack_exec.EXIT_DUE_ALERT and not any(f" {c} " in f" {x} " for x in skip):
            out.append(f"the reduction of {c} has not filled in full for {n} hourly passes (retried every hour, reductions only)")
    return out


def testnet_lines(mode: str, d: Path, now: pd.Timestamp) -> Tuple[List[str], List[str]]:
    """A stack runner's testnet copy (apex/live/stack_testnet.py), if it has ever been switched on: its state, and its real fills' cost against paper's."""
    from .desk.execution import SLIP_BP, TAKER_BP
    t = Path(d) / "testnet"
    st = _json(t / "testnet_status.json")
    fills = [f for f in _jsonl(Path(d) / "testnet_fills.jsonl") if f.get("ok")]
    if not st and not fills:
        return [], []
    if st.get("status") == "handed_over":               # the copy now runs another runner (stack_testnet.handover); this record has ended
        return [f"Runner {mode} TESTNET: handed over to {st.get('to')} at {str(st.get('ran'))[:16]} UTC; its record ends there"], []
    lines, bad = [], []
    run, risk = _json(t / "last_run.json"), _json(t / "risk.json")
    if run.get("equity") is None:                       # last_run.json carries no equity; the journal's last line does
        last = _jsonl(t / "journal.jsonl")[-1:]
        if last and last[0].get("equity") is not None:
            run = {**run, "equity": round(float(last[0]["equity"]), 2)}
    age = _age_h(st.get("ran"), now)
    slip = [float(f["slippage_bp"]) for f in fills if f.get("slippage_bp") is not None]
    fee = [float(f["fee_bp"]) for f in fills if f.get("fee_bp") is not None]
    cost = (f"average slippage {sum(slip) / len(slip):+.1f} bp over {len(slip)} real fills against {SLIP_BP:.1f} bp assumed on paper"
            + (f", fees {sum(fee) / len(fee):.1f} bp against {TAKER_BP:.1f}" if fee else "")) if slip else "no real fills yet"
    lines.append(f"Runner {mode} TESTNET: {st.get('status', '?')} {'' if age is None else f'{age:.1f} h ago'}, latest cycle {run.get('status')}, "
                 f"equity {run.get('equity', 'n/a')}; {cost}")
    if st.get("real_legs") is not None:
        lines.append(f"  testnet legs {','.join(st['real_legs']) or 'none'}; paper shadow legs (no testnet market) {','.join(st.get('shadow_legs') or []) or 'none'}; spot {st.get('spot')}")
    from .live import testnet_gap
    split = testnet_gap.status_line(Path(d).name, Path(d).parent)       # why it differs from paper, once that has been computed
    if split:
        lines.append(split)
    fl, fb = funding_stop_lines(t, now, label=f"{mode} testnet copy: ")
    lines += fl
    bad += fb
    if st.get("status") in ("refused", "fallback_paper", "unsnapshotted"):
        bad.append(f"{mode} testnet copy: {st.get('reason')}")
    sp = st.get("shadow_pass") if st.get("status") == "fallback_paper" else None
    if isinstance(sp, dict) and sp.get("status") in ("tripped", "expired", "error"):      # stack_testnet.shadow_only_pass
        bad.append(f"{mode} testnet copy's shadow-only pass {sp['status']}: {str(sp.get('reason') or '')[:300]}")
    if age is not None and age > WATCH_STALE_H:
        bad.append(f"{mode} testnet copy has not run for {age:.0f} h, so its limits are not being checked")
    if age is None and st:
        bad.append(f"{t / 'testnet_status.json'} has no readable 'ran' time (malformed or half-written), so whether the {mode} testnet copy runs is unknown")
    # Alive but not trading: every fallback pass rewrites `ran`, so the line above never fires while the copy keeps falling back
    # (12 hours of "could not read the account's margin mode (ConnectionError)", 2026-11-17/18). last_ok is the last pass that ended ok.
    ok_age = _age_h(st.get("last_ok"), now)
    if st.get("status") != "ok" and ok_age is not None and ok_age > NOT_TRADING_H:
        why = f"{st.get('status', '?')}: {str(st.get('reason') or 'no reason recorded')[:300]}"
        lines.append(f"  no ok pass for {ok_age:.1f} h (last at {str(st.get('last_ok'))[:16]} UTC): the copy is alive but not trading")
        bad.append(f"{mode} testnet copy is alive but has not completed an ok pass for {ok_age:.0f} h, so it is not trading or checking its limits. Latest pass {why}")
    if run.get("failed"):
        msg = f"{mode} testnet copy's latest cycle had {run['failed']} failed orders" + failed_detail(t / "journal.jsonl")
        # A close with no testnet seller can only leave a small position the book no longer wants, and it is retried every cycle. Up to
        # STUCK_CLOSE_SHARE of equity it is a line, not an alert, or it raised the hourly alert all day (SPX, 2026-11-13/14). A failed
        # opening order, or anything larger, still alerts.
        if stuck_closes_only(t / "journal.jsonl", float(st.get("equity") or run.get("equity") or 0.0)):
            lines.append("  " + msg + "; a small close only, so not an alert")
        else:
            bad.append(msg)
    from .live import stack_testnet
    stuck = stack_testnet.stuck_alerts(t)
    dues = exit_due_alerts(run, skip=stuck)
    if len(stuck) + len(dues) >= 3:                                     # thin testnet books: one line naming them, not one each (owner, 2026-11-19)
        coins = sorted({m.group(1) for a in stuck + dues for m in re.finditer(r"(?:whole close of|reduction of) (\S+)", a)})
        msg = (f"{mode} testnet copy: {len(stuck) + len(dues)} exits the thin testnet books have not filled ({', '.join(coins)}); "
               f"retried every hour, reductions only, whole closes escalating up to 5%")
        longest = max([int(m.group(1)) for a in stuck + dues for m in re.finditer(r"for (\d+) hourly passes", a)] or [0])
        if longest >= STUCK_ALERT_PASSES:                               # a day without a seller: worth the owner's look
            bad.append(msg + f" (the oldest for {longest} hours)")
        else:                                                           # the practice exchange's thin books: nothing for the owner to do
            lines.append("  " + msg + "; a status line, not an alert, until one is stuck a day")
        lines += ["  " + a for a in stuck] + [f"  testnet copy: {a}" for a in dues]
    else:
        bad += [f"{mode} {a}" for a in stuck]                           # a book skip is not a failed order, so the line above never sees it
        bad += [f"{mode} testnet copy: {a}" for a in dues]
    if run.get("status") == "flatten_incomplete":                       # hl_core_exec.cycle: closes the book could not take
        bad.append(f"{mode} testnet copy's flatten left {run.get('unclosed')} position(s) open: {','.join(run.get('flatten_left') or [])}")
    if run.get("status") == "error":
        bad.append(f"{mode} testnet copy's latest cycle stopped part way: read {t / 'journal.jsonl'}")
    if risk.get("tripped"):
        bad.append(f"{mode} testnet copy is flat after a limit: {risk['tripped']}." + TRIP_CLEAR)
    from .live import reconcile                                         # report only: the account against the copy's own record, each pass
    rl, rb = reconcile.status_lines(t / reconcile.FILE, f"{mode} testnet copy", now)
    lines += rl
    bad += rb
    return lines, bad


FAST_STALE_MIN = 20              # the fast watch runs every 5 minutes and skips :05-:09, so a 10-minute gap is normal


LOCK_HELD_MIN = 25                  # the fast watch skipped this long behind one lock holder: it may be hung (the OS lock is never taken over)


def fast_watch_lines(exec_dir: Path, now: pd.Timestamp) -> Tuple[List[str], List[str]]:
    """The five-minute limit watch (apex/live/fast_watch.py) from its heartbeat. An alert only while its loop is meant to be running."""
    hb = _json(Path(exec_dir) / "fast_watch.json")
    if not hb.get("ran"):
        return ["fast watch: not started (python -m apex.live.fast_watch --loop)"], []
    age = _age_h(hb["ran"], now)
    if age is None:
        return ["fast watch: last ran at an unknown time"], [f"{Path(exec_dir) / 'fast_watch.json'} has no readable 'ran' time (malformed or half-written), so whether the fast watch runs is unknown"]
    age *= 60
    if hb.get("stopped"):
        return [f"fast watch: stopped by hand at {str(hb['stopped'])[:16]}, last ran {age:.0f}m ago"], []
    fired = [f"{k} ({', '.join((v.get('reasons') or []) + (v.get('moves') or []))})" for k, v in (hb.get("runners") or {}).items() if v.get("fired")]
    lines = [f"fast watch: last ran {age:.0f}m ago, {hb.get('status')}" + (f"; ran a limit pass for {'; '.join(fired)}" if fired else "")]
    bad = []
    if hb.get("loop") and age > FAST_STALE_MIN:
        bad.append(f"the fast watch has not run for {age:.0f} min, so limits are looked at only hourly. Restart: python -m apex.live.fast_watch --loop")
    if str(hb.get("status", "")).startswith("skipped") and hb.get("skipped_since"):
        held = _age_h(hb["skipped_since"], now)
        tok = hb.get("lock_token_age_min")
        if (held is not None and held * 60 > LOCK_HELD_MIN) or (isinstance(tok, (int, float)) and tok > LOCK_HELD_MIN):
            bad.append(f"the runners' lock has been held for {max((held or 0) * 60, tok or 0):.0f} min by one pass, so the five-minute limit checks "
                       f"are skipped: that pass may be hung. Look at state/hl_core_exec/.lock (its holder's PID) and restart the loops if it is stuck")
    errs = [f"{k}: {v.get('reason')}" for k, v in (hb.get("runners") or {}).items() if v.get("status") == "error"]
    if hb.get("status") == "error" or errs:
        bad.append(f"the fast watch's last pass failed: {hb.get('reason') or '; '.join(errs)}")
    return lines, bad


def _tick_log_hint(health: Path) -> str:
    """Where the failed step's traceback is: logs/fund_tick.log on the PC; on a server, where scripts/hl_tick.py runs and writes
    state/fund/hl_tick.json, the tick service's own log (lane E2)."""
    server = Path(health).with_name("hl_tick.json")
    try:
        if server.exists() and (not TICK_LOG.exists() or server.stat().st_mtime > TICK_LOG.stat().st_mtime):
            return "see the tick service's log (docker compose -f deploy/compose.yml logs tick)"
    except OSError:
        pass
    return "read logs/fund_tick.log"


STUCK_ALERT_PASSES = 24            # thin-book exits alert only once one has waited this many hourly passes (owner, 2026-11-19: "too many errors")
NET_ERRORS = {"ConnectionError", "URLError", "NameResolutionError", "Timeout", "ReadTimeout", "ConnectTimeout", "gaierror", "NetworkError",
              "RequestTimeout", "ExchangeNotAvailable"}


NET_RX = re.compile(r"URLError|NameResolutionError|ConnectionError|getaddrinfo|Max retries exceeded|ConnectTimeout|ReadTimeout|"
                    r"RemoteDisconnected|Failed to resolve|^no internet:", re.I)
NET_GRACE_MIN = 12                 # minutes after a failure before "not answered since" alerts (the watch's next reading)
LIMITS_RX = re.compile(r"runner's limits have not been checked for")   # the hourly limits steps that the internet failed
NET_KEEP = re.compile(r"has not completed an ok pass for")   # the testnet copy alive but failing for hours: its own 3-hour alert stands
NET_ALERT_PASSES = 3               # a step that still cannot reach the exchange after this many hourly passes in a row is worth a look


def _watch_oks(log: Path, keep: int = 400) -> List[pd.Timestamp]:
    """When the five-minute watch last read the exchange without error: its log's "ok" lines (state/testnet/fast_watch.log, written
    by keepalive's fast_watch loop; naive UTC times)."""
    out = []
    try:
        lines = Path(log).read_text(encoding="utf-8", errors="replace").splitlines()[-keep:]
    except OSError:
        return out
    for ln in lines:
        parts = ln.split(" ", 2)
        if len(parts) >= 2 and parts[1] == "ok":
            try:
                out.append(pd.Timestamp(parts[0]).tz_localize(None))
            except (ValueError, TypeError):
                continue
    return out


def fold_internet(bad: List[str], health: Path, tape_min: Optional[float], watch_log: Optional[Path] = None) -> Tuple[List[str], List[str]]:
    """Every problem an internet drop caused (steps, scorers, the testnet copy, each naming a network error, and the paper runners'
    limit checks when the limits steps are what failed) becomes one line, and that line is a problem only while the drop lasts
    (owner, 2026-11-19: "this should always be clean").
    Whether it lasts: the five-minute watch reads the exchange all the time. If it has answered since the steps last failed, and had not
    answered in the 15 minutes before that failure, the internet was down when they failed and is back: a status line, however many
    passes it took. If it was answering when they failed, something other than the internet is wrong: a problem from the third failing
    pass in a row. Without the watch's log, the market recorder's last write stands in for it. Returns (status lines, problems)."""
    failed = _json(Path(health)).get("failed_steps")
    failed = failed if isinstance(failed, dict) else {}
    nets = {k: f for k, f in failed.items() if isinstance(f, dict) and (str(f.get("type")) in NET_ERRORS or f.get("net"))}
    limits_down = any(k.endswith("limits") for k in nets)
    folds = lambda b: (NET_RX.search(b) or (limits_down and LIMITS_RX.search(b))) and not NET_KEEP.search(b)
    net = [b for b in bad if folds(b)]
    if not net:
        return [], bad
    rest = [b for b in bad if not folds(b)]
    runs = max([int(f.get("count") or 1) for f in nets.values()] or [0])
    fails = [t for t in (pd.Timestamp(str(f.get("at"))) for f in nets.values() if f.get("at")) if not pd.isna(t)]
    last_fail = max(fails).tz_convert(None) if fails and max(fails).tzinfo else (max(fails) if fails else None)
    oks = _watch_oks(TESTNET_FLAGS / "fast_watch.log" if watch_log is None else watch_log)
    n, unit = (len(nets), "hourly step") if nets else (len(net), "check")
    what = f"{n} {unit}{'s' if n != 1 else ''} could not reach the exchange"
    retry = "each one retries at its next hourly pass, nothing for you to do"
    if oks and last_fail is not None:
        back = [t for t in oks if t > last_fail]
        up_then = any(last_fail - pd.Timedelta(minutes=15) <= t <= last_fail for t in oks)
        if back and not up_then:
            return [f"Internet: the PC lost its connection and {what}. It is back: the exchange answered at {back[0]:%H:%M} UTC and "
                    f"{len(back)} times since; {retry}"], rest
        if back and runs < NET_ALERT_PASSES:
            return [f"Internet: {what} although the exchange was answering; {retry}"], rest
        if back:
            dns = any(f.get("dns") for f in nets.values())
            if dns:                                        # 2026-11-17 to 20: the PC's DNS failed on api.hyperliquid.xyz while the exchange answered
                # neutral on purpose (audit V01): never advise a resolver change, VPN or proxy that could take the PC past a block
                return [], rest + [f"exchange reads failing: {what} for {runs} hourly passes in a row because this PC could not look up the "
                                   f"exchange's name (DNS), while the exchange was answering. The PC cannot resolve the exchange's "
                                   f"host; check your network/ISP or use the server. `python -m apex.netfix_check` tells a flaky "
                                   f"resolver from a filtered name (logs/netfix.log has the failures)"]
            return [], rest + [f"exchange reads failing: {what} for {runs} hourly passes in a row while the exchange was answering, so "
                               f"something besides the internet is wrong. Logs has the step"]
        if (pd.Timestamp.now(tz="UTC").tz_localize(None) - last_fail) < pd.Timedelta(minutes=NET_GRACE_MIN):
            # the watch waits while the hourly tick holds the lock, so a failure minutes old may simply not have been re-tried yet
            return [f"Internet: {what} at {last_fail:%H:%M} UTC; the five-minute watch has not read the exchange since. Waiting for it"], rest
        return [], rest + [f"no internet: {what} and the exchange has not answered since {last_fail:%H:%M} UTC. Check the PC's Wi-Fi "
                           f"or router; everything retries by itself once it is back"]
    online = tape_min is not None and tape_min <= TAPE_STALE_MIN
    if online and runs < NET_ALERT_PASSES:
        return [f"Internet: the PC lost its connection for a while and {what}. It is back (the recorder wrote {tape_min:.0f} min ago); "
                f"{retry}"], rest
    why = (f"the same steps have failed {runs} hourly passes in a row" if online else
           "the market recorder is not writing either" if tape_min is not None else "the PC looks offline")
    return [], rest + [f"no internet: {what} and {why}. Check the PC's Wi-Fi or router; everything retries by itself once it is back"]


def step_lines(health: Path) -> Tuple[List[str], List[str]]:
    """Steps of the hourly tick that raised (scripts/fund_tick.py isolated() records them in its health file) and have not succeeded since.
    Until 2026-11-18 a failed step was a traceback in logs/fund_tick.log and nothing else."""
    failed = _json(Path(health)).get("failed_steps")
    if not isinstance(failed, dict) or not failed:
        return [], []
    hint = _tick_log_hint(Path(health))
    bad = []
    net = {n: f for n, f in failed.items() if isinstance(f, dict) and (str(f.get("type")) in NET_ERRORS or f.get("net"))}
    if net:                                                          # an internet outage: one line, not one per step (owner, 2026-11-19)
        last = max(str(f.get("at") or "")[:16] for f in net.values())
        bad.append(f"no internet: {len(net)} hourly steps could not reach the exchange (last at {last} UTC). They run again next hour; "
                   f"check the PC's Wi-Fi if this stays")
        failed_rest = {n: f for n, f in failed.items() if n not in net}
    else:
        failed_rest = failed
    for name, f in sorted(failed_rest.items()):
        f = f if isinstance(f, dict) else {}
        n = int(f.get("count") or 1)
        bad.append(f"hourly step {name} failed at {str(f.get('at') or 'an unknown time')[:16]} UTC ({f.get('type') or 'unknown error'})"
                   + (f", {n} hours in a row" if n > 1 else "") + f": {hint}")
    return [f"Hourly tick: {len(bad)} step{'s' if len(bad) != 1 else ''} failing ({', '.join(sorted(failed))})"], bad


def pending_flag_lines(folder: Path, now: pd.Timestamp) -> Tuple[List[str], List[str]]:
    """A RESTART, FORCE or gear target the owner set that nothing has acted on for FLAG_PENDING_MIN: the keepalive task, the testnet
    loop or the app that should have read it is not running, or its passes are not ending ok. The gear target counts from the glide's
    last step, since a glide takes one step an hour by design."""
    lines, bad = [], []
    current = pd.Timestamp(now)
    if current.tzinfo is not None:
        current = current.tz_convert("UTC").tz_localize(None)
    reader = {"RESTART": "the keepalive task acts on it every 15 minutes: is APEX keepalive running?",
              "FORCE": "the testnet copy uses it up on its next ok pass: is the copy trading?",
              "gear_target.txt": "the app moves the gear a step after each ok pass: is the Control Center running and the copy trading?"}
    for name, who in reader.items():
        stamps = []
        for f in ((name, "gear_glide.json") if name == "gear_target.txt" else (name,)):
            try:
                stamps.append((Path(folder) / f).stat().st_mtime)
            except OSError:
                if f == name:
                    stamps = []
                    break
        if not stamps:
            continue
        minutes = (current - pd.Timestamp(max(stamps), unit="s")) / pd.Timedelta(minutes=1)
        if minutes > FLAG_PENDING_MIN:
            lines.append(f"Testnet flag {name}: pending {minutes / 60:.1f} h")
            bad.append(f"{Path(folder) / name} has been pending for {minutes / 60:.1f} h; {who}")
    return lines, bad


BACKUP_STATUS = Path("state/app/backup_status.json")
BACKUP_STALE_H = 36
GATES_DIR = Path("state/gates")
WALLET_SNAPS_DIR = Path("state/wallet_book/snaps")
VAULT_SNAPS_DIR = Path("state/vault_book/snaps")
VENUE_FUNDING_RUNS = Path("data/venues/funding/_runs")
VENUE_FUNDING_FAIL_STREAK = 2
TELEGRAM_HEARTBEAT = Path("state/paper/telegram_killswitch/heartbeat.json")
TELEGRAM_HEARTBEAT_STALE_S = 300.0
TELEGRAM_CONSECUTIVE_FAIL_ALERT = 5


def _naive_utc(ts: pd.Timestamp) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


RECORDER_STATUS_STALE_MIN = 15   # the recorder rewrites its status at least once a minute while it runs and at every 5-minute start


def recorder_disk_lines(now: pd.Timestamp, tape: Path = TAPE) -> Tuple[List[str], List[str]]:
    """The tape recorder's own disk status (apex.hl_recorder.status_path, W62 A1). A run skipped under its hard floor used to exit 0 with
    nothing written and no word to anyone; now it is a problem naming how long the tape has been lost. Recording in the warning band is a
    problem too, so the owner frees space before the floor is reached. Unreadable or absent status says nothing here: the tape's own
    freshness check (check(), TAPE_STALE_MIN) still alerts when no rows arrive."""
    from .hl_recorder import MIN_FREE_GB, WARN_FREE_GB, status_path      # here because the recorder imports this module
    st = _json(status_path(Path(tape)))
    if not st:
        return [], []
    state, free = st.get("state"), st.get("free_gb")
    floor = st["floor_gb"] if isinstance(st.get("floor_gb"), (int, float)) else MIN_FREE_GB
    warn = st["warn_gb"] if isinstance(st.get("warn_gb"), (int, float)) else WARN_FREE_GB
    free_s = f"{float(free):.1f} GB" if isinstance(free, (int, float)) else "unknown space"
    age = _age_h(st.get("at"), now)
    if state == "skipped_low_disk":
        since = str(st.get("skipped_since") or st.get("at") or "")[:16].replace("T", " ")
        n = int(st.get("skips_in_row") or 1)
        msg = (f"the market recorder is SKIPPING for disk: {free_s} free, under its {floor:g} GB floor. No tape since {since} UTC "
               f"({n} start{'s' if n != 1 else ''} in a row); the desk books, tape lab and fresh_flow get nothing. Free disk space")
        return [f"Recorder disk: skipped, {free_s} free"], [msg]
    if state == "recording_low_disk" and age is not None and age * 60 <= RECORDER_STATUS_STALE_MIN:
        return ([f"Recorder disk: recording, {free_s} free (warns under {warn:g} GB, stops under {floor:g} GB)"],
                [f"the market recorder is recording with only {free_s} free; it stops under {floor:g} GB. Free disk space"])
    rot = st.get("rotation") or {}
    extra = f", tape {rot['tape_gb']:.1f} of {rot['cap_gb']:g} GB cap" if isinstance(rot.get("tape_gb"), (int, float)) and rot.get("cap_gb") else ""
    bad = []
    if rot.get("over_cap_kept"):
        bad.append(f"the tape is over its {float(rot.get('cap_gb') or 0):g} GB cap with only the newest {rot.get('keep_days')} days left; raise APEX_TAPE_CAP_GB or free space")
    return [f"Recorder disk: {state or 'unknown'}, {free_s} free{extra}"], bad


def recorder_freshness_lines(now: pd.Timestamp, root: Path = Path(".")) -> Tuple[List[str], List[str]]:
    """Alert when newest hour file under state/gates/<kind>, state/wallet_book/snaps, or state/vault_book/snaps
    exceeds stale_s from apex.data_contracts. Only checks directories that exist on disk."""
    from . import data_contracts as dc

    now_naive = _naive_utc(now)
    root_p = Path(root)
    lines: List[str] = []
    bad: List[str] = []

    def _newest_stamp(folder: Path) -> Optional[pd.Timestamp]:
        stamps: List[pd.Timestamp] = []
        for p in folder.rglob("*.parquet"):
            if not p.is_file():
                continue
            try:
                rel_parts = p.relative_to(folder).parts
            except ValueError:
                rel_parts = p.parts
            if any(part.startswith("_") for part in rel_parts):
                continue
            st = dc.stamp_of(p)
            if st is None:
                try:
                    st = pd.Timestamp(p.stat().st_mtime, unit="s")
                except OSError:
                    continue
            stamps.append(st)
        return max(stamps) if stamps else None

    gates_dir = root_p / GATES_DIR
    if gates_dir.is_dir():
        gate_stale_s = float(dc.BY_NAME["gate_recorder"].stale_s or 14400.0)
        for kind_dir in sorted(gates_dir.iterdir()):
            if not kind_dir.is_dir() or kind_dir.name.startswith("_"):
                continue
            newest = _newest_stamp(kind_dir)
            if newest is None:
                continue
            age_s = (now_naive - newest).total_seconds()
            if age_s > gate_stale_s:
                bad.append(
                    f"gate_recorder ({kind_dir.name}) is stale: newest hour {newest:%Y-%m-%d %H:%M} UTC "
                    f"is {age_s / 3600:.1f} h old (limit {gate_stale_s / 3600:.0f} h)"
                )

    for label, contract_name, rel_dir in (
        ("wallet_book", "wallet_book", WALLET_SNAPS_DIR),
        ("vault_book", "vault_book", VAULT_SNAPS_DIR),
    ):
        snap_dir = root_p / rel_dir
        if not snap_dir.is_dir():
            continue
        stale_s = float(dc.BY_NAME[contract_name].stale_s or 14400.0)
        newest = _newest_stamp(snap_dir)
        if newest is None:
            continue
        age_s = (now_naive - newest).total_seconds()
        if age_s > stale_s:
            bad.append(
                f"{label} is stale: newest hour {newest:%Y-%m-%d %H:%M} UTC "
                f"is {age_s / 3600:.1f} h old (limit {stale_s / 3600:.0f} h)"
            )
    return lines, bad


def venue_funding_run_lines(
    now: pd.Timestamp,
    runs_dir: Path = VENUE_FUNDING_RUNS,
    min_consecutive: int = VENUE_FUNDING_FAIL_STREAK,
) -> Tuple[List[str], List[str]]:
    """Alert when data/venues/funding/_runs/<day>.jsonl.gz records consecutive runs where every venue failed."""
    _ = now
    d = Path(runs_dir)
    if not d.is_dir():
        return [], []
    files = sorted(d.glob("????-??-??.jsonl.gz"))[-2:]
    if not files:
        return [], []

    by_run: dict[str, List[dict]] = {}
    for f in files:
        try:
            with gzip.open(f, "rt", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    read_at = str(rec.get("read_at") or "").strip()
                    if not read_at:
                        continue
                    by_run.setdefault(read_at, []).append(rec)
        except (EOFError, OSError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError):
            continue

    if not by_run:
        return [], []

    ordered = sorted(by_run.items(), key=lambda kv: kv[0])
    streak = 0
    latest_at = ""
    for read_at, entries in reversed(ordered):
        if entries and all(not bool(e.get("ok")) for e in entries):
            if not latest_at:
                latest_at = read_at
            streak += 1
        else:
            break

    if streak >= min_consecutive:
        return (
            [f"Venue funding recorder: every venue failed for {streak} consecutive runs (latest {latest_at[:16]} UTC)"],
            [f"venue funding recorder: every venue failed for {streak} consecutive runs (latest {latest_at[:16]} UTC)"],
        )
    return [], []


def telegram_heartbeat_lines(
    now: pd.Timestamp,
    path: Path = TELEGRAM_HEARTBEAT,
    stale_s: float = TELEGRAM_HEARTBEAT_STALE_S,
    max_failures: int = TELEGRAM_CONSECUTIVE_FAIL_ALERT,
) -> Tuple[List[str], List[str]]:
    """Alert when state/paper/telegram_killswitch/heartbeat.json is stale or failing polls consecutively."""
    p = Path(path)
    if not p.exists():
        return [], []
    hb = _json(p)
    if not hb:
        return (
            ["Telegram kill-switch: heartbeat unreadable"],
            [f"telegram kill-switch heartbeat ({p}) is unreadable or malformed"],
        )

    age_s: Optional[float] = None
    upd_s = hb.get("updated_at_s")
    if isinstance(upd_s, (int, float)) and not isinstance(upd_s, bool) and math.isfinite(float(upd_s)):
        now_utc = pd.Timestamp(now)
        now_utc = now_utc.tz_localize("UTC") if now_utc.tzinfo is None else now_utc.tz_convert("UTC")
        age_s = now_utc.timestamp() - float(upd_s)
    else:
        age_h = _age_h(hb.get("updated_at_utc"), now)
        if age_h is not None:
            age_s = age_h * 3600.0

    last_ok = hb.get("last_poll_ok")
    try:
        failures = int(hb.get("consecutive_failures") or 0)
    except (TypeError, ValueError):
        failures = 0

    age_txt = f"{age_s:.0f} s ago" if age_s is not None else "unknown age"
    lines = [
        f"Telegram kill-switch: {'ok' if last_ok is True else 'degraded'}, last poll {age_txt}, consecutive failures {failures}"
    ]
    bad: List[str] = []
    if age_s is None:
        bad.append(f"telegram kill-switch heartbeat ({p}) has no readable timestamp")
    elif age_s > stale_s:
        bad.append(f"telegram kill-switch heartbeat is stale: last poll {age_s:.0f} s ago (limit {stale_s:.0f} s)")
    if last_ok is False and failures >= max_failures:
        bad.append(f"telegram kill-switch poll failing: last_poll_ok=False with {failures} consecutive failures")
    return lines, bad


def backup_lines(path: Path, now: pd.Timestamp) -> Tuple[List[str], List[str]]:
    """The off-PC evidence copy from its status file (scripts/evidence_backup.py --push, lane E2's contract): an alert when the last
    attempt was refused, skipped files or failed, or when no copy has succeeded for BACKUP_STALE_H. Nothing until the file exists."""
    st = _json(Path(path))
    if not st:
        return [], []
    last_ok = _age_h(st.get("last_ok_at"), now)
    line = (f"Evidence copy: last attempt {str(st.get('at'))[:16]} UTC {'ok' if st.get('ok') else 'NOT ok'}, {st.get('files', '?')} files"
            + (f"; last good copy {last_ok:.0f} h ago" if last_ok is not None else "; no good copy on record"))
    bad = []
    if st.get("refused"):
        bad.append(f"the evidence copy was REFUSED: {str(st['refused'])[:200]}. The off-PC copy is not being updated")
    skipped = st.get("skipped") if isinstance(st.get("skipped"), list) else []
    if skipped:
        bad.append(f"the evidence copy left out {len(skipped)} file(s) over 50 MB ({', '.join(str((x or {}).get('path')) for x in skipped[:3] if isinstance(x, dict))})")
    if st.get("error") and not skipped:
        bad.append(f"the evidence copy failed: {str(st['error'])[:200]}")
    if last_ok is None or last_ok > BACKUP_STALE_H:
        bad.append("no evidence copy has succeeded " + (f"for {last_ok:.0f} h" if last_ok is not None else "yet")
                   + ", so the forward record exists only on this machine. Is APEX keepalive running?")
    return [line], bad


def evidence_lines(folder: Path, now: pd.Timestamp) -> Tuple[List[str], List[str]]:
    """The daily copy of the forward record off this PC (scripts/evidence_backup.py --push, started by keepalive, output in
    reports/evidence/<day>.txt). A line, not an alert."""
    try:
        files = sorted(p for p in Path(folder).glob("*.txt") if p.is_file())
    except OSError:
        files = []
    if not files:
        return ["Evidence backup: no run on record (reports/evidence is empty), so the forward record exists only on this PC"], []
    last = files[-1]
    current = pd.Timestamp(now)
    if current.tzinfo is not None:
        current = current.tz_convert("UTC").tz_localize(None)
    try:
        hours = (current - pd.Timestamp(last.stat().st_mtime, unit="s")) / pd.Timedelta(hours=1)
        body = last.read_text(encoding="utf-8", errors="replace")[-4000:]
    except OSError:
        return [f"Evidence backup: {last.name} could not be read"], []
    if hours > EVIDENCE_STALE_H:
        return [f"Evidence backup: DID NOT RUN in the last {EVIDENCE_STALE_H} h (latest {last.name}, {hours:.0f} h ago). Is APEX keepalive running?"], []
    if "Pushed to origin" in body:
        return [f"Evidence backup: pushed {hours:.1f} h ago ({last.name})"], []
    if "push failed" in body:
        return [f"Evidence backup: PUSH FAILED {hours:.1f} h ago ({last.name}); the copy is on this PC only. Read reports/evidence/{last.name}"], []
    return [f"Evidence backup: started {hours:.1f} h ago and did not report a push ({last.name}); read reports/evidence/{last.name}"], []


def heartbeat_lines() -> Tuple[List[str], List[str]]:
    """Whether anything off this PC would notice it stopping: the ntfy dead-man (on by default with a topic) or an outside heartbeat
    (opt-in). With neither it is an alert, repeated once a day until one is set (DAILY_KINDS): until lane E1 it was a line on a page
    the owner does not read, and a PC that was off or offline reached nobody."""
    from .alert_config import alert_url, deadman_on, heartbeat_url
    out, bad = [], []
    hb, dm = bool(heartbeat_url()), deadman_on()
    out.append("Outside heartbeat: " + ("set; the hourly tick and the testnet loop ping it" if hb else "not set (optional: heartbeat_url on the Phones page)"))
    out.append("Phone dead-man: " + ("on: a delayed ntfy message reaches the phone if this PC stops replacing it" if dm
                                     else "off" + ("" if alert_url() else " (no phone topic set)")))
    if not alert_url():
        out.append("Phone alerts: no topic set, so alerts reach this PC's screen only")
    if not hb and not dm:
        bad.append("nothing outside this PC notices when it or its internet stops: set up phone alerts on the Phones page (the dead-man "
                   "message is then on by default), or enter an outside heartbeat address. Reminded once a day until one is set")
    return out, bad


API_WALLET_WARN_DAYS = 14


def api_wallet_expiry_lines(now: pd.Timestamp, config_path: Path = Path("state/mainnet/config.json")) -> Tuple[List[str], List[str]]:
    """Audit Y14: alert 14 days before a Hyperliquid mainnet API wallet's configured `agent_expires` date (and critically once expired)."""
    cfg = _json(Path(config_path))
    raw = cfg.get("agent_expires")
    if not raw:
        return [], []
    try:
        exp = pd.Timestamp(raw)
        if exp.tzinfo is not None:
            exp = exp.tz_convert("UTC").tz_localize(None)
        now_naive = now.tz_convert("UTC").tz_localize(None) if now.tzinfo is not None else now
        days_left = (exp - now_naive) / pd.Timedelta(days=1)
    except Exception:
        return [], [f"mainnet config has unreadable agent_expires value ({str(raw)[:40]!r})"]
    line = f"Mainnet API wallet expiry: {exp.strftime('%Y-%m-%d')} ({days_left:+.1f} days)"
    if days_left <= 0:
        return [line], [f"mainnet API wallet expired on {exp.strftime('%Y-%m-%d')}: rotate on app.hyperliquid.xyz -> API before arming"]
    if days_left <= API_WALLET_WARN_DAYS:
        return [line], [f"mainnet API wallet expires in {days_left:.0f} days ({exp.strftime('%Y-%m-%d')}): schedule rotation before expiry"]
    return [line], []


def clock_lines(health: Path, now: pd.Timestamp) -> Tuple[List[str], List[str]]:
    """The PC's clock against Hyperliquid's, as record_clock last measured it (health.json "clock")."""
    c = _json(Path(health)).get("clock")
    if not isinstance(c, dict) or c.get("skew_s") is None:
        return [], []
    try:
        skew = float(c["skew_s"])
    except (TypeError, ValueError):
        return [], []
    age = _age_h(c.get("at"), now)
    line = f"PC clock: {skew:+.1f} s against Hyperliquid's ({_ago(age)})"
    try:
        prev = float(c.get("prev_skew_s")) if c.get("prev_skew_s") is not None else None
    except (TypeError, ValueError):
        prev = None
    off = abs(skew) > CLOCK_SKEW_HARD_S or (abs(skew) > CLOCK_SKEW_S and prev is not None and abs(prev) > CLOCK_SKEW_S)
    if age is not None and age > CLOCK_STALE_H:
        return [line], [f"PC clock measurement is stale ({_ago(age)} > {CLOCK_STALE_H:.0f} h): check that record_clock runs in the hourly tick"]
    if off:
        return [line], [f"this PC's clock is {abs(skew):.0f} s {'ahead of' if skew > 0 else 'behind'} Hyperliquid's: every age and limit "
                        "check here uses it. Turn on Windows time sync (Settings, Time and language, Sync now)"]
    return [line], []


def server_time(post=None) -> Optional[float]:
    """Hyperliquid's time in epoch seconds: from the Date header of the last answer this process got through http_keepalive (no new
    request), else from one public read. None when neither is to be had."""
    from . import http_keepalive
    t = http_keepalive.server_clock()
    if t is not None:
        return t
    try:
        if post is None:
            import requests
            post = requests.post
        r = post("https://api.hyperliquid.xyz/info", json={"type": "exchangeStatus"}, timeout=10)
        return http_keepalive.date_of(r)
    except Exception:
        return None


def record_clock(fetch=None, health: Optional[Path] = None, local=None) -> dict:
    """Measures the PC clock against Hyperliquid's and records it in health.json "clock" (hourly, from the tick). fetch() gives the
    server's epoch seconds (default server_time); local() this PC's. Never raises."""
    import time as _time
    try:
        srv = (fetch or server_time)()
        if srv is None:
            return {"status": "no server time"}
        here = (local or _time.time)()
        rec = {"skew_s": round(here - float(srv), 2), "at": pd.Timestamp(here, unit="s").isoformat(timespec="seconds")}
        p = Path(health or Path(SHADOW).parent / "health.json")
        h = _json(p)
        before = h.get("clock") if isinstance(h.get("clock"), dict) else {}
        if before.get("skew_s") is not None:
            rec["prev_skew_s"] = before["skew_s"]
        h["clock"] = rec
        from .fsutil import write_durable
        write_durable(p, h, indent=2)
        return rec
    except Exception as e:
        return {"status": f"failed: {type(e).__name__}"}


def _adl_lines() -> Tuple[List[str], List[str]]:
    """ADL estimate for the mainnet account (apex/adl.py, alert only, formula unverified): the public address from the env or the mainnet config."""
    from .adl import adl_lines
    addr = os.environ.get("HL_MAINNET_ADDRESS", "").strip() or str(_json(MAINNET / "config.json").get("address") or "").strip()
    return adl_lines(addr) if addr else ([], [])


def mainnet_lines(now: pd.Timestamp, folder: Path = None) -> Tuple[List[str], List[str]]:
    """The mainnet pilot from its files: disarmed with positions open, a tripped (or unreadable) limit, notices the phone has not taken."""
    folder = Path(folder or MAINNET)
    if not folder.exists():
        return [], []
    lines, bad = [], []
    from .fsutil import is_corrupt
    risk_p = folder / "book" / "risk.json"
    if is_corrupt(risk_p):
        bad.append(f"mainnet's {risk_p} cannot be read, so it counts as TRIPPED: nothing new opens until it is repaired (see its .bak) and HALT is lifted")
    else:
        tripped = _json(risk_p).get("tripped")
        if tripped:
            bad.append(f"mainnet is flat after a limit: {tripped}." + TRIP_CLEAR)
    if not (folder / "ARMED").exists():
        ready = _json(folder / "readiness.json")
        pos = (ready.get("account") or {}).get("positions") if isinstance(ready.get("account"), dict) else None
        age = _age_h(ready.get("ran"), now)
        was_armed = any(folder.glob("ARMED.disarmed_*"))
        if pos and was_armed and age is not None and age <= MAINNET_READ_STALE_H:
            bad.append(f"mainnet is DISARMED with {len(pos)} position(s) open ({', '.join(sorted(pos))[:120]}): nothing manages them and no limit "
                       "closes them. Open app.hyperliquid.xyz and close them, or arm again")
    lw = _json(folder / "liq_watch.json")                  # mainnet.LIQ_FILE: the exchange's liquidation prices at the last account read
    la = _age_h(lw.get("at"), now)
    if lw.get("near") and la is not None and la <= MAINNET_READ_STALE_H:
        bad.append(f"mainnet legs near liquidation (move to the exchange's liquidation price): {', '.join(lw['near'][:6])}. Check the account's margin")
    late, failed = [], 0
    for n in _jsonl(folder / "outbox.jsonl"):
        if n.get("sent"):
            continue
        a = _age_h(n.get("at"), now)
        if n.get("gave_up"):
            failed += 1
        if a is not None and a * 60 > OUTBOX_LATE_MIN:
            late.append(n)
    from .live import reconcile                         # report only, at each readiness; an alert only while armed
    rl, rb = reconcile.status_lines(folder / reconcile.FILE, "mainnet", now, alert=(folder / "ARMED").exists())
    lines += rl
    bad += rb
    if late:
        lines.append(f"Mainnet notices waiting for the phone: {len(late)}" + (f" ({failed} past their retries)" if failed else ""))
        bad.append(f"{len(late)} mainnet notice(s) have not reached the phone for over {OUTBOX_LATE_MIN} min: {' | '.join(str(n.get('text'))[:160] for n in late[:3])}")
    return lines, bad


def check(now: Optional[pd.Timestamp] = None, shadow: Path = SHADOW, exec_dir: Path = EXEC, tape: Path = TAPE, commit_gb: Optional[float] = None, ledger: Path = LEDGER) -> Tuple[List[str], List[str]]:
    """(lines to print, problems)"""
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    lines, bad = [], []
    s = _json(Path(shadow) / "summary.json")
    age = _age_h(s.get("ran"), now)
    if age is None and s:
        bad.append(f"{Path(shadow) / 'summary.json'} has no readable 'ran' time (malformed or half-written), so paper scoring's age cannot be checked")
    elif age is None:
        bad.append("paper scoring has never run")
    else:
        lines.append(f"Paper scoring: last ran {age:.1f} h ago, started {s.get('start')}")
        if age > BOOK_STALE_H:
            bad.append(f"paper scoring is stale: {age:.0f} h old. Is the APEX fund task running?")
    skipped = s.get("not_scored") if isinstance(s.get("not_scored"), dict) else {}
    if skipped:                                            # a run that wrote some books is fresh, but these have no new day: say so
        reasons = sorted({str(v) for v in skipped.values()})
        bad.append(f"paper scoring ran without {len(skipped)} book(s)/step(s) ({', '.join(sorted(skipped)[:8])}{'...' if len(skipped) > 8 else ''}): "
                   + " | ".join(reasons)[:300])
    for b in BOOKS:
        x = s.get(b)
        if x:
            extra = f", max DD {x['max_dd']:.2%}" if "max_dd" in x else ""
            lines.append(f"  {b:15s} {x.get('verdict', '?'):11s} {x.get('weeks', 0):3d} weeks, return {x.get('total_return', 0):+.2%}{extra}")
            if x.get("verdict") == "FAILED":
                bad.append(f"{b} has FAILED its forward rule")
    if s.get("multi_error"):
        bad.append(f"hl_multi's paper score failed, so its forward record has a gap: {s['multi_error']}")
    provenance = s.get("carry_provenance") or {}
    if provenance:
        lines.append(f"Carry universe: {provenance.get('observed_days', 0)} observed days, {provenance.get('reconstructed_days', 0)} legacy reconstructed; latest {provenance.get('latest_day')}. Reconstructed history is not forward evidence")
        if provenance.get("funding_missing_latest"):
            bad.append("carry funding missing on latest day: " + ",".join(provenance["funding_missing_latest"]))
    else:
        lines.append("Carry universe: daily provenance awaits first refresh; historical selection is unverified")
    execution = _json(Path("state/execution_audit/stack_max.json"))
    if execution:
        from .live import execution_audit
        lines.append(execution_audit.status_line(execution))
        execution_age = _age_h(execution.get("built_at"), now)
        if execution_age is None or execution_age > 3:
            bad.append("execution attribution is stale or has no build timestamp; check hourly execution_audit step")
    xyz = _json(Path(shadow) / "xyz_summary.json")
    if xyz:
        xyz_age = _file_age(xyz, "ran", Path(shadow) / "xyz_summary.json", now, bad)
        lines.append(f"Builder market paper books: last scored {_ago(xyz_age)}, started {xyz.get('start')}")
        for b in XYZ_BOOKS:
            v = xyz.get(b)
            if v:
                lines.append(f"  {b:15s} {v.get('verdict', '?'):11s} {v.get('weeks', 0):3d} weeks, return {v.get('total_return', 0):+.2%}, max DD {v.get('max_dd', 0):.2%}")
                if v.get("verdict") == "FAILED":
                    bad.append(f"{b} has FAILED its forward rule")
        cost = xyz.get("weekend_fade_cost") or {}
        if cost.get("weekends_measured") or cost.get("no_tape"):
            lines.append(f"  weekend_fade real cost: {cost.get('weekends_measured', 0)} weekends measured, {cost.get('no_tape', 0)} with no tape. Paper return {cost.get('return_assumed', 0):+.2%} as assumed, {cost.get('return_real', 0):+.2%} at real slippage")
            for size, r in (cost.get("latest") or {}).items():
                if r.get("real_bp") is not None:
                    lines.append(f"    ${int(size):>7,}: slippage {r['real_bp']:.1f} bp against {r['assumed_bp']:.1f} assumed, {r['weight_measured']:.0%} of the book measured, weekend of {r['sunday']}")
            small = (cost.get("latest") or {}).get(FADE_ALERT_SIZE) or {}
            if small.get("real_bp") is not None and small.get("weight_measured", 0) >= 0.5 and small["real_bp"] > 2 * small["assumed_bp"]:
                bad.append(f"weekend_fade's real slippage is {small['real_bp']:.0f} bp against {small['assumed_bp']:.0f} assumed, weekend of {small['sunday']}")
        for name, err in (xyz.get("book_errors") or {}).items():
            bad.append(f"{name} was not scored today, so its forward record has a gap: {err}")
        for book, parts in (xyz.get("stopped_components") or {}).items():      # HL_EDGE 95: a component that stopped adds 0 to its composite
            msg = f"{book}: {', '.join(f'{k} last {v}' for k, v in parts.items())} stopped, so it adds nothing to the composite until it resumes"
            # an alert once per scoring (the builder books score about once a day), shown as a plain line in the hours between
            (bad if xyz_age is not None and xyz_age <= 1.5 else lines).append(msg if xyz_age is not None and xyz_age <= 1.5 else "  " + msg)
        if xyz.get("growth_lost"):
            bad.append(f"markets out of growth mode pay ten times the fee: {','.join(xyz['growth_lost'][:12])}. The builder market books assume the lower fee")
        if xyz.get("fade_cost_error"):
            bad.append(f"weekend_fade's cost check failed: {xyz['fade_cost_error']}")
        if xyz_age is not None and xyz_age > BOOK_STALE_H:
            bad.append(f"builder market paper scoring is stale: {xyz_age:.0f} h old, so its forward record has a gap")
    empty = _json(Path(shadow).parent / "dynamic" / "empty_sleeves.json")
    for k, why in (empty.get("sleeves") or {}).items():    # lane F review: a sleeve the allocator gives a share whose legs could not be built
        bad.append(f"stack_dyn: {k} has a share but no legs at the {str(empty.get('ran'))[:16]} pass ({why}): it trades nothing")
    macro = _json(Path(shadow).parent / "macro_shadow" / "summary.json")
    if macro:                                              # lane F review: the macro scorer's data faults are health lines, not only summary keys
        if macro.get("etf_failed"):
            bad.append(f"macro shadow: ETF download failed or empty for {', '.join(macro['etf_failed'][:8])}; stored closes kept, the record waits")
        if macro.get("etf_lag"):
            bad.append(f"macro shadow: ETF closes lagging: {', '.join(f'{k} last {v}' for k, v in macro['etf_lag'].items())}")
        if macro.get("stopped_markets"):
            bad.append(f"macro shadow: perps with no price since {', '.join(f'{k} {v}' for k, v in macro['stopped_markets'].items())}, scored 0")
    est = _json(Path(shadow).parent / "estate_shadow" / "summary.json")
    if est:
        ea = _file_age(est, "ran", Path(shadow).parent / "estate_shadow" / "summary.json", now, bad)
        parts = [f"{k} {v.get('verdict', 'error')}, {v.get('closed', 0)} closed" for k, v in (est.get("rules") or {}).items()]
        lines.append(f"Estate shadow (docs/ESTATE_LEDGER.md): last run {_ago(ea)}. " + "; ".join(parts))
        for k, v in (est.get("rules") or {}).items():
            if v.get("error"):
                bad.append(f"estate shadow rule {k} failed, so its forward record has a gap: {v['error']}")
            if v.get("missing"):
                bad.append(f"estate shadow rule {k} is missing coins this hour: {','.join(v['missing'])}")
            if v.get("verdict") == "FAILED":
                bad.append(f"estate shadow rule {k} has FAILED its forward rule")
        bb = (est.get("rules") or {}).get("bayes_band") or {}
        if bb.get("no_funding"):
            bad.append(f"bayes_band has no funding feed for {','.join(bb['no_funding'])}, so its record is charged no funding there")
        ft = bb.get("funding_through")
        fa = _age_h(ft, now) if ft and ft != "None" else None
        if fa is not None and fa > FUNDING_STALE_H:
            bad.append(f"bayes_band's funding feed stops {fa:.0f} h ago on its stalest coin ({ft}), so its record is not charged what was paid since")
        if est.get("funding_errors"):
            bad.append(f"estate shadow could not read funding for {','.join(est['funding_errors'])}")
        if est.get("gap"):
            bad.append(f"estate shadow bars have a gap: {est['gap']}")
        if ea is not None and ea > BOOK_STALE_H:
            bad.append(f"estate shadow is stale: {ea:.0f} h old, and the venue serves only about 17 days of 5-minute bars")
    from . import tape_lab
    if (tape_lab.STATE / "summary.json").exists():
        lines.append(tape_lab.status_line())
    from . import xyz_orb
    if xyz_orb.STATE.exists():
        lines.append(xyz_orb.status_line())
    from . import outcome_taker
    if outcome_taker.STATE.exists() or Path(outcome_taker.ROOT).exists():   # with the outcome feed but no state, the tick lacks the step
        ot_line = outcome_taker.status_line()
        lines.append(ot_line)
        if "ALERT:" in ot_line:
            bad.append("outcome_taker has due hours not yet decided: is the hourly tick's outcome_taker step failing?")
    from . import fwd_desk
    lines.extend(fwd_desk.status_lines())
    from . import twap_lifecycle
    if (twap_lifecycle.STATE / "registry.json").exists():
        bad.extend(twap_lifecycle.health(now=now))
    out_sum = _json(SHADOW / "outcomes" / "summary.json")
    if out_sum:
        oa = _file_age(out_sum, "ran", SHADOW / "outcomes" / "summary.json", now, bad)
        f_, q_ = out_sum.get("outcome_fair", {}), out_sum.get("question_arb", {})
        lines.append(f"Outcome markets: last scored {_ago(oa)}, {out_sum.get('books')} books. outcome_fair {f_.get('verdict')}, {f_.get('settled', 0)} settled, {f_.get('open', 0)} open. Locked gaps ${q_.get('usd_a_day', 0)} a day over {q_.get('days', 0)} days. Makers {out_sum.get('maker', {}).get('maker_gain_per_usd', 'n/a')} a dollar on {out_sum.get('maker', {}).get('trades', 0)} settled trades")
        tf = sorted((Path("data/hl/outcomes/trades")).glob("*.jsonl"))
        if tf:
            ta = (pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timestamp(tf[-1].stat().st_mtime, unit="s")) / pd.Timedelta(hours=1)
            if ta > TRADE_STALE_H:
                bad.append(f"the outcome market trade feed last wrote {ta:.0f} h ago, and missed trades cannot be recovered. Is the APEX outcome trades task running?")
        if oa is not None and oa > BOOK_STALE_H:
            bad.append(f"outcome market recording is stale: {oa:.0f} h old, and these markets keep no history, so the gap cannot be filled")
    fw = s.get("funding_watch") or {}
    if fw:
        lines.append(f"Funding watch: book's carry spread {fw.get('carry_spread_30d'):+.1%} a year over 30 days, usually {fw.get('carry_spread_usual'):+.1%}. HYPE funding {fw.get('hype_funding_30d'):+.1%}")
        if fw.get("low"):
            bad.append("funding is low: the 30-day carry spread is under half its usual level or HYPE's rate is under 5.5 %. Carry and the HYPE sleeve both live on funding, so expect far less than any backtest shows")
    if s.get("unlock_error"):
        bad.append(f"unlock_hl's paper score failed, so its forward record has a gap: {s['unlock_error']}")
    if s.get("net_error"):
        bad.append(f"the netted book's paper score failed, so its forward record has a gap: {s['net_error']}")
    if s.get("net_more_error"):
        bad.append(f"the netted books with other unlock signals failed to score, so their forward record has a gap: {s['net_more_error']}")
    if s.get("stagger_error"):
        bad.append(f"pm_core_7's paper score failed, so its forward record has a gap: {s['stagger_error']}")
    if s.get("ml_error"):
        bad.append(f"xs_ml_net's paper score failed, so its forward record has a gap: {s['ml_error']}")
    if s.get("pm_error"):
        bad.append(f"pm_core's paper score failed, so its forward record has a gap: {s['pm_error']}")
    for mode in ("paper",) + _runner_names.STACK_RUNNERS + ("testnet",):
        d = Path(exec_dir) / mode
        retired = _is_retired_runner(mode)
        run = _json(d / "last_run.json")
        if not run:
            if mode == "paper":
                bad.append("the paper runner has never run")
            elif mode.startswith("stack"):
                if retired:
                    lines.append(f"Runner {mode} (retired): not scheduled")
                else:
                    lines.append(f"Runner {mode}: has not traded yet (waiting for its inputs, or not scheduled)")
            continue
        age = _age_h(run.get("last_traded") or run.get("ran"), now)
        if age is None and not retired:
            bad.append(f"{d / 'last_run.json'} has no readable 'ran' time (malformed or half-written), so the {mode} runner's age cannot be checked")
        risk = _json(d / "risk.json")
        if retired:
            lines.append(f"Runner {mode} (retired): last traded {_ago(age)}, latest cycle {run.get('status')} on {run.get('trigger', '?')}, peak equity {risk.get('peak', 0):,.2f}, hedge gap {run.get('hedge_gap')}")
            if mode.startswith("stack"):
                l, b = testnet_lines(mode, d, now)
                lines += l
                bad += b
            continue
        lines.append(f"Runner {mode}: last traded {_ago(age)}, latest cycle {run.get('status')} on {run.get('trigger', '?')}, peak equity {risk.get('peak', 0):,.2f}, hedge gap {run.get('hedge_gap')}")
        if age is not None and age > RUNNER_STALE_H:
            bad.append(f"{mode} runner has not traded for {age:.0f} h")
        stuck = _json(d / "last_watch.json").get("no_price")
        if stuck:
            bad.append(f"{mode} runner holds markets with no price, so they cannot be closed or valued: {','.join(stuck)}")
        if mode == "paper":
            t, rates = _json(Path(shadow) / "hl_core_targets.json"), _json(Path(exec_dir) / "usdc_rates.json")
            spot = (t.get("hype_sleeve") or {}).get("spot_HYPE")
            if spot is not None and rates.get("supply") is not None:
                idle = 1.0 - float(spot)
                lines.append(f"  cash: {idle:+.0%} of equity idle, lent at {rates['supply']:.2%} under portfolio margin, {idle * rates['supply']:+.2%} a year that no score counts")
        if mode.startswith("stack"):
            use = run.get("margin_use")
            venue = _json(d / "paper_venue.json")                 # the paper account's own running total; last_run.json only copies it
            spot = _json(d / "paper_spot.json")
            spot_qty = float(spot.get("qty") or 0)
            idle = run.get("idle_cash")
            cash_backed = use is None and spot_qty == 0 and idle is not None and float(idle) >= 0.99
            paid = venue.get("funding_paid", run.get("funding_paid", 0)) or 0
            held = any(float(q or 0) for q in (venue.get("qty") or {}).values()) or bool(run.get("fade_legs"))
            use_label = "n/a (cash-backed, no HYPE hedge)" if cash_backed else (use if use is not None else "n/a")
            lines.append(f"  full size book: {run.get('fade_legs', 0)} weekend legs held, funding {'received' if float(paid) < 0 else 'paid'} {abs(float(paid)):,.2f}, margin use {use_label}, "
                         f"isolated cash {run.get('isolated_cash', 0) or 0:.0%} of equity")
            if (use is None or not math.isfinite(float(use))) and held and not cash_backed:
                bad.append(f"the {mode} book holds legs but its margin use could not be measured (none or unbounded), so a margin shortfall would go unseen")
            elif use is not None and use >= MARGIN_ALERT:
                bad.append(f"the {mode} book would need {use:.0%} of the margin its HYPE could back")
            rates = run.get("usdc_rates") or {}
            if idle is not None and rates:
                rate = rates["supply"] if idle >= 0 else rates["borrow"]
                lines.append(f"  cash: {idle:+.0%} of equity {'idle, lent' if idle >= 0 else 'borrowed'} at {rate:.2%}, {idle * rate:+.2%} a year that no score counts")
            if run.get("delisted_legs"):
                bad.append(f"{mode} runner wants markets the venue has delisted: {','.join(run['delisted_legs'])}")
            fl, fb = funding_stop_lines(d, now, venue.get("qty") or {}, label=f"{mode} runner: ")
            lines += fl
            bad += fb
        looked = _age_h(_json(d / "last_watch.json").get("ran") or run.get("ran"), now)
        if looked is None and age is not None:                # with no age at all, the line above has already named the file
            bad.append(f"neither {d / 'last_watch.json'} nor {d / 'last_run.json'} has a readable 'ran' time (malformed or half-written), so whether the {mode} runner's limits are being checked is unknown")
        if looked is not None and looked > WATCH_STALE_H:
            bad.append(f"{mode} runner's limits have not been checked for {looked:.0f} h, so a loss would go unseen")
        if run.get("failed"):
            bad.append(f"{mode} runner's latest cycle had {run['failed']} failed orders")
        if run.get("status") == "error":
            bad.append(f"{mode} runner's latest cycle stopped part way: read its journal")
        if risk.get("tripped"):
            bad.append(f"{mode} runner is flat after a limit: {risk['tripped']}." + TRIP_CLEAR)
        if (d / "HALT").exists() or (d / "FLATTEN").exists():
            bad.append(f"{mode} runner has an operator HALT or FLATTEN file in place")
        held_flags = [f for f in ("HALT", "FLATTEN") if (d / "testnet" / f).exists()]
        if held_flags:                                        # the check above reads the runner's folder only; the copy's own flags went unreported
            lines.append(f"  {mode} testnet copy has an operator {' and '.join(held_flags)} file in place ({d / 'testnet'}), so it sends no new orders")
        gap = run.get("hedge_gap")
        if run.get("hedge_sleeve") is not False and gap is not None and abs(float(gap)) >= HEDGE_GAP_ALERT and not risk.get("tripped"):
            bad.append(f"{mode} hedge gap {float(gap):+.2%} of equity")
        if mode.startswith("stack"):
            l, b = testnet_lines(mode, d, now)
            lines += l
            bad += b
    l, b = fast_watch_lines(exec_dir, now)
    lines += l
    bad += b
    newest, size, hours, tape_min = None, 0, set(), None
    if Path(tape).exists():
        for f in (p for pattern in ("*.csv.gz", "*.parquet") for p in Path(tape).rglob(pattern)):
            st = f.stat()
            size += st.st_size
            newest = max(newest or st.st_mtime, st.st_mtime)
            if f.parent.parent.name == "bbo":
                hours.add(f"{f.parent.name}/{f.name.split('.')[0]}")
    if newest is None:
        bad.append("the market recorder has recorded nothing")
    else:
        minutes = tape_min = (now - pd.Timestamp(newest, unit="s")) / pd.Timedelta(minutes=1)
        lines.append(f"Recorder: last write {minutes:.1f} min ago, {len(hours) / 24:.1f} days of tape, {size / 1e9:.2f} GB")
        cover = tape_coverage(hours, now)
        if cover is not None:
            lines.append(f"Tape coverage since it started: {cover:.0%} of hours")
            if cover < MIN_COVERAGE and len(hours) >= MIN_COVERAGE_HOURS:
                bad.append(f"the tape covers only {cover:.0%} of hours since it started. Sleep and reboots leave gaps that cannot be filled, and they push back the maker and wallet tests")
        if minutes > TAPE_STALE_MIN:
            bad.append(f"the market recorder has stopped: last write {minutes:.0f} min ago. Tape cannot be recovered afterwards")
        missing = untaped_targets(shadow, tape, now)
        if missing:
            bad.append(f"the book wants markets the recorder is not taping: {','.join(missing)}. Their costs cannot be measured")
    if (Path(ledger) / "ledger.jsonl").exists():
        # Audit Y03 follow-up: a standby server (APEX_HOST_ID set, APEX_TICK_MESSAGES != 1) intentionally does not append to the ledger
        # until handover so it cannot fork the PC's hash chain; report standby instead of a false "ledger not written" alert.
        host_id = os.environ.get("APEX_HOST_ID", "").strip()
        is_primary = not host_id or os.environ.get("APEX_TICK_MESSAGES", "").strip().lower() in ("1", "true", "yes")
        if is_primary:
            from .fund.ledger import health
            bad += health(ledger, now.tz_localize("UTC") if now.tzinfo is None else now)
        else:
            lines.append("Ledger: standby (not the primary machine; APEX_TICK_MESSAGES is not 1)")
    for part in (lambda: step_lines(Path(shadow).parent / "health.json"), lambda: pending_flag_lines(TESTNET_FLAGS, now),
                 lambda: evidence_lines(EVIDENCE, now), heartbeat_lines, delivery_lines,
                 lambda: clock_lines(Path(shadow).parent / "health.json", now), lambda: mainnet_lines(now),
                 lambda: api_wallet_expiry_lines(now), lambda: _adl_lines(),
                 lambda: backup_lines(BACKUP_STATUS, now),
                 lambda: recorder_freshness_lines(now),
                 lambda: recorder_disk_lines(now, tape),
                 lambda: venue_funding_run_lines(now),
                 lambda: telegram_heartbeat_lines(now),
                 lambda: __import__("apex.app.kill_status", fromlist=["status_lines"]).status_lines(Path("."), now)):
        try:
            l, b = part()
        except Exception as e:                                # a reporting line must never take the rest of the page with it
            l, b = [f"a status line could not be built ({type(e).__name__})"], []
        lines += l
        bad += b
    try:
        l, bad = fold_internet(bad, Path(shadow).parent / "health.json", tape_min)
        lines += l
    except Exception as e:                                    # never lose the problems over the folding
        lines.append(f"the internet line could not be built ({type(e).__name__})")
    free = shutil.disk_usage(".").free / 1e9
    lines.append(f"Disk free: {free:.0f} GB")
    if free < MIN_DISK_GB:
        bad.append(f"disk is low: {free:.0f} GB free; the recorder warns under 20 and stops at 3")
    commit = commit_free_gb() if commit_gb is None else commit_gb
    if commit is not None:
        lines.append(f"Memory free including page file: {commit:.0f} GB")
        if commit < MIN_COMMIT_GB:
            bad.append(f"memory is nearly gone: {commit:.1f} GB left. Find the process holding it; SearchIndexer has done this before")
    return lines, bad


class AlertFailed(RuntimeError):
    """No channel delivered. Its text names channels, error types and HTTP statuses only: never the topic or its address."""


def _why(e: BaseException) -> str:
    """An error as it may be stored: its type, and the HTTP status if it has one. A requests error's own text holds the full address."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    return type(e).__name__ + (f" HTTP {int(code)}" if isinstance(code, int) else "")


def phone_taken(sent) -> bool:
    """A notify() result counts as delivered: with a phone topic set, only when the phone (ntfy) took it; the PC's screen alone does
    not, as nobody may be at the PC (lane E1, 2026-11-18). Without a topic, any channel that took it (or a notify that returns no
    report, as tests' do)."""
    if not isinstance(sent, dict):
        return True
    if "phone" in sent:
        return sent["phone"] == "sent"
    return not sent or "sent" in sent.values()


def _log_alert(text: str, out: dict) -> None:
    """After the sending, never before it, and never raising: a full disk or a locked log must not stop an alert (lane E1)."""
    try:
        ALERT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERT_LOG, "a", encoding="utf-8") as f:
            stamp = pd.Timestamp.now(tz="UTC")
            f.write(f"{stamp} {text}\n{stamp}   delivery: {'; '.join(f'{k} {v}' for k, v in out.items()) or 'no channel on this machine'}\n")
    except Exception:
        pass


def is_money(problem) -> bool:
    """A real-money problem (MONEY_PATTERNS): repeated on a timer while it lasts and listed first in the morning summary."""
    return bool(_MONEY_RX.match(str(problem or "").lstrip()))


def money_first(problems) -> Tuple[List[str], List[str]]:
    """(real-money problems, the others), each in its own order."""
    ps = [str(p) for p in (problems or [])]
    return [p for p in ps if is_money(p)], [p for p in ps if not is_money(p)]


def _repeat_gap(prev: Optional[float]) -> float:
    """The next reminder gap in minutes after one of prev minutes: the first is MONEY_REPEAT_MIN[0], then double, capped at the last."""
    try:
        p = float(prev)
    except (TypeError, ValueError):
        return float(MONEY_REPEAT_MIN[0])
    return float(min(max(p * 2, MONEY_REPEAT_MIN[0]), MONEY_REPEAT_MIN[-1]))


def _ntfy_auth() -> dict:
    """The ntfy access-token header (alert_config.ntfy_headers, audit V08/R-065), the same one the dead-man sends. Never raises."""
    try:
        from .alert_config import ntfy_headers
        h = ntfy_headers()
        return dict(h) if isinstance(h, dict) else {}
    except Exception:
        return {}


def _urgent_local(code: int) -> None:
    """ntfy refused the push (HTTP 401/403): the topic is protected and the access token is missing or wrong, so no alert reaches the
    phone. Said loudly on this machine: the alert log and stderr (delivery_lines also makes it a problem on the health page). Names
    no topic, address or token. Never raises."""
    msg = (f"URGENT: phone alerts are REFUSED by ntfy (HTTP {code}): the topic needs an access token and the one set here is missing or "
           "wrong. Set it on the Phones page or in APEX_NTFY_TOKEN. Until then no alert reaches the phone")
    try:
        print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass
    try:
        ALERT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(ALERT_LOG, "a", encoding="utf-8") as f:
            f.write(f"{pd.Timestamp.now(tz='UTC')} {msg}\n")
    except Exception:
        pass


# Three distinct alert priority classes (audit R-066 / DAY2-6, 2026-12-05):
#   URGENT   (priority=5, tag rotating_light, title "APEX URGENT")            — live-money alarms, NEVER batched with lower-priority notes
#   OPS      (priority=3, tag warning,        title "APEX")                   — operational warnings & recovery / cleared notices
#   RESEARCH (priority=2, tag chart_with_upwards_trend, title "APEX Research") — paper/research notes & daily digest
ALERT_URGENT = "URGENT"
ALERT_OPS = "OPS"
ALERT_RESEARCH = "RESEARCH"
ALERT_TIERS = {
    ALERT_URGENT: {"priority": 5, "tags": "rotating_light", "title": "APEX URGENT"},
    ALERT_OPS: {"priority": 3, "tags": "warning", "title": "APEX"},
    ALERT_RESEARCH: {"priority": 2, "tags": "chart_with_upwards_trend", "title": "APEX Research"},
}
_RETRY_PREFIX_RX = re.compile(r"^\(from \d{2}:\d{2} UTC\)\s*")
_ENVELOPE_PREFIX_RX = re.compile(r"^(?:APEX REAL MONEY needs attention\.\s*|APEX needs attention\.\s*)")
_STILL_OPEN_RX = re.compile(r"^still open:\s*", re.I)
_CLEARED_PREFIX_RX = re.compile(r"^(?:APEX:\s*)?Cleared:\s*", re.I)
_DAILY_DIGEST_RX = re.compile(r"^APEX daily\b", re.I)
_RECOVERY_OPS_RX = re.compile(
    r"^(?:"
    r"APEX mainnet loop is watching again\b"
    r"|APEX:\s+(?:the (?:hourly tick|testnet loop) is running again|PC back online)\b"
    r"|APEX mainnet is disarmed\.(?:\s|$)"
    r"|APEX mainnet is holding\b"
    r"|APEX mainnet:\s+\d+\s+opening order\(s\) were held back\b"
    r"|APEX mainnet:\s+the HYPE spot and its short differ\b"
    r"|APEX mainnet:\s+a reduction of\b"
    r")",
    re.I,
)
_NON_LIVE_RX = re.compile(r"\b(?:testnet|paper)\b", re.I)
_URGENT_DIRECT_RX = re.compile(
    r"\bAPEX MAINNET\b"
    r"|APEX mainnet loop is still quiet\b"
    r"|quiet-loop watcher is not running\b"
    r"|APEX has stopped reporting:.*(?:[Mm]ainnet is ARMED|with [Mm]ainnet ARMED)"
    r"|APEX mainnet:.*(?:from liquidation|protective stop on the exchange could not be placed|failed order\(s\)|first order in \S+ failed)"
    r"|\bLOCK LOST\b"
    r"|\block lost\b"
    r"|\bALERT state lock\b"
)
_URGENT_LIVE_RX = re.compile(
    r"\b(?:mainnet|live)\b.*\bquiet\b"
    r"|\bdisarmed\b.*\bposition\(?s?\)?\s+open\b"
    r"|\b(?:circuit[- ]?breaker|loss[- ]?trip|revert[- ]?gas breaker|gas[- ]?floor halt|breaker tripped)\b"
    r"|\b(?:flatten_incomplete|flatten incomplete|flatten left\b.*\bopen)\b"
    r"|\b(?:naked\s+(?:hedge|short|leg)|unhedged\s+leg)\b"
    r"|\b(?:boot\s+)?reconcile\b.*\bdisagree"
    r"|\bvenue and the book disagree\b"
    r"|\b(?:fleet\s+quarantine|quarantined|GLOBAL_HALT)\b"
    r"|\bfleet\b.*\bHALT\b"
    r"|\bHALT\b.*\bfleet\b",
    re.I,
)
_RESEARCH_RX = re.compile(
    r"^(?:"
    r"paper scoring\b"
    r"|builder market paper scoring\b"
    r"|(?:the )?paper runner\b"
    r"|paper hedge gap\b"
    r"|(?:the )?stack_[a-z0-9_]+ (?:runner|book|hedge gap)\b"
    r"|stack_dyn:\s"
    r"|macro shadow\b"
    r"|estate shadow\b"
    r"|bayes_band\b"
    r"|outcome_taker\b"
    r"|twap_lifecycle\b"
    r"|outcome market\b"
    r"|funding is low\b"
    r"|carry funding missing on latest day\b"
    r"|execution attribution is stale\b"
    r"|weekend_fade(?:'s)?\b"
    r"|markets out of growth mode\b"
    r"|(?:research|paper)\s+(?:note|digest|summary)\b"
    r")"
    r"|\bhas FAILED its forward rule\b"
    r"|\bpaper score failed\b"
    r"|\bfailed to score\b"
    r"|\bwas not scored today\b"
    r"|\badds nothing to the composite\b",
    re.I,
)


def _classify_item(item: str) -> str:
    s = _STILL_OPEN_RX.sub("", _RETRY_PREFIX_RX.sub("", str(item or "").strip()))
    if not s:
        return ALERT_OPS
    if _DAILY_DIGEST_RX.match(s):
        return ALERT_RESEARCH
    if _RECOVERY_OPS_RX.match(s):
        return ALERT_OPS
    if is_money(s) or _URGENT_DIRECT_RX.search(s):
        return ALERT_URGENT
    is_non_live = bool(_NON_LIVE_RX.search(s)) and "mainnet" not in s.lower()
    if not is_non_live and _URGENT_LIVE_RX.search(s):
        return ALERT_URGENT
    if _RESEARCH_RX.search(s):
        return ALERT_RESEARCH
    return ALERT_OPS


def classify_alert(text: str) -> str:
    """Classify an alert or problem into ALERT_URGENT (priority 5), ALERT_OPS (priority 3), or ALERT_RESEARCH (priority 2)."""
    s = _RETRY_PREFIX_RX.sub("", str(text or "").strip())
    if not s:
        return ALERT_OPS
    if _DAILY_DIGEST_RX.match(s):
        return ALERT_RESEARCH
    if _CLEARED_PREFIX_RX.match(s):
        body = _CLEARED_PREFIX_RX.sub("", s, count=1).strip()
        parts = [p.strip() for p in body.split(" | ") if p.strip()]
        if parts and all(_classify_item(p) == ALERT_RESEARCH for p in parts):
            return ALERT_RESEARCH
        return ALERT_OPS
    if _RECOVERY_OPS_RX.match(s):
        return ALERT_OPS
    has_env = bool(_ENVELOPE_PREFIX_RX.match(s))
    inner = _ENVELOPE_PREFIX_RX.sub("", s, count=1).strip() if has_env else s
    if has_env:
        active = re.split(r"\s+Cleared:\s+", inner, maxsplit=1)[0].strip()
        if _classify_item(active) == ALERT_URGENT:
            return ALERT_URGENT
        parts = [p.strip() for p in active.split(" | ") if p.strip()]
        if any(_classify_item(p) == ALERT_URGENT for p in parts):
            return ALERT_URGENT
        if parts and all(_classify_item(p) == ALERT_RESEARCH for p in parts):
            return ALERT_RESEARCH
        if re.match(r"^paper scoring ran without\b", active, re.I):
            return ALERT_RESEARCH
        return ALERT_OPS
    return _classify_item(inner)


def alert_headers(text: str = "", *, tier: Optional[str] = None) -> dict:
    """ntfy Title, Priority, and Tags headers for `tier` (or inferred from `text` via classify_alert)."""
    resolved = classify_alert(text) if tier is None else str(tier).strip().upper()
    if resolved not in ALERT_TIERS:
        raise ValueError(f"unknown alert tier: {tier!r} (expected one of {', '.join(ALERT_TIERS)})")
    spec = ALERT_TIERS[resolved]
    return {"Title": spec["title"], "Priority": str(spec["priority"]), "Tags": spec["tags"]}


def popup(text: str, screen: bool = True, strict: bool = False, *, tier: Optional[str] = None) -> dict:
    """A message to the owner by every channel there is: the phone topic (ntfy) and, on Windows, this PC's screen. Each is always tried:
    the phone push used to run first and raise, so with the internet down the screen message (the only channel that works offline) was
    never attempted and nothing was recorded (three outages, 2026-11-17/18). Raises only when nothing was delivered, so the hour tries
    again; with strict, also when a phone topic is set and the phone did not take it (phone_taken), the error's .channels saying what
    did. screen=False: the phone only, for a retry of a message the screen already showed. tier: explicit ALERT_URGENT / ALERT_OPS /
    ALERT_RESEARCH override (when None, inferred from text via classify_alert). Returns {channel: "sent" | "failed: <error type>"},
    written to logs/hl_alerts.log after the sending."""
    tier_hdrs = alert_headers(text, tier=tier)
    out, screen_error = {}, None
    try:
        from .alert_config import alert_url
        url = alert_url()                            # the env var, or the topic set on the Phones page: a private ntfy topic
    except Exception as e:
        url, out["phone"] = "", f"failed: {type(e).__name__}"
    if url:
        try:
            import requests
            headers = {**tier_hdrs, **_ntfy_auth()}  # distinct tier Priority/Tags/Title (R-066) + protected topic token (R-065)
            requests.post(url, data=text.encode("utf-8"), headers=headers, timeout=15).raise_for_status()
            out["phone"] = "sent"
        except Exception as e:                       # no network, a refused topic, a rate limit: the screen is still tried
            out["phone"] = f"failed: {_why(e)}"
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (401, 403):
                _urgent_local(code)
    if screen and sys.platform == "win32" and not os.environ.get("APEX_NO_SCREEN"):     # the test suite sets it: no popups on the PC
        # From an S4U task (the hourly tasks since 2026-11-12) there may be no screen to reach. A phone push that went out is enough.
        try:
            subprocess.run(["msg.exe", "*", "/TIME:3600", text[:255]], check=True, timeout=30, capture_output=True)
            out["screen"] = "sent"
        except (OSError, subprocess.SubprocessError) as e:
            out["screen"], screen_error = f"failed: {type(e).__name__}", e
    _log_alert(text, out)
    if out and "sent" not in out.values():           # with nothing delivered nothing is saved as told, and the next hour tries again
        if screen_error is not None and "phone" not in out:
            raise screen_error                       # the screen was the only channel: its own error, as before
        e = AlertFailed("no alert channel delivered: " + "; ".join(f"{k} {v}" for k, v in out.items()))
        e.channels = out
        raise e from None
    if strict and not phone_taken(out):
        e = AlertFailed("the phone did not take it: " + "; ".join(f"{k} {v}" for k, v in out.items()))
        e.channels = out
        raise e
    return out


_DEFAULT_POPUP = popup


class MemoryWatch:
    """The hourly check is too slow: SearchIndexer has eaten 30 GB in under an hour. The recorder runs all the time, so it looks every minute and warns once per episode."""

    def __init__(self, read=commit_free_gb, notify=popup, warn_gb: float = MEMORY_WARN_GB, every_s: float = 60.0):
        self.read, self.notify, self.warn_gb, self.every_s = read, notify, warn_gb, every_s
        self.last, self.warned = 0.0, False

    def tick(self, now: float) -> bool:
        """True if a warning went out. A failure here must never stop the recording."""
        if now - self.last < self.every_s:
            return False
        self.last = now
        try:
            left = self.read()
            if left is None:
                return False
            if left >= 2 * self.warn_gb:
                self.warned = False
            if left < self.warn_gb and not self.warned:
                self.notify(f"APEX: memory is running out, {left:.0f} GB left. Find what is using it in Task Manager. If it is SearchIndexer, run as admin: Restart-Service WSearch -Force")
                self.warned = True
                return True
        except Exception as e:
            print(f"memory watch failed: {type(e).__name__}", flush=True)
        return False


# A measure that changes from hour to hour. A number inside a name (multi_fade_25, pm_core_10, XYZ100) is part of the name: until
# lane E1 every digit was replaced, so a problem with multi_fade_25 and then one with multi_fade_50 read as the same problem and the
# second was never sent.
_UNIT = r"(?:%|bp\b|x\b|[hms]\b|min(?:ute)?s?\b|hours?\b|hrs?\b|hourly\b|days?\b|d\b|weeks?\b|sec(?:ond)?s?\b|ms\b|GB\b|cycles?\b|passes\b|in a row\b)"
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:?\d{2}|Z)?)?|\b\d{1,2}:\d{2}(?::\d{2})?\b")
# Any number that is not part of a name: not right after a letter, digit, underscore or dot, and followed by a unit or by nothing that
# continues a word. Counts, prices, HTTP codes and equity fold too (review of lane E1); multi_fade_25, XYZ100 and v2 stay as they are.
_MEASURE = re.compile(r"(?<![A-Za-z0-9_.])(?:[-+−]?\$\s?\d[\d,]*(?:\.\d+)?|[-+−]?\d[\d,]*(?:\.\d+)?(?:(?=\s?" + _UNIT + r")|(?![A-Za-z0-9_])))")


# Streak clauses added from the 2nd consecutive failure (e.g. ", 2 hours in a row") or singular->plural transitions ("(1 start in a row)"
# vs "(2 starts in a row)", ", 1 cycle in a row" vs ", 2 cycles in a row") must not change an ongoing problem's identity key and emit a
# false "Cleared:" while the failure continues (audit R-070 / DAY2-11, 2026-12-05).
_STREAK_UNIT = r"(?:hours?|hrs?|cycles?|starts?|hourly\s+passes|passes|runs?)"
_STREAK_CLAUSE = re.compile(
    r"\s*\(\s*(?:\d+|#)\s+" + _STREAK_UNIT + r"\s+in\s+a\s+row\s*\)"
    r"|,\s*(?:for\s+)?(?:\d+|#)\s+" + _STREAK_UNIT + r"\s+in\s+a\s+row\b",
    re.I,
)
_STREAK_PLAIN = re.compile(r"\b(?:\d+|#)\s+(hours?|hrs?|cycles?|starts?|passes|runs?)\s+in\s+a\s+row\b", re.I)
_STREAK_SINGULAR = {
    "hour": "hour", "hours": "hour", "hr": "hr", "hrs": "hr",
    "cycle": "cycle", "cycles": "cycle", "start": "start", "starts": "start",
    "pass": "pass", "passes": "pass", "run": "run", "runs": "run",
}


def _kind(problem: str) -> str:
    problem = re.sub(r"0x[0-9a-fA-F]+", "#", problem)        # an object's address in an error text is not a new problem (review, 2026-11-18)
    problem = _STAMP.sub("#", problem)                        # a time stamp in the text moves every hour
    problem = _STREAK_CLAUSE.sub("", problem)                 # strip optional streak count so hour 1 and hour 2 share one identity (R-070)
    problem = _STREAK_PLAIN.sub(lambda m: f"# {_STREAK_SINGULAR[m.group(1).lower()]} in a row", problem)
    return _MEASURE.sub("#", problem)                         # "stopped 12 min ago" and "stopped 72 min ago" are one problem


def _send(notify, text: str, screen: bool, *, tier: Optional[str] = None):
    """notify(text); for the default popup, passes screen and explicit tier (R-066); monkeypatched popup keeps (text, screen=screen)."""
    if notify is _DEFAULT_POPUP:
        return popup(text, screen=screen, tier=tier)
    if notify is popup:
        return popup(text, screen=screen)
    return notify(text)


def _flush_mainnet_outbox() -> Optional[dict]:
    """The hourly tick retries mainnet's undelivered notices too: after the loop disarms itself it exits, and its DISARMED notice must
    still reach the phone. Only when the outbox exists. Never raises."""
    try:
        if not (MAINNET / "outbox.jsonl").exists():
            return None
        from .live import mainnet
        return mainnet.flush_outbox()
    except Exception as e:
        return {"error": type(e).__name__}


def alert(path: Path = ALERTS, notify=popup, **kw) -> List[str]:
    """Run the checks each hour and tell the owner once when a problem appears, once when it clears, and again only if it comes back
    (a DAILY_KINDS problem: once a day while it lasts). A problem counts as told only when phone_taken: with a topic set, a message the
    screen showed but the phone did not take is sent to the phone again next hour (not to the screen again). What the last message
    reached is kept beside the problems (ALERT_LAST): channels and error types, never the topic.
    A real-money problem (is_money, audit R-063) is told again while it lasts, at most once per gap: 60 min after it was told, then 120,
    240 and every 360 min (the gap kept per kind in "repeat_min" beside "told_at"; both dropped when it clears, so a return starts at 60
    again). A reminder the phone did not take stays due and is tried next hour without moving the ladder. Real-money items come first in
    the message. kw["now"] (a test's clock) is passed to check() and also times the reminders."""
    _flush_mainnet_outbox()
    bad = check(**kw)[1]
    saved = _json(Path(path))
    known = list(dict.fromkeys(_kind(k) for k in saved.get("problems", []) if isinstance(k, str)))
    shown = {_kind(k) for k in (saved.get("screen_only") or []) if isinstance(k, str)}   # on the screen, still owed to the phone
    told_at: dict = {}
    if isinstance(saved.get("told_at"), dict):
        for k, v in saved["told_at"].items():
            if isinstance(k, str):
                told_at[_kind(k)] = v
    texts: dict = {}
    if isinstance(saved.get("texts"), dict):
        for k, v in saved["texts"].items():
            if isinstance(k, str):
                texts[_kind(k)] = v
    every: dict = {}
    if isinstance(saved.get("repeat_min"), dict):
        for k, v in saved["repeat_min"].items():
            if isinstance(k, str):
                every[_kind(k)] = v
    cleared_owed_prev = list(dict.fromkeys(_kind(k) for k in (saved.get("cleared_owed") or []) if isinstance(k, str)))
    now = pd.Timestamp(kw["now"]) if kw.get("now") is not None else pd.Timestamp.now(tz="UTC")
    now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
    at = now.isoformat(timespec="seconds")
    kinds = {_kind(x): x for x in bad}
    money = {k for k, x in kinds.items() if is_money(x)}

    def again(k: str) -> bool:
        a = _age_h(told_at.get(k), now)
        if k in money:
            gap = every.get(k)
            gap = float(gap) if isinstance(gap, (int, float)) and gap > 0 else float(MONEY_REPEAT_MIN[0])
            return a is None or a * 60 >= gap - MONEY_REPEAT_SLACK_MIN
        if not k.startswith(DAILY_KINDS):
            return False
        return a is None or a >= DAILY_REMIND_H
    fresh = [x for k, x in kinds.items() if k not in known or again(k)]
    fresh = [x for x in fresh if _kind(x) in money] + [x for x in fresh if _kind(x) not in money]     # real money first
    repeats = {_kind(x) for x in fresh if _kind(x) in money and _kind(x) in known}
    cleared = [k for k in known if k not in kinds] + [k for k in cleared_owed_prev if k not in kinds and k not in known]
    cleared = list(dict.fromkeys(cleared))
    last = saved.get(ALERT_LAST)
    told = [k for k in known if k in kinds]                    # still open, already told
    owed_clear: List[str] = []
    screen_only = sorted(k for k in shown if k in kinds and k not in known)
    if fresh or cleared:
        # R-066 / DAY2-6: split into distinct alert tiers; URGENT alarms are NEVER grouped with OPS, RESEARCH, or Cleared items.
        fresh_urgent = [x for x in fresh if classify_alert(x) == ALERT_URGENT]
        fresh_ops = [x for x in fresh if classify_alert(x) == ALERT_OPS]
        fresh_research = [x for x in fresh if classify_alert(x) == ALERT_RESEARCH]
        cleared_texts = [str(texts.get(k) or k)[:200] for k in cleared]
        cleared_tier = (ALERT_RESEARCH
                        if (cleared and all(classify_alert(str(texts.get(k) or k)) == ALERT_RESEARCH for k in cleared))
                        else ALERT_OPS)
        batches: List[Tuple[str, List[str], List[str], str]] = []
        for x in fresh_urgent:
            item = "still open: " + x if _kind(x) in repeats else x
            batches.append((ALERT_URGENT, [x], [], "APEX REAL MONEY needs attention. " + item))
        cleared_attached = False
        if fresh_ops:
            items_ops = [("still open: " + x if _kind(x) in repeats else x) for x in fresh_ops]
            head_ops = "APEX REAL MONEY needs attention. " if any(_kind(x) in money for x in fresh_ops) else "APEX needs attention. "
            parts_ops = [head_ops + " | ".join(items_ops)] + (["Cleared: " + " | ".join(cleared_texts)] if cleared else [])
            batches.append((ALERT_OPS, fresh_ops, cleared, " ".join(parts_ops)))
            cleared_attached = True
        if fresh_research:
            items_res = [("still open: " + x if _kind(x) in repeats else x) for x in fresh_research]
            if cleared and not cleared_attached and cleared_tier == ALERT_RESEARCH:
                parts_res = ["APEX needs attention. " + " | ".join(items_res), "Cleared: " + " | ".join(cleared_texts)]
                batches.append((ALERT_RESEARCH, fresh_research, cleared, " ".join(parts_res)))
                cleared_attached = True
            else:
                batches.append((ALERT_RESEARCH, fresh_research, [], "APEX needs attention. " + " | ".join(items_res)))
        if cleared and not cleared_attached:
            batches.append((cleared_tier, [], cleared, "APEX: Cleared: " + " | ".join(cleared_texts)))

        delivered_any = False
        failed_last = None
        remaining_fresh = len(fresh)
        remaining_cleared = list(cleared)
        for tier, batch_fresh, batch_cleared, text in batches:
            screen = not batch_fresh or any(_kind(x) not in shown for x in batch_fresh)
            try:
                sent = _send(notify, text, screen, tier=tier)
            except Exception as e:                   # unsent items are not saved as told, so the next hour tries again
                channels = str(e)[len("no alert channel delivered: "):] if isinstance(e, AlertFailed) else f"failed: {_why(e)}"
                saved_told = list(dict.fromkeys(told))
                err_state = {
                    **saved,
                    "problems": saved_told if delivered_any else known,
                    "screen_only": screen_only,
                    "cleared_owed": list(dict.fromkeys(owed_clear + remaining_cleared)) if delivered_any else cleared_owed_prev,
                    "told_at": {k: v for k, v in told_at.items() if k in kinds},
                    "repeat_min": {k: v for k, v in every.items() if k in money},
                    ALERT_LAST: {"at": at, "delivered": False, "channels": channels, "problems": remaining_fresh},
                }
                if delivered_any:
                    err_state["texts"] = {k: x[:300] for k, x in kinds.items()}
                _save_alerts(Path(path), err_state)
                raise
            ok = phone_taken(sent)
            cur_last = {"at": at, "delivered": ok, "channels": sent if isinstance(sent, dict) else "sent",
                        "problems": len(batch_fresh), "cleared": len(batch_cleared), "tier": tier}
            if not ok:
                failed_last = cur_last
            last = failed_last or cur_last
            remaining_fresh = max(0, remaining_fresh - len(batch_fresh))
            remaining_cleared = [k for k in remaining_cleared if k not in batch_cleared]
            if ok:
                delivered_any = True
                told += [_kind(x) for x in batch_fresh]
                told_at.update({_kind(x): at for x in batch_fresh})
                for k in (_kind(x) for x in batch_fresh if _kind(x) in money):   # next gap: 60 for new, else double, at most 360
                    every[k] = _repeat_gap(every.get(k)) if k in repeats else float(MONEY_REPEAT_MIN[0])
                screen_only = [k for k in screen_only if k not in told]
            else:                                    # the screen showed it, the phone did not take it: the phone is tried again next hour
                screen_only = sorted(set(screen_only) | {_kind(x) for x in batch_fresh})
                told += [k for k in (_kind(x) for x in batch_fresh) if k in known]
                owed_clear.extend(batch_cleared)
    told = list(dict.fromkeys(told))
    owed_clear = list(dict.fromkeys(owed_clear))
    _save_alerts(Path(path), {"problems": told, "screen_only": screen_only, "cleared_owed": owed_clear,
                              "told_at": {k: v for k, v in told_at.items() if k in kinds},
                              "repeat_min": {k: v for k, v in every.items() if k in money},
                              "texts": {k: x[:300] for k, x in kinds.items()}, **({ALERT_LAST: last} if last else {})})
    return bad


def open_problems(path: Path = ALERTS) -> List[str]:
    """The problems alert() last found open, in their own words: for the daily summary's reminder."""
    saved = _json(Path(path))
    texts = saved.get("texts") if isinstance(saved.get("texts"), dict) else {}
    return [str(x) for x in texts.values()]


def _save_alerts(path: Path, d: dict) -> None:
    """Durable (fsutil.write_durable). Never raises: a disk that cannot take the record must not stop the alert itself."""
    try:
        from .fsutil import write_durable
        write_durable(Path(path), d, indent=None)
    except Exception as e:
        print(f"alert record not written: {type(e).__name__}", flush=True)


def delivery_lines(path: Path = None) -> Tuple[List[str], List[str]]:
    """Whether the last alert reached anyone, from what alert() recorded."""
    last = _json(Path(path or ALERTS)).get(ALERT_LAST)
    if not isinstance(last, dict):
        return [], []
    ch = last.get("channels")
    how = "; ".join(f"{k} {v}" for k, v in ch.items()) if isinstance(ch, dict) else str(ch or "")
    if last.get("delivered"):
        return [f"Last alert: {str(last.get('at'))[:16]} UTC, {how or 'sent'}"], []
    line = f"Last alert: NOT DELIVERED at {str(last.get('at'))[:16]} UTC ({how}); it is tried again each hour"
    refused = re.search(r"HTTP (401|403)\b", how)
    if refused:                                       # a protected topic without the right token: nothing reaches the phone (R-065)
        return [line], [f"URGENT: phone alerts are REFUSED by ntfy (HTTP {refused.group(1)}): the topic needs an access token and the one "
                        "set here is missing or wrong. Set it on the Phones page or in APEX_NTFY_TOKEN"]
    return [line], []


def main() -> int:
    lines, bad = check()
    print("\n".join(lines))
    print("\nNeeds attention:" if bad else "\nAll healthy.")
    for x in bad:
        print(" -", x)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
