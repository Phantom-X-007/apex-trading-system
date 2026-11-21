"""The track record pack: one printable page, and its figures as JSON, that an outside investor can check against the ledger themselves.

python -m apex.fund.track_record [folder] [--out state/app/track_record.html] [--online]

Every figure is computed by ledger_verify's own functions (replay, anchors, check_inputs, proven, stats, band, verdict, unproven, daily), in the
same order its own command line uses, so the page and the verifier run on the ledger folder can never disagree. Nothing here does its own sums
on the ledger beyond adding up what those functions return. No account address, key or token is read or written: the page is built from the
ledger folder alone, and any address-like string is scrubbed from the result before it is written.

Exit code: 0 when the ledger verifies, 1 when it does not (the pack is written either way and says so).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import math
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

from . import ledger_verify as lv

DEFAULT_FOLDER = Path("state/ledger")
DEFAULT_OUT = Path("state/app/track_record.html")
SHORT_DAYS = 90
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40,}")
_NUMBER_KINDS = ("does not recompute", "its targets are not what", "no record for")
VERDICT_MEANS = {
    "COLLECTING": "not enough proven time yet for the rule registered for this book to give a verdict",
    "FAILED": "the book broke the rule registered for it (drawdown, worst day, or return and Sharpe at the end of its period)",
    "CANDIDATE": "the book met the rule registered for it over its full period, on proven intervals only, and every check passed",
    "BLOCKED: the ledger does not verify": "the proven figures would meet the rule, but a check failed, so no pass is given",
    "UNPROVEN": "more than 5 % of the book's intervals are not covered in time by a verified time-stamp, so no pass can be read from it",
}


# ------------------------------------------------------------------------------------------------ the figures
def _scrub(o):
    """No address-like string leaves this module, whatever a problem message or registry text might carry."""
    if isinstance(o, str):
        return _ADDRESS.sub("[address removed]", o)
    if isinstance(o, dict):
        return {_scrub(k): _scrub(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_scrub(v) for v in o]
    return o


def _num(x: float) -> Optional[float]:
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else x


def _check(problems: List[str], run: bool = True) -> dict:
    if not run:
        return {"ok": None, "count": 0, "first": None}
    return {"ok": not problems, "count": len(problems), "first": problems[0] if problems else None}


def proven_daily(path: List[tuple], covered: List[Optional[float]]) -> List[List]:
    """Each UTC day's return over that day's proven intervals: ledger_verify.daily on the proven intervals chained, the same days and
    returns ledger_verify.stats scores (an interval counts on the day it ends)."""
    iv = lv.proven(path, covered)
    good = [(i, x) for i, x in enumerate(iv, start=1) if x[4]]
    if not good:
        return []
    eq, chained = 1.0, [(path[good[0][0] - 1][0], 1.0, None)]
    for _, x in good:
        eq *= 1 + x[1]
        chained.append((x[0], eq, None))
    ends = {x[0][:10] for _, x in good}
    return [[d, r] for d, r in lv.daily(chained) if d in ends]


def book_figures(name: str, spec: dict, path: List[tuple], a: dict, verifies: bool) -> dict:
    """One book, as ledger_verify.board computes it."""
    out = {"book": name, "kind": spec.get("kind"), "registered": spec.get("registered"), "rule": spec.get("rule", {}).get("text"),
           "band_source": spec.get("band", {}).get("source"), "band_annual": spec.get("band", {}).get("annual"), "band_vol": spec.get("band", {}).get("vol"),
           "audit_range": spec.get("audit_range")}
    if len(path) < 2:
        return {**out, "intervals": 0, "verdict": None, "note": "no intervals yet"}
    iv = lv.proven(path, a["covered"])
    good = [x for x in iv if x[4]]
    s = lv.stats(iv)                                         # unproven losses count in drawdown and worst day (HL_EDGE 95)
    lo, hi = lv.band(spec["band"], s["days"])
    n_bad, pnl_bad = lv.unproven(path, a["covered"])
    at_mid = sum(x[2].get("funding_at_mid", 0) for x in path[1:] if x[2])
    return {**out,
            "since": path[0][0],
            "intervals": len(iv),
            "days_in_ledger": sum(x[3] for x in iv),
            "proven_intervals": len(good),
            "proven_days": s["days"],
            "proven_pnl": sum(x[2] for x in good),
            "proven_return": s["total"],
            "proven_ann": _num(s["ann"]),
            "max_drawdown": s["max_dd"],
            "worst_day": s["worst_day"],
            "sharpe": s["sharpe"],
            "unproven_intervals": n_bad,
            "unproven_share": s.get("unproven_share", 0.0),
            "unproven_hours": sum(x[3] for x in iv if not x[4]) * 24,
            "unproven_pnl": pnl_bad,
            "equity_start": path[0][1],
            "equity_end_all_intervals": path[-1][1],
            "band_low": lo, "band_high": hi,
            "band_where": "below" if s["total"] < lo else ("above" if s["total"] > hi else "inside"),
            "verdict": lv.verdict(spec["rule"], s, verifies),
            "funding_at_mid": at_mid,
            "daily_proven": proven_daily(path, a["covered"])}


def build(folder: Path, online: bool = False) -> dict:
    """The whole pack's figures, from ledger_verify run on the folder exactly as its own command line runs."""
    folder = Path(folder)
    r = lv.replay(folder)
    a = lv.anchors(folder, r["hashes"], online)
    inputs = lv.check_inputs(folder, r["entries"])
    venue: List[str] = []
    if online and r["entries"]:
        venue = lv.check_funding(r["entries"]) + lv.check_prices(r["entries"], r["registry"]) + lv.check_accounts(r.get("sources") or {})
    stamp_bad = a["problems"] + lv.coverage_problems(a)
    bad = r["problems"] + stamp_bad + inputs + venue           # what ledger_verify.main counts: any one rules out a CANDIDATE
    verifies = not bad
    numbers = [p for p in r["problems"] if any(k in p for k in _NUMBER_KINDS)]
    chain = [p for p in r["problems"] if p not in numbers]
    entries, hashes = r["entries"], r["hashes"]
    in_time = sum(1 for c, e in zip(a["covered"], entries) if lv.in_time(c, e["t"]))
    reg = r.get("registry") or {}
    verifier = Path(lv.__file__).read_bytes()
    recorded = (entries[-1].get("code") or {}).get("apex/fund/ledger_verify.py") if entries else None
    rep = {
        "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "folder": folder.name,
        "online": online,
        "verifies": verifies,
        "first_problem": bad[0] if bad else None,
        "problem_count": len(bad),
        "checks": {"chain": _check(chain), "numbers": _check(numbers), "inputs": _check(inputs), "anchors": _check(stamp_bad),
                   "venue": _check(venue, online)},
        "ledger": {"lines": len(entries),
                   "first_time": entries[0]["t"] if entries else None, "first_hash": hashes[0] if hashes else None,
                   "last_time": entries[-1]["t"] if entries else None, "last_hash": hashes[-1] if hashes else None,
                   "last_seq": len(hashes) - 1 if hashes else None,
                   "code_changed_at": [e["seq"] for p, e in zip(entries, entries[1:]) if e.get("code") != p.get("code")]},
        "anchors": {"lines": len(hashes),
                    "covered": sum(c is not None for c in a["covered"]),
                    "in_time": in_time,
                    "read_not_verified": sum(c is None and p is not None for c, p in zip(a["covered"], a["parsed"])),
                    "signatures_unchecked": a.get("signatures_unchecked", 0),
                    "ots_pending": a.get("pending", 0),
                    "bitcoin_lines": len(a.get("bitcoin", {})),
                    "bitcoin_checked": online},
        "modelled": lv.MODELLED.strip(),
        "modelled_registry": reg.get("modelled", {}),
        "equity_per_book": reg.get("equity"),
        "verifier_sha256": hashlib.sha256(verifier).hexdigest(),
        "verifier_matches_ledger": (recorded == hashlib.sha256(verifier).hexdigest()) if recorded else None,
        "books": [book_figures(b, spec, r["paths"].get(b) or [], a, verifies) for b, spec in reg.get("books", {}).items()],
    }
    return _scrub(rep)


