"""Self-contained HTML tear sheet (charts embedded as PNG)."""
from __future__ import annotations

import base64
import html
import io
import json
from typing import Dict, Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


def _png(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, bbox_inches="tight")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


def _fmt(v):
    if isinstance(v, float):
        if abs(v) < 10 and v != int(v):
            return f"{v:.3f}"
        return f"{v:,.2f}"
    if isinstance(v, dict):
        return html.escape(json.dumps(v, default=str))
    return html.escape(str(v))


def tear_sheet(title: str, equity: pd.Series, trades: pd.DataFrame, stats: Dict, extra: Optional[Dict] = None,
               path: str = "report.html") -> str:
    fig, ax = plt.subplots(2, 1, figsize=(11, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    ax[0].plot(equity.index, equity.values, lw=1.2, color="#1f6feb")
    ax[0].set_title("Equity")
    ax[0].grid(alpha=0.3)
    dd = 1 - equity / equity.cummax()
    ax[1].fill_between(dd.index, -dd.values * 100, 0, color="#d1242f", alpha=0.5)
    ax[1].set_title("Drawdown %")
    ax[1].grid(alpha=0.3)
    eq_png = _png(fig)

    imgs = [eq_png]
    if len(trades):
        fig, ax = plt.subplots(1, 2, figsize=(11, 3.4))
        ax[0].hist(trades["r_multiple"].clip(-3, 8), bins=40, color="#8250df")
        ax[0].set_title("R-multiple distribution")
        ax[1].scatter(trades["mae_r"], trades["mfe_r"], s=8, c=np.where(trades["pnl"] > 0, "#1a7f37", "#d1242f"))
        ax[1].set_xlabel("MAE (R)")
        ax[1].set_ylabel("MFE (R)")
        ax[1].set_title("Excursions")
        imgs.append(_png(fig))

    monthly = ""
    m = equity.resample("ME").last().pct_change().dropna()
    if len(m):
        tbl = pd.DataFrame({"year": m.index.year, "month": m.index.month, "r": m.values}).pivot(index="year", columns="month", values="r")
        rows = "".join("<tr><th>%d</th>%s</tr>" % (y, "".join(
            f"<td style='color:{'#1a7f37' if v > 0 else '#d1242f'}'>{v:+.1%}</td>" if pd.notna(v) else "<td></td>" for v in r))
            for y, r in tbl.iterrows())
        monthly = "<h2>Monthly returns</h2><table><tr><th></th>%s</tr>%s</table>" % (
            "".join(f"<th>{c}</th>" for c in tbl.columns), rows)

    def table(d):
        return "<table>" + "".join(f"<tr><th>{html.escape(str(k))}</th><td>{_fmt(v)}</td></tr>" for k, v in d.items()) + "</table>"

    breakdown = ""
    if len(trades):
        for col in ("strategy", "session", "regime", "exit_reason"):
            if col in trades and trades[col].nunique() > 1:
                g = trades.groupby(col).agg(n=("pnl", "size"), pnl=("pnl", "sum"), win=("pnl", lambda x: (x > 0).mean()),
                                            exp_r=("r_multiple", "mean"))
                breakdown += f"<h3>By {col}</h3>" + g.to_html(float_format=lambda x: f"{x:,.3f}")

    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>body{{font:14px system-ui,sans-serif;max-width:1150px;margin:24px auto;padding:0 16px;color:#1f2328;background:#fff}}
table{{border-collapse:collapse;margin:8px 0 18px}}th,td{{border:1px solid #d0d7de;padding:4px 8px;text-align:right}}
th{{background:#f6f8fa;text-align:left}}img{{max-width:100%}}.grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
@media(max-width:700px){{.grid{{grid-template-columns:1fr}}}}</style></head><body>
<h1>{html.escape(title)}</h1>
{''.join(f'<img src="data:image/png;base64,{i}">' for i in imgs)}
<div class="grid"><div><h2>Statistics</h2>{table(stats)}</div><div>{('<h2>Validation</h2>' + table(extra)) if extra else ''}</div></div>
{monthly}{breakdown}
</body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path
