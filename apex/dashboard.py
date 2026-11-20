"""One page of how the system is doing: python -m apex.dashboard

Writes reports/dashboard.html, a single static file with its styles, charts and script inline, so it opens from disk with no
network. Reads only: the paper runners' state, the paper scoring summaries hl_status reads, the estate shadow, the registry and
docs/ESTATE_LEDGER.md. The health line is hl_status.check() itself, so the two never disagree.
"""
from __future__ import annotations

import html
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pandas as pd

from . import runner_names as _runner_names
from . import hl_status
from .hl_status import BOOKS, XYZ_BOOKS, _age_h, _json

OUT = Path("reports/dashboard.html")
DOCS_LEDGER = Path("docs/ESTATE_LEDGER.md")
RUNNERS = _runner_names.PAPER_RUNNERS + ("testnet",)   # hl_status.check's order, from the one list (2026-11-20 review: four runners were missing)
CORE_WEEKS, CARRY_WEEKS = 12, 52       # hl_shadow: verdict_core/turbo/yield/floor judge at 12 weeks, verdict_carry (binance_carry) at 52
ESTATE_WEEKS = 26                      # estate_shadow: every rule's weeks_needed is 26
XYZ_DEFAULT_WEEKS = 26


def _xyz_weeks() -> Dict[str, int]:
    try:
        from .fund.xyz_shadow import WEEKS
        return dict(WEEKS)
    except Exception:                  # the dashboard must build even if that module cannot load
        return {}


def _due(start: Optional[str], weeks: int) -> Optional[str]:
    try:
        return str((pd.Timestamp(start) + pd.Timedelta(weeks=weeks)).date()) if start else None
    except ValueError:
        return None


def _curve(path: Path) -> List[Tuple[str, float]]:
    """A paper book's growth of 1 from its daily net returns."""
    try:
        d = pd.read_parquet(path)
    except Exception:
        return []
    if d.empty:
        return []
    r = d["net"] if "net" in d.columns else d.iloc[:, 0]
    eq = (1 + r.astype(float).fillna(0.0)).cumprod()
    return [(str(pd.Timestamp(i).date()), float(v)) for i, v in eq.items()]


# ------------------------------------------------------------------------------------------------ readers
def registry_counts() -> dict:
    from .registry import REGISTRY
    by = Counter(p.status for p in REGISTRY)
    names: Dict[str, List[str]] = {}
    for p in REGISTRY:
        names.setdefault(p.status, []).append(p.name)
    strategies = Counter(p.status for p in REGISTRY if p.kind == "strategy")
    return {"total": len(REGISTRY), "by_status": dict(by.most_common()), "strategies_by_status": dict(strategies.most_common()), "names": names}