# ------------------------------------------------------------------------------------------------ the page
def _e(x) -> str:
    return html.escape(str(x), quote=True)


def _pct(x, signed: bool = True, d: int = 2) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "n/a"
    return f"{x * 100:+.{d}f} %" if signed else f"{x * 100:.{d}f} %"


def _usd(x) -> str:
    return "n/a" if x is None else f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def _day(t: Optional[str]) -> str:
    return "n/a" if not t else t.replace("T", " ").replace("Z", " UTC")


def equity_svg(daily: List[List], w: int = 260, h: int = 70) -> str:
    """The proven daily returns, compounded from 1, as a small line. Inline, no script."""
    if not daily:
        return '<span class="muted">no proven days yet</span>'
    eq, pts = 1.0, [1.0]
    for _, r in daily:
        eq *= 1 + r
        pts.append(eq)
    lo, hi = min(pts), max(pts)
    span = (hi - lo) or max(abs(hi) * 1e-3, 1e-9)
    pad = 6
    xy = [(pad + i * (w - 2 * pad) / (len(pts) - 1), pad + (hi - v) / span * (h - 2 * pad)) for i, v in enumerate(pts)]
    base = pad + (hi - 1.0) / span * (h - 2 * pad)
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    colour = "#1a5e2a" if pts[-1] >= 1 else "#8a1f1f"
    return (f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" '
            f'aria-label="proven equity, {len(daily)} days, {_e(_pct(pts[-1] - 1))}">'
            f'<line x1="{pad}" x2="{w - pad}" y1="{base:.1f}" y2="{base:.1f}" stroke="#999" stroke-dasharray="3 3" stroke-width="1"/>'
            f'<polyline points="{line}" fill="none" stroke="{colour}" stroke-width="1.6"/>'
            f'<circle cx="{xy[-1][0]:.1f}" cy="{xy[-1][1]:.1f}" r="2.2" fill="{colour}"/></svg>')


