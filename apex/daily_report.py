"""Local morning evidence report: python -m apex.daily_report [--day YYYY-MM-DD]."""
from __future__ import annotations

import argparse
import importlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
LOOKS = (28, 56, 112, 182)


def stamp(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def call(module, name, *args, **kwargs):
    return getattr(importlib.import_module("apex." + module), name)(*args, **kwargs)


def progress(name, days):
    days = int(days)
    nxt = next((n for n in LOOKS if n > days), None)
    return f"{name}: {days} scored days; " + (f"next checkpoint {nxt} ({nxt-days} remaining)" if nxt else "all checkpoints reached")


def equity_line(end):
    import pandas as pd
    path = Path(f"state/hl_core_exec/{call('live.testnet_gap', 'live_runner')}/testnet/journal.jsonl")     # stack_max, or stack_max_1k after the switch
    rows = [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]
    eq = call("live.testnet_gap", "equity_series", rows)
    eq = eq[eq.index < pd.Timestamp(end).tz_localize(None)]
    start = pd.Timestamp(end.date()).tz_localize(None)
    if end.hour == 0 and end.minute == 0:
        start -= pd.Timedelta(days=1)
    before = eq[eq.index <= start]
    today = eq[eq.index >= start]
    if eq.empty:
        raise ValueError("no equity observations in window")
    lead = f"Testnet equity {eq.iloc[-1]:,.2f} at {eq.index[-1]} UTC"
    if before.empty or today.empty:
        return lead + "; day change unavailable: missing boundary or current-day mark"
    ret, transfers = call("live.testnet_gap", "journal_return", eq, before.index[-1], eq.index[-1])
    return lead + f"; day change {eq.iloc[-1]-before.iloc[-1]:+,.2f} (balance); return {ret:+.2%}, {transfers} transfers excluded; baseline {before.index[-1]} UTC"


def runner_lines():
    # An absent scored-book directory suppresses the optional comparison columns.
    lines = call("hl_scoreboard", "runner_lines", shadow=Path("state/hl_core_exec/.daily_report_no_scored_books"), exec_dir=Path("state/hl_core_exec"))
    return [s for s in lines if "under its scored book" not in s]


def family_lines():
    s = read_json("state/fwd_desk/summary.json")
    groups = {}
    for cell in s["cells"]:
        groups.setdefault(cell["source"], []).append(int(cell["days"]))
    result = [progress(k, min(v)) + (f"; cells range {min(v)}-{max(v)} days" if min(v) != max(v) else "") for k, v in sorted(groups.items())]
    result += [f"{k}: unavailable: no scored cells in saved summary; next checkpoint 28" for k in ("wallet", "declared", "model", "learner", "fresh", "vault") if k not in groups]
    return ["; ".join(result)]


def ledger_lines():
    source = call("fund.ledger", "board_lines")
    # Reuse verified figures, omit planning ranges, scored comparisons and running Sharpe/verdict labels.
    out = [source[0]]
    for line in source[1:]:
        if " registered " in line:
            out.append(line)
        elif line.strip().startswith("proven:"):
            out[-1] += "; " + line.strip().split(", Sharpe")[0]
    return out


def ledger_online(end):
    """The newest saved online ledger check (keepalive runs one a day): its verdict, its last line and how old it is."""
    files = sorted(p for p in Path("reports/ledger_online").glob("*.txt") if p.stem <= f"{end:%Y-%m-%d}")
    if not files:
        raise FileNotFoundError("no saved online check")
    newest = files[-1]
    text = newest.read_text(encoding="utf-8", errors="replace").splitlines()
    verdict = text[-1].strip() if text and text[-1].strip() in ("PASS", "FAIL") else "unfinished or crashed (no PASS/FAIL line)"
    head = next((s for s in text if s.startswith("Ledger ")), "")
    age = (end.date() - datetime.strptime(newest.stem, "%Y-%m-%d").date()).days
    note = "" if verdict == "PASS" and age <= 1 else "; alert: " + ("the check did not pass" if verdict != "PASS" else f"newest check is {age} days old")
    return f"{newest.stem}: {verdict}" + (f"; {head.split(': ', 1)[-1]}" if head else "") + note


def evidence_copy(end):
    """The newest off-PC evidence copy (keepalive runs scripts/evidence_backup.py --push once a day). On 2026-11-13 a quoting error
    stopped every run before python started and nothing said so; this line is how a missing or failed copy gets seen."""
    files = sorted(p for p in Path("reports/evidence").glob("*.txt") if p.stem <= f"{end:%Y-%m-%d}")
    if not files:
        raise FileNotFoundError("no saved evidence copy")
    newest = files[-1]
    text = [s.strip() for s in newest.read_text(encoding="utf-8", errors="replace").splitlines() if s.strip()]
    ok = any(s.startswith("Pushed to origin") for s in text)
    failed = next((s for s in text if s.startswith("push failed") or s.startswith("Traceback")), None)
    age = (end.date() - datetime.strptime(newest.stem, "%Y-%m-%d").date()).days
    verdict = "pushed" if ok else (failed[:160] if failed else "unfinished or crashed (no 'Pushed' line)")
    note = "" if ok and age <= 1 else "; alert: " + ("the copy did not reach origin" if not ok else f"newest copy is {age} days old")
    return f"{newest.stem}: {verdict}" + note


def book_progress():
    groups = {}
    for row in call("desk_books", "summary"):
        groups.setdefault(row["days"], []).append(row["book"])
    return [progress(", ".join(names), days) for days, names in sorted(groups.items())]


def gap_lines():
    runner = call("live.testnet_gap", "live_runner")                 # the runner the testnet copy runs now
    saved = read_json(f"state/hl_core_exec/{runner}/testnet/gap.json")
    # The saved output is sufficient; never call gap(), which fetches prices and writes state.
    # status_line carries the same-span figures (testnet, paper over the identical hours, gap) and the split of the gap.
    short = call("live.testnet_gap", "status_line", runner)
    execution = [s for s in [call("live.testnet_gap", "execution_line", saved)] if s]
    return ([short] + execution) if short else call("live.testnet_gap", "lines", saved)


def recorder(path, end, hourly=False):
    files = [p for p in Path(path).rglob("*") if p.is_file() and p.suffix in (".gz", ".parquet", ".jsonl", ".xz")]
    if not files:
        raise FileNotFoundError("no recorder files")
    latest = max(p.stat().st_mtime for p in files)
    age = (end.timestamp() - latest) / 3600
    result = f"last write {datetime.fromtimestamp(latest, UTC):%Y-%m-%d %H:%M UTC}; age {age:.1f}h"
    if hourly:
        hours = set()
        for p in files:
            try:
                hours.add(stamp(p.parent.name + "T" + p.name[:2] + ":00:00"))
            except ValueError:
                continue
        closed = end.replace(minute=0, second=0, microsecond=0)
        missing = sum(closed - timedelta(hours=i) not in hours for i in range(1, 25))
        result += f"; {missing}/24 closed hourly files missing (file presence only)"
    else:
        result += "; gaps unavailable: non-hourly archive"
    return result


def tick_health(end):
    text = Path("logs/fund_tick.log").read_text(encoding="utf-8", errors="replace")
    blocks = re.split(r"(?m)^--- (\S+) fund tick[^\n]*\n", text)
    ticks = [(stamp(blocks[i]), blocks[i+1]) for i in range(1, len(blocks)-1, 2) if stamp(blocks[i]) < end][-24:]
    if not ticks:
        raise ValueError("no tick headers")
    bad = []
    durations = []
    for at, body in ticks:
        labels = set()
        for line in body.splitlines():
            clean = line.replace('\\"', '"')
            if re.search(r'(?i)traceback|timed? out|timeout|killed|(?:^|\s)FAILED\b|"failed"\s*:\s*[1-9]', clean):
                # Do not copy arbitrary stderr or account details into the report.
                label = re.match(r"[\w.-]+", line)
                labels.add(label.group() if label else "exception")
        if labels:
            bad.append(f"{at:%m-%d %H:%M} " + "/".join(sorted(labels)))
        marks = [stamp(m) for m in re.findall(r'"(?:ran|completed)"\s*:\s*"(\d{4}-\d{2}-\d{2}T[^"\\]+)"', body.replace('\\"', '"'))]
        elapsed = [(m-at).total_seconds()/60 for m in marks if at <= m < at+timedelta(hours=6)]
        if elapsed:
            durations.append(max(elapsed))
    return [f"Last {len(ticks)} ticks: {ticks[0][0]:%m-%d %H:%M} to {ticks[-1][0]:%m-%d %H:%M} UTC; latest age {(end-ticks[-1][0]).total_seconds()/3600:.1f}h; {len(bad)} with failure markers",
            "Duration: " + (f"observed lower bounds {min(durations):.1f}–{max(durations):.1f} min; no completion marker, exact durations unavailable" if durations else "unavailable: no step timestamps/completion markers"),
            "Failed/timed out/killed steps: " + ("; ".join(bad) if bad else "none logged in these ticks")]


def crashes(end):
    folder = Path("logs/child_errors")
    if not folder.exists():
        raise FileNotFoundError("child_errors directory missing")
    files = [p for p in folder.iterdir() if p.is_file()]
    recent = [p for p in files if end.timestamp()-86400 <= p.stat().st_mtime < end.timestamp()]
    return f"Child error files: {len(files)} retained, {len(recent)} written in last 24h; " + ", ".join(p.name for p in sorted(recent)[-6:])


def kronos(end):
    files = list(Path("state/kronos_fwd/preds").glob("*/*.parquet"))
    if not files:
        raise FileNotFoundError("no forecast files")
    times = [stamp(p.parent.name + "T" + p.stem + ":00:00") for p in files]
    return f"Kronos: {sum(end-timedelta(hours=24) <= t < end for t in times)} forecast batches in last 24h; latest stored forecast {max(times):%Y-%m-%d %H:%M UTC}"


def tickets(end):
    from .live.order_gate import TICKETS
    paths = list(Path("state/hl_core_exec").glob("**/" + TICKETS))
    if not paths:
        raise FileNotFoundError("no order gate tickets")
    passed = blocked = 0
    for path in paths:
        active = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if re.match(r"^\d{4}-\d{2}-\d{2}T", line):
                t = stamp(line.split()[0])
                active = end-timedelta(hours=24) <= t < end
            elif active:
                passed += bool(re.search(r"ORDER \d+/\d+ PASS:", line))
                blocked += bool(re.search(r"ORDER \d+/\d+ BLOCK:", line))
    return f"Order gate last 24h: {passed+blocked} tickets; {passed} passed; {blocked} blocked (tickets are checks, not fills)"


def machine_errors(end, run=None):
    """Corrected hardware errors Windows logged (WHEA-Logger), last 24 h and 7 days. The i9-14900KF here logs internal
    parity errors on the same cores with current microcode (0x12F, 2026-11-12): a rising count means the CPU is getting worse."""
    if sys.platform != "win32" and run is None:
        raise OSError("Windows event log only")
    script = ("$e = Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-WHEA-Logger'; "
              "StartTime=(Get-Date).AddDays(-7)} -ErrorAction SilentlyContinue; "
              "$e | ForEach-Object { $_.TimeCreated.ToUniversalTime().ToString('o') }")
    run = run or (lambda: subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=60).stdout)
    times = [stamp(s.strip()[:19]) for s in run().splitlines() if s.strip()]
    day = sum(t >= end - timedelta(hours=24) for t in times)
    return f"Corrected hardware errors (WHEA): {day} in the last 24h, {len(times)} in 7 days" + ("; alert: new errors today" if day else "")


