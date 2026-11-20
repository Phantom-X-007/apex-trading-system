"""Cluster 274: market making on Hyperliquid's builder markets at their growth-mode fees (docs/HL_EDGE.md section 102, registered before
running).

python -m apex.xyz_mm          the recorded tape, development days then the locked third, as flow_mm reads it; writes reports/xyz_mm.json

Why here: flow_mm (section 97) quotes the crypto majors at the base maker fee, 1.5 bp, where resting orders have lost to adverse selection
every time they were measured. The builder markets (xyz: stocks, indices, metals, energy) in growth mode charge a tenth of a doubled fee:
about 0.3 bp to rest and 0.9 bp to cross (apex/hl_xyz.py's GROWTH_TAKER_BP, the maker side at the same ratio), they have few makers, and
their spreads are wider. Same simulator, same snapshot model, same variants (plain, gated, random control, skew) and the same bar as
section 97; only the markets and the fees differ.

Markets, fixed now: every xyz market in growth mode in data/hl/xyz/universe.json that the tape holds on at least 10 days. Fees: 0.3 bp
maker, 0.9 bp taker on each; also reported at the standard fees (3 bp, 9 bp), the stress of growth mode ending.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

from . import flow_mm as F

UNIVERSE = Path("data/hl/xyz/universe.json")
REPORT = Path("reports/xyz_mm.json")
GROWTH = (0.3, 0.9)
STANDARD = (3.0, 9.0)
MIN_DAYS = 10


def markets(root: Path = F.ROOT, universe: Path = UNIVERSE) -> List[str]:
    u = json.loads(Path(universe).read_text(encoding="utf-8"))
    growth = {m["name"] for m in u.get("xyz", []) if m.get("growthMode") == "enabled" and not m.get("isDelisted")}
    seen = {}
    for day in F.days_of(root):
        for p in F.hour_paths(root, "bbo", day)[:1]:
            try:
                coins = set(F.read_path(p)["coin"].astype(str))
            except Exception:
                continue
            for c in coins & growth:
                seen[c] = seen.get(c, 0) + 1
    return sorted(c for c, n in seen.items() if n >= MIN_DAYS)


def development_by_market(res) -> dict:
    """The gated book's P&L per market on the development days only (verdict's first two thirds): the locked third is not read here."""
    if not len(res):
        return {}
    s = res[res["scored"] & (res["variant"] == "gate")]
    days = sorted(s["day"].unique())
    cut = set(days[: max(1, int(len(days) * 2 / 3))])
    return s[s["day"].isin(cut)].groupby("coin")["pnl"].sum().round(2).to_dict()


def run() -> dict:
    coins = markets()
    out = {"markets": coins}
    for label, fee in (("growth", GROWTH), ("standard", STANDARD)):
        res = F.run(coins=coins, fees={c: fee for c in coins})
        out[label] = F.verdict(res)
        out[label]["by_market"] = development_by_market(res)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items()}, indent=1, default=str))
    return out


if __name__ == "__main__":
    run()