CSS = """
body{font:14px/1.5 Georgia,'Times New Roman',serif;color:#111;background:#fff;max-width:980px;margin:24px auto;padding:0 20px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:28px 0 8px;border-bottom:1px solid #bbb;padding-bottom:3px}
h3{font-size:15px;margin:16px 0 6px}p{margin:6px 0}
table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}th,td{border:1px solid #ccc;padding:4px 6px;text-align:left;vertical-align:top}
th{background:#f1f1f1}td.n{text-align:right;font-variant-numeric:tabular-nums}
code,.mono{font-family:Consolas,'Courier New',monospace;font-size:12px;word-break:break-all}
pre{background:#f6f6f6;border:1px solid #ddd;padding:8px;font-size:12px;white-space:pre-wrap;word-break:break-all}
.muted{color:#555}.bad{color:#8a1f1f;font-weight:bold}.ok{color:#1a5e2a;font-weight:bold}
.box{border:2px solid #8a1f1f;padding:8px 12px;margin:12px 0}.note{border-left:3px solid #888;padding-left:10px;margin:10px 0}
@media print{body{margin:0;max-width:none}h2{page-break-after:avoid}table{page-break-inside:auto}tr{page-break-inside:avoid}}
"""


def _check_row(label: str, what: str, c: dict) -> str:
    if c["ok"] is None:
        state = '<span class="muted">not run here (needs --online)</span>'
    elif c["ok"]:
        state = '<span class="ok">passes</span>'
    else:
        state = f'<span class="bad">fails</span> ({c["count"]} problem{"s" if c["count"] != 1 else ""}; first: {_e(c["first"])})'
    return f"<tr><td><b>{_e(label)}</b></td><td>{_e(what)}</td><td>{state}</td></tr>"