def disk(end):
    free = shutil.disk_usage(Path.cwd()).free
    previous = Path("reports") / f"daily_{end.date()-timedelta(days=1)}.md"
    baseline = re.search(r"<!-- disk_free_bytes=(\d+) -->", previous.read_text(encoding="utf-8")) if previous.exists() else None
    growth = f"{(int(baseline[1])-free)/2**30:+.2f} GiB volume used since previous report" if baseline else "unavailable: no previous daily disk baseline"
    return f"Disk free {free/2**30:.2f} GiB; growth {growth}. <!-- disk_free_bytes={free} -->"


def build_report(day=None, now=None):
    now = now or datetime.now(UTC)
    report_day = datetime.strptime(day, "%Y-%m-%d").date() if day else now.date()
    end = min(now, datetime.combine(report_day + timedelta(days=1), datetime.min.time(), UTC))
    lines = [f"# APEX daily evidence - {report_day}", "", f"Generated {now:%Y-%m-%d %H:%M UTC}. Activity window ends {end:%Y-%m-%d %H:%M UTC}; statuses are current local snapshots, not historical reconstruction.", ""]
    issues = []

    def add(label, fn):
        try:
            value = fn()
            if not value:
                raise ValueError("no local observations")
            values = [value] if isinstance(value, str) else value
            for v in values:
                lines.append(f"- {label}: {v}")
                if any(s in str(v).lower() for s in ("unavailable", "alert:", "does not verify", "corrupt", "stale")):
                    issues.append(label)
        except Exception as exc:
            # Exception messages can contain private record contents; report class and source only.
            lines.append(f"- {label}: unavailable: {type(exc).__name__} (missing, unreadable or invalid source)")
            issues.append(label)

    lines += ["## 1. Headline", "", "Operational monitoring only; running returns are not research evidence.", ""]
    add("Testnet", lambda: equity_line(end))
    add("Runners", runner_lines)
    add("Ledger", ledger_lines)
    add("Ledger online check", lambda: ledger_online(end))
    add("Evidence copy off the PC", lambda: evidence_copy(end))
    add("Saved testnet gap", gap_lines)
    lines += ["", "## 2. Data recorders", ""]
    sources = {f"Tape {k}": (f"data/hl/tape/{k}", True) for k in ("bbo", "book", "ctx", "trades")}
    sources.update({"Wallets": ("state/wallet_book/snaps", True), "Vaults": ("state/vault_book/snaps", True), "Declared TWAP": ("state/declared_flow", False), "Native TWAP": ("state/twap_lifecycle", False)})
    for kind in ("upbit_flags", "upbit_wallets", "binance_gates", "binance_borrow"):
        sources["Gate " + kind] = ("state/gates/" + kind, True)
    for label, (path, hourly) in sources.items():
        add(label, lambda p=path, h=hourly: recorder(p, end, h))
    add("Vault status", lambda: call("vault_book", "status_line"))
    add("TWAP lifecycle", lambda: call("twap_lifecycle", "status_line"))
    lines += ["", "## 3. Forward research", "", "House rule: verdicts come only at days 28/56/112/182 at t 3.9, with the registered gates. No running figures are evidence.", ""]
    # Only retain the progress line: the combined desk status also contains running book returns.
    add("Forward desk status", lambda: [s.split("Candidates:")[0] for s in call("fwd_desk", "status_lines") if s.startswith("Forward desk:")])
    add("Families", family_lines)
    add("Desk books", book_progress)
    add("Tape lab", lambda: call("tape_lab", "status_line"))
    add("XYZ ORB", lambda: call("xyz_orb", "status_line"))
    add("Outcome taker", lambda: call("outcome_taker", "status_line"))
    lines += ["", "## 4. Operations", ""]
    add("Hourly tick", lambda: tick_health(end))
    add("Crashes", lambda: crashes(end))
    add("Forecasts", lambda: kronos(end))
    add("Gate", lambda: tickets(end))
    add("Storage", lambda: disk(end))
    add("Machine", lambda: machine_errors(end))
    lines += ["", "## 5. Owner actions", ""]
    if issues:
        lines.append("- Inspect unavailable or unhealthy sources: " + ", ".join(dict.fromkeys(issues)) + ".")
    lines += ["- Review tick failures, child error files, recorder gaps and blocked tickets above; investigate before considering any operational change.", "- Keep collecting to registered checkpoints. No promotion or risk-limit change follows from this report.", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", type=lambda s: datetime.strptime(s, "%Y-%m-%d").date().isoformat())
    args = parser.parse_args()
    now = datetime.now(UTC)
    day = args.day or now.date().isoformat()
    report = build_report(day, now)
    folder = Path("reports")
    folder.mkdir(exist_ok=True)
    (folder / f"daily_{day}.md").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