def runner(d: Path) -> Optional[dict]:
    run = _json(d / "last_run.json")
    if not run:
        return None
    risk = _json(d / "risk.json")
    curve, last_fill = [], None
    try:
        with open(d / "journal.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("equity") is not None and rec.get("ran"):
                    curve.append((rec["ran"][:16].replace("T", " "), float(rec["equity"])))
                fills = [x for x in rec.get("fills") or [] if x.get("ok")]
                if fills or any(x.get("ok") for x in rec.get("spot_orders") or []):
                    last_fill = {"ran": rec.get("ran"), "coins": [x.get("coin") for x in fills] + (["spot HYPE"] if rec.get("spot_orders") else []), "cycle": rec.get("cycle")}
    except OSError:
        pass
    eqs = [v for _, v in curve]
    peak = max([float(risk.get("peak", 0) or 0)] + eqs) if (eqs or risk.get("peak")) else None
    last = eqs[-1] if eqs else None
    max_dd = 0.0
    hi = None
    for v in eqs:
        hi = v if hi is None else max(hi, v)
        max_dd = max(max_dd, 1 - v / hi if hi else 0.0)
    return {"name": d.name, "ran": run.get("ran"), "last_traded": run.get("last_traded") or run.get("ran"), "status": run.get("status"), "trigger": run.get("trigger"),
            "equity": last, "start_equity": eqs[0] if eqs else None, "peak": peak, "drawdown": (1 - last / peak) if last and peak else None, "max_dd": max_dd if eqs else None,
            "margin_use": run.get("margin_use"), "funding_paid": run.get("funding_paid"), "hedge_gap": run.get("hedge_gap"), "failed": run.get("failed", 0),
            "tripped": risk.get("tripped"), "halt": (d / "HALT").exists() or (d / "FLATTEN").exists(), "last_fill": last_fill, "curve": curve}


def runners(exec_dir: Path) -> Tuple[List[dict], List[str]]:
    seen = [m for m in RUNNERS if (Path(exec_dir) / m).is_dir()]
    seen += sorted(p.name for p in Path(exec_dir).glob("*") if p.is_dir() and p.name not in RUNNERS) if Path(exec_dir).exists() else []
    out, missing = [], []
    for m in seen:
        r = runner(Path(exec_dir) / m)
        (out.append(r) if r else missing.append(m))
    return out, missing


def books(shadow: Path) -> Tuple[List[dict], List[str]]:
    rows, missing = [], []
    s, xyz = _json(Path(shadow) / "summary.json"), _json(Path(shadow) / "xyz_summary.json")
    if not s:
        missing.append(f"{Path(shadow) / 'summary.json'}")
    if not xyz:
        missing.append(f"{Path(shadow) / 'xyz_summary.json'}")
    xw = _xyz_weeks()
    for group, src, names in (("core", s, BOOKS), ("builder", xyz, XYZ_BOOKS)):
        for b in names:
            x = src.get(b)
            if not isinstance(x, dict):
                continue
            weeks = (CARRY_WEEKS if "t" in x else CORE_WEEKS) if group == "core" else xw.get(b, XYZ_DEFAULT_WEEKS)
            rows.append({"name": b, "group": group, "verdict": x.get("verdict", "?"), "weeks": x.get("weeks", 0), "total_return": x.get("total_return"), "ann_return": x.get("ann_return"),
                         "max_dd": x.get("max_dd"), "worst_day": x.get("worst_day"), "start": src.get("start"), "verdict_weeks": weeks, "verdict_due": _due(src.get("start"), weeks),
                         "curve": _curve(Path(shadow) / f"{b}_daily.parquet")})
    return rows, missing


def estate(shadow: Path) -> dict:
    e = _json(Path(shadow).parent / "estate_shadow" / "summary.json")
    rules = []
    for k, v in (e.get("rules") or {}).items():
        rules.append({"name": k, "cluster": v.get("cluster"), "start": v.get("start"), "weeks": v.get("weeks", 0), "verdict": v.get("verdict", "error"), "closed": v.get("closed"),
                      "open": v.get("open"), "coins": v.get("coins"), "total_net": v.get("total_net"), "sharpe": v.get("sharpe"), "design": v.get("design", ""), "error": v.get("error"),
                      "verdict_due": _due(v.get("start"), ESTATE_WEEKS)})
    return {"ran": e.get("ran"), "last_bar": e.get("last_bar"), "rules": rules}


def ledger_clusters(path: Path = DOCS_LEDGER) -> List[dict]:
    """Each '### Cluster N' section of the estate ledger with its first bold sentence, which is where the verdict is written."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for m in re.finditer(r"^###\s+Clusters?\s+([\d, and]+?)\s*:\s*(.+?)$(.*?)(?=^##|\Z)", text, re.M | re.S):
        body = m.group(3)
        bold = re.search(r"\*\*(.+?)\*\*", body, re.S)
        verdict = re.sub(r"\s+", " ", bold.group(1) if bold else body.strip().split(". ")[0]).strip()
        title = re.sub(r"\s*\(`.*$", "", m.group(2)).strip()
        low = verdict.lower()
        tag = "fail" if re.search(r"\bfail|none pass|no rule pass|not\b", low) else ("pass" if re.search(r"\bpass|held|plateau", low) else "info")
        nums = [int(n) for n in re.findall(r"\d+", m.group(1))]
        out.append({"cluster": nums[0] if nums else 0, "clusters": m.group(1).strip(), "title": title, "verdict": verdict[:260], "tag": tag})
    return sorted(out, key=lambda r: -r["cluster"])


def ledger_tail(ledger: Path) -> Optional[dict]:
    p = Path(ledger) / "ledger.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    last = {}
    for line in reversed(lines):
        try:
            last = json.loads(line)
            break
        except ValueError:
            continue
    return {"entries": len(lines), "last": last.get("t"), "kind": last.get("kind"), "seq": last.get("seq")}


def collect(shadow: Path = hl_status.SHADOW, exec_dir: Path = hl_status.EXEC, tape: Path = hl_status.TAPE, ledger: Path = hl_status.LEDGER, docs: Path = DOCS_LEDGER,
            now: Optional[pd.Timestamp] = None, commit_gb: Optional[float] = None) -> dict:
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    missing: List[str] = []
    try:
        lines, bad = hl_status.check(now=now, shadow=shadow, exec_dir=exec_dir, tape=tape, commit_gb=commit_gb, ledger=ledger)
    except Exception as e:             # a broken check is itself a health problem, not a reason to show nothing
        lines, bad = [], [f"hl_status.check failed: {type(e).__name__}: {e}"]
    rn, rmiss = runners(exec_dir)
    missing += [f"runner {m}: no last_run.json" for m in rmiss]
    if not rn:
        missing.append(f"no runner state under {exec_dir}")
    bk, bmiss = books(shadow)
    missing += [f"paper scoring summary {m}" for m in bmiss]
    es = estate(shadow)
    if not es["rules"]:
        missing.append("estate shadow summary (state/fund/estate_shadow/summary.json)")
    cl = ledger_clusters(docs)
    if not cl:
        missing.append(f"cluster verdicts ({docs})")
    lt = ledger_tail(ledger)
    if lt is None:
        missing.append(f"forward ledger ({Path(ledger) / 'ledger.jsonl'})")
    s = _json(Path(shadow) / "summary.json")
    return {"now": now.isoformat(timespec="minutes"), "registry": registry_counts(), "runners": rn, "books": bk, "books_ran": s.get("ran"), "books_age_h": _age_h(s.get("ran"), now),
            "estate": es, "clusters": cl, "ledger": lt, "health": {"lines": lines, "bad": bad}, "missing": missing}


# ------------------------------------------------------------------------------------------------ rendering
E = html.escape


def _pct(v, signed=True, d=2) -> str:
    if v is None:
        return "&ndash;"
    return f"{float(v):+.{d}%}" if signed else f"{float(v):.{d}%}"


def _num(v, d=2, signed=False) -> str:
    if v is None:
        return "&ndash;"
    return f"{float(v):+,.{d}f}" if signed else f"{float(v):,.{d}f}"


def _ago(iso: Optional[str], now: str) -> str:
    h = _age_h(iso, pd.Timestamp(now)) if iso else None
    if h is None:
        return "&ndash;"
    return f"{h * 60:.0f} min ago" if h < 1 else (f"{h:.1f} h ago" if h < 48 else f"{h / 24:.1f} d ago")


def _verdict(v: str) -> str:
    cls = {"CANDIDATE": "ok", "FAILED": "bad", "COLLECTING": "wait"}.get(str(v), "muted")
    return f'<span class="pill {cls}">{E(str(v))}</span>'


def svg_line(points: Sequence[Tuple[str, float]], w: int = 560, h: int = 150, base: Optional[float] = None, spark: bool = False) -> str:
    """An inline line chart: no library, so the page works offline. base draws a dashed reference line (the starting equity)."""
    if not points:
        return '<div class="empty">no data yet</div>'
    ys = [p[1] for p in points] + ([base] if base is not None else [])
    lo, hi = min(ys), max(ys)
    if hi - lo < 1e-12:
        lo, hi = lo - 1, hi + 1
    pad_l, pad_r, pad_t, pad_b = (2, 2, 2, 2) if spark else (64, 10, 10, 22)
    iw, ih = w - pad_l - pad_r, h - pad_t - pad_b
    n = len(points)
    X = lambda i: pad_l + (iw * i / (n - 1) if n > 1 else iw / 2)
    Y = lambda v: pad_t + ih * (1 - (v - lo) / (hi - lo))
    path = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, (_, v) in enumerate(points))
    parts = [f'<svg viewBox="0 0 {w} {h}" class="{"spark" if spark else "chart"}" preserveAspectRatio="none" role="img" aria-label="equity curve">']
    if not spark:
        for v in (lo, (lo + hi) / 2, hi):
            parts.append(f'<line x1="{pad_l}" x2="{w - pad_r}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grid"/><text x="{pad_l - 6}" y="{Y(v) + 4:.1f}" class="ax" text-anchor="end">{v:,.2f}</text>')
        parts.append(f'<text x="{pad_l}" y="{h - 5}" class="ax">{E(points[0][0])}</text><text x="{w - pad_r}" y="{h - 5}" class="ax" text-anchor="end">{E(points[-1][0])}</text>')
    if base is not None:
        parts.append(f'<line x1="{pad_l}" x2="{w - pad_r}" y1="{Y(base):.1f}" y2="{Y(base):.1f}" class="base"/>')
    parts.append(f'<polyline points="{path}" class="line"/>')
    if not spark:
        for i, (lab, v) in enumerate(points):
            parts.append(f'<circle cx="{X(i):.1f}" cy="{Y(v):.1f}" r="3" class="dot"><title>{E(lab)}: {v:,.2f}</title></circle>')
    parts.append("</svg>")
    return "".join(parts)


CSS = """
:root{--bg:#f7f7f5;--card:#fff;--fg:#1d1d1f;--muted:#6b6b70;--line:#e3e3e0;--accent:#2563eb;--ok:#15803d;--okbg:#dcfce7;--bad:#b91c1c;--badbg:#fee2e2;--wait:#92400e;--waitbg:#fef3c7}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#111214;--card:#1a1b1e;--fg:#e8e8ea;--muted:#9a9aa2;--line:#2c2d31;--accent:#60a5fa;--ok:#4ade80;--okbg:#14321f;--bad:#f87171;--badbg:#3b1717;--wait:#fbbf24;--waitbg:#3a2c0b}}
:root[data-theme="dark"]{--bg:#111214;--card:#1a1b1e;--fg:#e8e8ea;--muted:#9a9aa2;--line:#2c2d31;--accent:#60a5fa;--ok:#4ade80;--okbg:#14321f;--bad:#f87171;--badbg:#3b1717;--wait:#fbbf24;--waitbg:#3a2c0b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:20px 16px 48px}h1{font-size:22px;margin:0 0 2px}h2{font-size:16px;margin:28px 0 10px}
.sub{color:var(--muted);font-size:13px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.health{display:flex;gap:10px;align-items:flex-start;margin-top:14px}.health.ok{border-color:var(--ok)}.health.bad{border-color:var(--bad)}
.health b{font-size:15px}.health ul{margin:6px 0 0;padding-left:18px}.dot-ok{color:var(--ok)}.dot-bad{color:var(--bad)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}.tile .n{font-size:26px;font-weight:600;font-variant-numeric:tabular-nums}.tile .l{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:12px}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:6px 12px;margin-top:8px}.kv div span{display:block;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.04em}.kv div b{font-variant-numeric:tabular-nums;font-weight:600}
svg.chart{width:100%;height:150px;display:block}svg.spark{width:110px;height:26px;display:block}
.line{fill:none;stroke:var(--accent);stroke-width:2;vector-effect:non-scaling-stroke}.dot{fill:var(--accent)}.grid{stroke:var(--line);stroke-width:1;vector-effect:non-scaling-stroke}
.base{stroke:var(--muted);stroke-dasharray:4 4;stroke-width:1;vector-effect:non-scaling-stroke}.ax{fill:var(--muted);font-size:10px}
.tw{overflow-x:auto;-webkit-overflow-scrolling:touch}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}th{color:var(--muted);font-weight:500;font-size:12px;cursor:pointer;user-select:none}
td.wrap{white-space:normal;min-width:260px}td.r,th.r{text-align:right}tr:last-child td{border-bottom:0}
.pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:11px;font-weight:600}.pill.ok{background:var(--okbg);color:var(--ok)}.pill.bad{background:var(--badbg);color:var(--bad)}.pill.wait{background:var(--waitbg);color:var(--wait)}.pill.muted{color:var(--muted);border:1px solid var(--line)}
.neg{color:var(--bad)}.pos{color:var(--ok)}.empty{color:var(--muted);font-size:12px;padding:20px 0;text-align:center}
details{margin-top:8px}summary{cursor:pointer;color:var(--muted)}pre{white-space:pre-wrap;font-size:12px;margin:8px 0 0}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}button{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:4px 10px;cursor:pointer}
"""

JS = """
(function(){var r=document.documentElement,b=document.getElementById('theme');var t;try{t=localStorage.getItem('apex-theme')}catch(e){}if(t)r.setAttribute('data-theme',t);
b.onclick=function(){var d=r.getAttribute('data-theme');var dark=d?d==='dark':matchMedia('(prefers-color-scheme: dark)').matches;var n=dark?'light':'dark';r.setAttribute('data-theme',n);try{localStorage.setItem('apex-theme',n)}catch(e){}};
document.querySelectorAll('table.sort').forEach(function(tb){tb.querySelectorAll('th').forEach(function(th,i){th.onclick=function(){var body=tb.tBodies[0],rows=[].slice.call(body.rows),asc=th.dataset.asc!=='1';th.dataset.asc=asc?'1':'0';
rows.sort(function(a,b){var x=a.cells[i].dataset.v||a.cells[i].textContent,y=b.cells[i].dataset.v||b.cells[i].textContent,nx=parseFloat(x),ny=parseFloat(y);var c=(!isNaN(nx)&&!isNaN(ny))?nx-ny:x.localeCompare(y);return asc?c:-c});rows.forEach(function(r){body.appendChild(r)})}})})})();
"""


def _sign(v) -> str:
    return "" if v is None else ("neg" if float(v) < 0 else "pos" if float(v) > 0 else "")


def render(d: dict) -> str:
    now = d["now"]
    h = d["health"]
    out = [f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
           f"<title>APEX Dashboard</title><style>{CSS}</style></head><body><main>"]
    out.append(f'<div class="top"><div><h1>APEX performance</h1><div class="sub">Built {E(now)} UTC from state on disk. Paper only; no figure here is real money.</div></div>'
               f'<button id="theme" type="button" aria-label="Toggle light or dark">Theme</button></div>')
    ok = not h["bad"]
    out.append(f'<div class="card health {"ok" if ok else "bad"}"><div><b class="{"dot-ok" if ok else "dot-bad"}">{"All healthy." if ok else f"Needs attention: {len(h["bad"])}"}</b>')
    if h["bad"]:
        out.append("<ul>" + "".join(f"<li>{E(x)}</li>" for x in h["bad"]) + "</ul>")
    lt = d.get("ledger")
    if lt:
        out.append(f'<div class="sub">Forward ledger: {lt["entries"]} entries, last {E(str(lt["last"]))} ({E(str(lt["kind"]))}).</div>')
    out.append(f'<details><summary>hl_status lines</summary><pre>{E(chr(10).join(h["lines"]))}</pre></details></div></div>')

    # registry
    reg = d["registry"]
    out.append(f'<h2>Estate by status <span class="sub">({reg["total"]} parts in apex/registry.py)</span></h2><div class="tiles">')
    for st, n in reg["by_status"].items():
        ns = reg["strategies_by_status"].get(st, 0)
        out.append(f'<div class="card tile"><div class="n">{n}</div><div class="l">{E(st)}</div><div class="sub">{ns} strategies</div></div>')
    out.append("</div><details><summary>Names by status</summary>")
    for st, names in reg["names"].items():
        out.append(f'<p><b>{E(st)}</b>: <span class="sub">{E(", ".join(names))}</span></p>')
    out.append("</details>")

    # runners
    out.append('<h2>Paper runners <span class="sub">(state/hl_core_exec)</span></h2><div class="grid2">')
    for r in d["runners"]:
        lf = r["last_fill"]
        fill = f'{_ago(lf["ran"], now)}: {E(", ".join(c for c in lf["coins"] if c)[:80])}' if lf else "none in journal"
        flags = (" <span class='pill bad'>tripped</span>" if r["tripped"] else "") + (" <span class='pill bad'>HALT</span>" if r["halt"] else "")
        out.append(f'<div class="card"><div class="top"><b>{E(r["name"])}{flags}</b><span class="sub">{E(str(r["status"]))} on {E(str(r["trigger"]))}, last traded {_ago(r["last_traded"], now)}</span></div>')
        out.append(svg_line(r["curve"], base=r["start_equity"]))
        out.append('<div class="kv">'
                   f'<div><span>Equity</span><b>{_num(r["equity"])}</b></div>'
                   f'<div><span>Peak</span><b>{_num(r["peak"])}</b></div>'
                   f'<div><span>Drawdown</span><b class="{"neg" if (r["drawdown"] or 0) > 0 else ""}">{_pct(r["drawdown"], signed=False)}</b></div>'
                   f'<div><span>Max DD (journal)</span><b>{_pct(r["max_dd"], signed=False)}</b></div>'
                   f'<div><span>Margin use</span><b>{_pct(r["margin_use"], signed=False, d=0) if r["margin_use"] is not None else "n/a"}</b></div>'
                   f'<div><span>Funding paid</span><b class="{_sign(r["funding_paid"])}">{_num(r["funding_paid"], signed=True) if r["funding_paid"] is not None else "n/a"}</b></div>'
                   f'<div><span>Hedge gap</span><b>{_pct(r["hedge_gap"]) if r["hedge_gap"] is not None else "&ndash;"}</b></div>'
                   f'<div><span>Cycles</span><b>{len(r["curve"])}</b></div>'
                   f'</div><div class="sub" style="margin-top:6px">Last fill {fill}</div></div>')
    if not d["runners"]:
        out.append('<div class="card empty">No runner has written last_run.json yet.</div>')
    out.append("</div>")

    # books
    age = d.get("books_age_h")
    out.append(f'<h2>Scored paper books <span class="sub">(state/fund/hl_shadow, scored {f"{age:.1f} h ago" if age is not None else "never"})</span></h2>')
    if d["books"]:
        out.append('<div class="card tw"><table class="sort"><thead><tr><th>Book</th><th>Group</th><th>Verdict</th><th class="r">Weeks</th><th class="r">Return</th><th class="r">Ann.</th><th class="r">Max DD</th><th class="r">Worst day</th><th>Curve</th><th>Verdict due</th></tr></thead><tbody>')
        for b in d["books"]:
            out.append(f'<tr><td>{E(b["name"])}</td><td>{E(b["group"])}</td><td>{_verdict(b["verdict"])}</td><td class="r">{b["weeks"]}/{b["verdict_weeks"]}</td>'
                       f'<td class="r {_sign(b["total_return"])}" data-v="{b["total_return"] or 0}">{_pct(b["total_return"])}</td>'
                       f'<td class="r" data-v="{b["ann_return"] or 0}">{_pct(b["ann_return"], d=1)}</td><td class="r" data-v="{b["max_dd"] or 0}">{_pct(b["max_dd"], signed=False)}</td>'
                       f'<td class="r" data-v="{b["worst_day"] or 0}">{_pct(b["worst_day"])}</td><td>{svg_line(b["curve"], w=110, h=26, base=1.0, spark=True) if b["curve"] else ""}</td>'
                       f'<td>{E(b["verdict_due"] or "")}</td></tr>')
        out.append("</tbody></table></div>")
    else:
        out.append('<div class="card empty">No paper scoring summary found.</div>')

    # estate
    es = d["estate"]
    out.append(f'<h2>Estate forward records <span class="sub">(state/fund/estate_shadow, run {_ago(es["ran"], now)}, last bar {E(str(es["last_bar"]))})</span></h2>')
    if es["rules"]:
        out.append('<div class="card tw"><table class="sort"><thead><tr><th>Rule</th><th class="r">Cluster</th><th>Verdict</th><th>Start</th><th class="r">Weeks</th><th class="r">Closed</th><th class="r">Net</th><th>Verdict due</th><th>Design</th></tr></thead><tbody>')
        for r in es["rules"]:
            net = _pct(r["total_net"]) if r["total_net"] is not None else "&ndash;"
            out.append(f'<tr><td><b>{E(r["name"])}</b></td><td class="r">{r["cluster"] or ""}</td><td>{_verdict(r["verdict"])}</td><td>{E(str(r["start"]))}</td><td class="r">{r["weeks"]}/{ESTATE_WEEKS}</td>'
                       f'<td class="r">{"" if r["closed"] is None else r["closed"]}</td><td class="r">{net}</td><td><b>{E(r["verdict_due"] or "")}</b></td><td class="wrap sub">{E(r["design"] or (r["error"] or ""))}</td></tr>')
        out.append("</tbody></table></div>")
    else:
        out.append('<div class="card empty">No estate shadow summary found.</div>')

    # clusters
    out.append(f'<h2>Cluster verdicts <span class="sub">(docs/ESTATE_LEDGER.md, {len(d["clusters"])} sections)</span></h2>')
    if d["clusters"]:
        out.append('<div class="card tw"><table class="sort"><thead><tr><th class="r">Cluster</th><th>Test</th><th>Verdict as written</th></tr></thead><tbody>')
        for c in d["clusters"]:
            cls = {"fail": "bad", "pass": "ok"}.get(c["tag"], "muted")
            out.append(f'<tr><td class="r" data-v="{c["cluster"]}"><span class="pill {cls}">{E(c["clusters"])}</span></td><td class="wrap">{E(c["title"])}</td><td class="wrap sub">{E(c["verdict"])}</td></tr>')
        out.append("</tbody></table></div>")
    else:
        out.append('<div class="card empty">No cluster sections found.</div>')

    if d["missing"]:
        out.append('<h2>Not found</h2><div class="card"><ul>' + "".join(f"<li>{E(m)}</li>" for m in d["missing"]) + "</ul></div>")
    out.append(f"</main><script>{JS}</script></body></html>")
    return "".join(out)


def build(out: Path = OUT, **kw) -> Tuple[Path, dict]:
    d = collect(**kw)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(render(d), encoding="utf-8")
    tmp.replace(out)
    return out, d


def main() -> int:
    p, d = build()
    print(f"wrote {p.resolve()}")
    print("All healthy." if not d["health"]["bad"] else f"Needs attention: {len(d['health']['bad'])} problems")
    for m in d["missing"]:
        print(" not found:", m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