def render_html(rep: dict) -> str:
    led, anc, books = rep["ledger"], rep["anchors"], rep["books"]
    ok = rep["verifies"]
    out = [f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>Forward ledger track record</title><style>{CSS}</style></head><body>"]
    out.append("<h1>Forward ledger track record</h1>")
    out.append(f'<p class="muted">Built {_e(_day(rep["built"]))} from the ledger folder <code>{_e(rep["folder"])}</code>, '
               f'{"with" if rep["online"] else "without"} the online checks. Ledger from {_e(_day(led["first_time"]))} to {_e(_day(led["last_time"]))}, '
               f'{led["lines"]} lines.</p>')
    if not ok:
        out.append(f'<div class="box"><p class="bad">The ledger does not verify.</p><p>{rep["problem_count"]} problem(s) were found. The first: '
                   f'{_e(rep["first_problem"])}</p><p>While any check fails, no book can be given a passing verdict, and the figures below '
                   f'should not be relied on until the problem is explained.</p></div>')
    else:
        out.append('<p class="ok">Every check run for this page passes.</p>')

    # what this is
    out.append("<h2>What this is</h2>")
    out.append(f"<p>Each hour, a program writes one line to a ledger: what each registered paper book holds, in units, the market prices and "
               f"funding rates it was valued at, and the trades it made, priced through the order books read at that moment. Each line contains "
               f"the hash of the line before it, so no line can be changed, removed or inserted without breaking every later one. Each line's hash "
               f"is also sent to outside time-stamp services (DigiCert and Sectigo, RFC 3161) and to OpenTimestamps, which later writes it into a "
               f"Bitcoin block.</p>")
    start = f"${rep['equity_per_book']:,.0f}" if rep.get("equity_per_book") else "n/a"
    out.append(f"<p>The books and the rule each one is judged by were fixed in the ledger's first line, before any result was known. Each book "
               f"started with {_e(start)} of paper equity. "
               f"Every figure on this page was computed by <code>ledger_verify.py</code>, the same standalone file you can run yourself on the same folder.</p>")

    # results
    out.append("<h2>Results per book</h2>")
    out.append("<p>Return, Sharpe and proven days are from proven intervals only (see the next section). An unproven interval's loss still counts in the "
               "maximum drawdown and the worst day, and its gain counts nowhere; a book with more than 5 % of its intervals unproven is given the verdict UNPROVEN.</p>")
    rows = []
    for b in books:
        if not b.get("intervals"):
            rows.append(f"<tr><td><b>{_e(b['book'])}</b></td><td colspan=\"9\">registered {_e(b['registered'])}: no intervals yet</td></tr>")
            continue
        rows.append("<tr>" + "".join([
            f"<td><b>{_e(b['book'])}</b><div class=\"muted\">registered {_e(b['registered'])}</div></td>",
            f"<td class=\"n\">{b['days_in_ledger']:.1f}</td>",
            f"<td class=\"n\">{b['proven_days']:.1f}</td>",
            f"<td class=\"n\">{_e(_pct(b['proven_return']))}<div class=\"muted\">{_e(_usd(b['proven_pnl']))}</div></td>",
            f"<td class=\"n\">{_e(_pct(b['max_drawdown'], False))}</td>",
            f"<td class=\"n\">{_e(_pct(b['worst_day']))}</td>",
            f"<td class=\"n\">{b['sharpe']:.2f}</td>",
            f"<td class=\"n\">{b['unproven_hours']:.0f} h<div class=\"muted\">{_e(_usd(b['unproven_pnl']))}, losses in drawdown only</div></td>",
            f"<td>{_e(b['verdict'])}</td>",
            f"<td>{equity_svg(b['daily_proven'])}</td>"]) + "</tr>")
    out.append("<table><thead><tr><th>Book</th><th>Days in ledger</th><th>Proven days</th><th>Proven return</th><th>Max drawdown</th><th>Worst day</th>"
               "<th>Sharpe</th><th>Unproven</th><th>Verdict</th><th>Proven equity, daily</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
    out.append('<p class="muted">Sharpe is the mean of the proven daily returns over their standard deviation, times the square root of 365. '
               'The line chart compounds the proven daily returns from 1; the dashed line is the starting level.</p>')
    for b in books:
        if not b.get("intervals"):
            continue
        out.append(f"<h3>{_e(b['book'])}</h3>")
        al = b.get("audit_range")
        out.append("<ul>"
                   f"<li>Registered rule: {_e(b['rule'])}. Verdict now (return and Sharpe on proven intervals, drawdown and worst day with unproven losses): <b>{_e(b['verdict'])}</b>.</li>"
                   f"<li>In this ledger since {_e(_day(b['since']))}: {b['intervals']} intervals, {b['proven_intervals']} proven, "
                   f"{b['unproven_intervals']} not proven ({b['unproven_hours']:.0f} hours, {_e(_usd(b['unproven_pnl']))}; losses counted in drawdown and worst day, gains left out).</li>"
                   f"<li>Backtest band: the backtest gave {_e(_pct(b['band_annual'], False, 1))} a year at {_e(_pct(b['band_vol'], False, 1))} volatility "
                   f"({_e(b['band_source'])}). If that were the truth, {b['proven_days']:.1f} proven days would land between "
                   f"{_e(_pct(b['band_low']))} and {_e(_pct(b['band_high']))} nine times in ten. The proven return, {_e(_pct(b['proven_return']))}, is "
                   f"<b>{_e(b['band_where'])}</b> that range.</li>"
                   + (f"<li>An outside audit's planning range for this book: {_e(_pct(al[0], False, 0))} to {_e(_pct(al[1], False, 0))} a year.</li>" if al else "")
                   + f"<li>Equity over all intervals, proven or not: ${b['equity_end_all_intervals']:,.2f} from ${b['equity_start']:,.0f}. "
                     f"This includes the unproven intervals and is shown only for completeness.</li>"
                   + (f"<li>{b['funding_at_mid']} funding settlements had no public hourly candle and were priced at the line's mid price.</li>" if b.get("funding_at_mid") else "")
                   + "</ul>")
    seen = sorted({b["verdict"] for b in books if b.get("verdict")})
    if seen:
        out.append("<p>What the verdicts mean:</p><ul>" + "".join(f"<li><b>{_e(v)}</b>: {_e(VERDICT_MEANS.get(v, ''))}</li>" for v in seen) + "</ul>")

    # proven
    out.append("<h2>What \"proven\" means</h2>")
    out.append(f"<p>A book earns over the interval between two lines: the first line fixes its positions, the second closes the interval at that "
               f"hour's prices. An interval is <b>proven</b> only when both lines were time-stamped by an outside service, and the time-stamp was "
               f"verified, within {lv.LATE_S // 60} minutes after the time the line claims (and not more than {lv.EARLY_S // 60} minutes before it). "
               f"That shows the positions were written down before the result was known, and the closing prices were not written later.</p>")
    out.append(f"<p>Anything else is unproven, for example an hour the program did not run, or a line whose time-stamp could not be obtained or "
               f"verified. Unproven intervals could in principle have been written with hindsight, so they are left out of every figure above, "
               f"whether they made or lost money.</p>")
    out.append("<table><tbody>"
               f"<tr><td>Lines in the ledger</td><td class=\"n\">{anc['lines']}</td></tr>"
               f"<tr><td>Lines covered by a verified outside time-stamp</td><td class=\"n\">{anc['covered']}</td></tr>"
               f"<tr><td>Lines covered in time (counts toward proven intervals)</td><td class=\"n\">{anc['in_time']}</td></tr>"
               f"<tr><td>Lines with a time read but not verified (not counted)</td><td class=\"n\">{anc['read_not_verified']}</td></tr>"
               f"<tr><td>OpenTimestamps proofs still waiting for a Bitcoin block</td><td class=\"n\">{anc['ots_pending']}</td></tr>"
               f"<tr><td>Lines with a Bitcoin proof</td><td class=\"n\">{anc['bitcoin_lines']}{'' if anc['bitcoin_checked'] else ' (blocks not checked: offline build)'}</td></tr>"
               "</tbody></table>")

    # modelled
    out.append("<h2>What is modelled</h2>")
    out.append("<p>Prices, order books and funding rates are the venue's (Hyperliquid's) real public data at the time. Two cash flows are modelled, "
               "not taken from an account:</p>")
    out.append(f"<pre>{_e(rep['modelled'])}</pre>")
    mr = rep.get("modelled_registry") or {}
    if mr:
        out.append("<p>As registered in the ledger's first line:</p><ul>" + "".join(f"<li><b>{_e(k)}</b>: {_e(v)}</li>" for k, v in mr.items()) + "</ul>")
    out.append("<p>Trading costs are the venue's taker fees plus the price walked through the order book read at the time of each trade.</p>")

    # verify
    out.append("<h2>How to verify it yourself</h2>")
    out.append("<ol>"
               "<li>Get a copy of the whole ledger folder (<code>ledger.jsonl</code>, <code>anchors/</code>, <code>inputs/</code>) and the file "
               "<code>ledger_verify.py</code>. It needs Python 3 and nothing else from this system: only the standard library, plus "
               "<code>openssl</code> on the path to check the time-stamp signatures.</li>"
               f"<li>Check the verifier file is the one the ledger records: its SHA-256 should be <code class=\"mono\">{_e(rep['verifier_sha256'])}</code>"
               + ("" if rep.get("verifier_matches_ledger") is None else
                  (" (the ledger's newest line records the same hash)." if rep["verifier_matches_ledger"] else
                   " (the ledger's newest line records a different hash for it: compare the two versions before relying on either).")) + "</li>"
               "<li>Run <code>python ledger_verify.py &lt;folder&gt; --online</code>. It replays every line, recomputes every number, checks every "
               "archived input and time-stamp, checks the Bitcoin blocks, and checks the funding and prices against Hyperliquid's public history. "
               "It prints PASS or FAIL and the same per-book figures as this page.</li>"
               "<li>Compare the first and last lines with the hashes below. Keep the last hash: any ledger shown to you later must contain this line "
               "with this hash, or it has been rewritten.</li></ol>")
    out.append("<table><tbody>"
               f"<tr><td>First line (0)</td><td>{_e(_day(led['first_time']))}</td><td><code class=\"mono\">{_e(led['first_hash'])}</code></td></tr>"
               f"<tr><td>Last line ({_e(led['last_seq'])})</td><td>{_e(_day(led['last_time']))}</td><td><code class=\"mono\">{_e(led['last_hash'])}</code></td></tr>"
               "</tbody></table>")
    ch = rep["checks"]
    out.append("<p>The checks, as run for this page:</p><table><thead><tr><th>Check</th><th>What it covers</th><th>Result</th></tr></thead><tbody>"
               + _check_row("Chain", "each line names the hash of the one before it, in order, with rising times", ch["chain"])
               + _check_row("Numbers", "every position, fill, funding and borrow figure and equity, recomputed from the prices and books in the line", ch["numbers"])
               + _check_row("Inputs", "every archived input file a line names, present and with the hash recorded", ch["inputs"])
               + _check_row("Time-stamps", "every RFC 3161 and OpenTimestamps proof, for its own line, with verified signatures", ch["anchors"])
               + _check_row("Venue data", "funding rates, settlement prices and traded prices against Hyperliquid's public history", ch["venue"])
               + "</tbody></table>")
    if led["code_changed_at"]:
        out.append(f"<p>The program that sets the books' targets changed at lines {_e(', '.join(map(str, led['code_changed_at'])))}. "
                   f"Each line records the hash of each of its source files, so which files changed can be seen in the ledger itself.</p>")

    # limits
    out.append("<h2>Limits</h2><ul>")
    out.append("<li>These are paper books: positions computed at real market prices, with modelled costs. No client money, and no money of any "
               "kind, was traded in them. Real trading would differ in fills, timing and costs.</li>")
    out.append("<li>Past results do not predict future results. A strategy that met its rule over this period can lose money afterwards.</li>")
    short = [b for b in books if b.get("intervals") is not None and (b.get("proven_days") or 0) < SHORT_DAYS]
    if short:
        out.append("<li>This is a short history: " + "; ".join(f"{_e(b['book'])} has {b.get('proven_days') or 0:.1f} proven days" for b in short)
                   + f". Under {SHORT_DAYS} days says little about how a strategy behaves over a full year, and a figure such as the Sharpe ratio "
                     "is very uncertain over so few days.</li>")
    out.append("<li>The backtest bands come from the system's own backtests, on dates already seen when they were made. They are a reference for "
               "whether the forward record looks like the backtest, not an expectation of return.</li>")
    out.append("<li>Funding and borrow are modelled as described above, not read from an account.</li>")
    if not rep["online"]:
        out.append("<li>This page was built without the online checks: the Bitcoin blocks and the venue's public data were not checked here. "
                   "Run the verifier with <code>--online</code> to check them.</li>")
    out.append("</ul>")

    # appendix
    days = sorted({d for b in books for d, _ in (b.get("daily_proven") or [])})
    if days:
        names = [b["book"] for b in books if b.get("daily_proven")]
        by = {b["book"]: dict((d, r) for d, r in b["daily_proven"]) for b in books if b.get("daily_proven")}
        out.append("<h2>Appendix: proven daily returns</h2><p class=\"muted\">Each UTC day's return over that day's proven intervals. "
                   "A blank means no proven interval ended that day.</p>")
        out.append("<table><thead><tr><th>Day</th>" + "".join(f"<th>{_e(n)}</th>" for n in names) + "</tr></thead><tbody>"
                   + "".join(f"<tr><td>{_e(d)}</td>" + "".join(f"<td class=\"n\">{_e(_pct(by[n][d], True, 3)) if d in by[n] else ''}</td>" for n in names) + "</tr>" for d in days)
                   + "</tbody></table>")
    out.append("</body></html>")
    return _ADDRESS.sub("[address removed]", "\n".join(out))


# ------------------------------------------------------------------------------------------------ command line
def _jsonable(o):
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    return o


def write(rep: dict, out: Path) -> Dict[str, Path]:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    js = out.with_suffix(".json")
    for p, body in ((out, render_html(rep)), (js, json.dumps(_jsonable(rep), indent=1, sort_keys=True, allow_nan=False))):
        tmp = p.with_name(p.name + ".part")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(p)
    return {"html": out, "json": js}


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Writes the track record pack: one printable HTML page and its figures as JSON, from the ledger folder.")
    p.add_argument("folder", nargs="?", default=str(DEFAULT_FOLDER))
    p.add_argument("--out", default=str(DEFAULT_OUT), help="the HTML file; the JSON is written beside it")
    p.add_argument("--online", action="store_true", help="also check the Bitcoin blocks and the venue's public funding and prices")
    x = p.parse_args(argv)
    rep = build(Path(x.folder), x.online)
    files = write(rep, Path(x.out))
    print(f"Track record pack: {files['html']} and {files['json']}")
    print(f"Ledger {rep['folder']}: {rep['ledger']['lines']} lines, " + ("verifies" if rep["verifies"] else f"DOES NOT VERIFY: {rep['first_problem']}"))
    for b in rep["books"]:
        if b.get("intervals"):
            print(f"  {b['book']}: {b['proven_days']:.1f} proven days, {_pct(b['proven_return'])}, verdict {b['verdict']}")
        else:
            print(f"  {b['book']}: no intervals yet")
    return 0 if rep["verifies"] else 1


if __name__ == "__main__":
    sys.exit(main())
