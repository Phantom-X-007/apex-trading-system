"""Track D production re-score runner: HL vs Binance USDⓈ-M funding arb and carry legs.

Read-only public data from hosts reachable from the PC (api.hyperliquid.xyz, data.binance.vision).
Bybit is read only through HL ``predictedFundings`` (live snapshot); OKX is not read at all.
Writes reports/production/D_funding.json (gitignored). Usage:

    python scripts/production_rescore_funding.py [--min-oi-musd 5]

Selection is out of sample: coins are chosen on September 2026 (in-sample month) and scored on
October 2026; the rule itself is fixed in apex/strategies/production_rescore/funding.py.
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apex.strategies.production_rescore.funding import (  # noqa: E402
    Costs,
    _post,
    apr_from_bp,
    fetch_binance_funding_month,
    fetch_hl_funding,
    hl_to_binance,
    persistence_strategy,
    window_spreads,
)

MONTHS = ("2026-09", "2026-10")
# Per-crossing costs (one fill on each venue), bp. Taker tiers from fill_model.FEE_TIERS; the maker
# mix assumes 70 % of legs fill passively (the rest cross as taker), which is an assumption to be
# measured by the server collector, not a measurement.
COSTS = {
    "base_taker": Costs(crossing_bp=4.5 + 4.5, basis_allow_bp=4.0),
    "prod_taker_T1": Costs(crossing_bp=3.4 + 4.5, basis_allow_bp=4.0),
    "prod_maker70_T1": Costs(crossing_bp=0.7 * (1.02 + 1.8) + 0.3 * (3.4 + 4.5), basis_allow_bp=4.0),
}
CARRY_COSTS = {  # spot leg + perp leg, entry and exit once over the month, bp of notional
    "binance_spot+binance_perp_taker": 2 * (7.5 + 4.5),
    "binance_spot+binance_perp_maker": 2 * (6.75 + 1.8),
    "binance_spot+hl_perp_taker_T1": 2 * (7.5 + 3.4),
    "hl_spot+hl_perp_taker_T1": 2 * (5.1 + 3.4),
}


def month_bounds(m: str) -> tuple[int, int]:
    y, mo = map(int, m.split("-"))
    a = dt.datetime(y, mo, 1, tzinfo=dt.timezone.utc)
    b = a + dt.timedelta(days=calendar.monthrange(y, mo)[1])
    return int(a.timestamp() * 1000), int(b.timestamp() * 1000)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-oi-musd", type=float, default=5.0)
    ap.add_argument("--out", default=os.path.join("reports", "production", "D_funding.json"))
    a = ap.parse_args(argv)
    meta, ctxs = _post({"type": "metaAndAssetCtxs"})
    uni = []
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        oi_usd = float(ctx["openInterest"]) * float(ctx["markPx"])
        if oi_usd >= a.min_oi_musd * 1e6:
            uni.append((asset["name"], oi_usd))
    snap_raw = _post({"type": "predictedFundings"})
    snap = {}
    for coin, venues in snap_raw:
        d = {}
        for vname, v in venues:
            if v:
                # per-hour rate so venues with 1 h / 4 h / 8 h intervals compare directly
                d[vname] = float(v["fundingRate"]) / float(v.get("fundingIntervalHours") or 1)
        snap[coin] = d
    res = {"generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "months": MONTHS,
           "universe_min_oi_musd": a.min_oi_musd, "costs_bp": {k: vars(v) | {"round_trip_bp": v.round_trip_bp} for k, v in COSTS.items()},
           "coins": {}, "snapshot_per_hour": {}}
    for coin, oi in uni:
        sym = hl_to_binance(coin)
        entry = {"oi_usd": oi, "binance": sym, "months": {}}
        for m in MONTHS:
            s, e = month_bounds(m)
            bn = fetch_binance_funding_month(sym, m)
            if not bn:
                entry["months"][m] = None
                continue
            hl = fetch_hl_funding(coin, s - 4 * 86_400_000, e)  # 4 days of warm-up for the 72 h signal
            ends, spr = window_spreads(hl, bn)
            mm = {"bn_windows": len(bn), "bn_interval_h": sorted({x[2] for x in bn}),
                  "hl_apr": float(np.sum([r for t, r in hl if s <= t < e]) * 365 * 86_400_000 / (e - s)),
                  "bn_apr": float(np.sum([r for _t, r, _i in bn]) * 365 * 86_400_000 / (e - s)),
                  "mean_window_spread_bp": float(np.mean(spr)) if len(spr) else None, "strategies": {}}
            for name, c in COSTS.items():
                r = persistence_strategy(ends, spr, c)
                r["apr"] = apr_from_bp(r["pnl_bp"], r["days"])
                mm["strategies"][name] = r
            mm["carry_apr"] = {k: (mm["bn_apr"] if k.endswith(("binance_perp_taker", "binance_perp_maker")) else mm["hl_apr"])
                               - cost / 1e4 * 12 for k, cost in CARRY_COSTS.items()}  # one round trip per month
            entry["months"][m] = mm
        res["coins"][coin] = entry
        if coin in snap:
            res["snapshot_per_hour"][coin] = snap[coin]
        print(f"{coin}: {sym}", file=sys.stderr, flush=True)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
