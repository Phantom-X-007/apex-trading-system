"""Cluster 282, `cap_switch`: Binance shortening a perp's funding interval is a public alarm that one side is crowded past what funding can
price. Fade the crowded side. (docs/HL_EDGE.md section 111, registered 2026-11-20 before any of its data was downloaded.)

The owner, 2026-11-20: combine systems and look past single signals. Since 2025-05-02 Binance moves a USD-M perp from 8 h (or 4 h) settlement to
hourly when a settlement hits the funding cap or floor (announcement linked in apex/venue_profiles.py). The switch is published in the funding
record itself, so it is known at the settlement it happens. Earlier interval cuts were by announcement for the same reason.

    python -m apex.cap_switch download     monthly fundingRate files from data.binance.vision for every symbol in data/universe (public, no key)
    python -m apex.cap_switch run          development (events before 2025-07-01); writes reports/cap_switch.json
    python -m apex.cap_switch run --open-holdout   the locked period, once

RULE (fixed before any data):
  event      symbol s, settlement t whose gap from the previous settlement is shorter than the gap before that one, both measured in whole hours
             (8 -> 4, 8 -> 1, 4 -> 1). One event per symbol per 7 days. The crowded side = the sign of the last funding rate at or before t.
  entry      the first daily close after t (data/universe, the daily bars every earlier cluster used): short the crowded side.
  hold       3 days (the judged horizon); 1 and 7 days are reported, not judged.
  net        -sign(rate) x return, plus the funding the position would have collected (sum of daily funding over the hold, signed), less 13 bp
             round trip.
  control    the same symbol on days with the same funding sign and no event within 7 days, same hold and costs: the mean over every such day.
  verdict    development: mean net > 0, t >= 2 over events, and above the control's mean. Holdout opened once, judged the same way.
Trial count +1.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

UNIVERSE = Path("data/universe")
OUT = Path("data/funding_raw")
REPORT = Path("reports/cap_switch.json")
OPENED = Path("reports/cap_switch_holdouts_opened.txt")
URL = "https://data.binance.vision/data/futures/um/monthly/fundingRate/{s}/{s}-fundingRate-{m}.zip"
FIRST_MONTH = "2023-01"
SPLIT = pd.Timestamp("2025-07-01")
HOLD, REPORTED = 3, (1, 3, 7)
COST = 0.0013
COOLDOWN = pd.Timedelta(days=7)


def _months(first: str = FIRST_MONTH, last: Optional[str] = None) -> List[str]:
    end = pd.Timestamp(last) if last else (pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.offsets.MonthBegin(1))
    return [p.strftime("%Y-%m") for p in pd.period_range(first, end, freq="M")]


def parse_csv(raw: bytes) -> pd.DataFrame:
    """A fundingRate CSV (with or without a header) -> rows of settlement time and rate, sorted."""
    df = pd.read_csv(io.BytesIO(raw), header=None)
    if not str(df.iloc[0, 0]).strip().lstrip("-").isdigit():           # a header row
        df = df.iloc[1:]
    t = pd.to_datetime(pd.to_numeric(df.iloc[:, 0]), unit="ms")
    rate = pd.to_numeric(df.iloc[:, -1])
    return pd.DataFrame({"t": t, "rate": rate}).sort_values("t").reset_index(drop=True)


def download(symbols: List[str], get=None, out: Path = OUT, workers: int = 8) -> dict:
    """One parquet per symbol of every settlement since FIRST_MONTH. A month the archive does not have (before listing) is skipped."""
    import requests
    get = get or (lambda u: requests.get(u, timeout=60))
    out.mkdir(parents=True, exist_ok=True)

    errors: Dict[str, str] = {}

    def fetch(u: str):
        """Three tries with a pause; a connection reset from the archive (2026-11-20, 08:05) must not end the whole download."""
        import time
        last = None
        for k in range(3):
            try:
                return get(u)
            except Exception as e:                                  # requests raises several types; the month is skipped, named
                last = e
                time.sleep(2 * (k + 1))
        errors[u] = f"{type(last).__name__}: {str(last)[:120]}"
        return None

    def one(s: str) -> int:
        parts = []
        for m in _months():
            r = fetch(URL.format(s=s, m=m))
            code = getattr(r, "status_code", 404) if r is not None else None
            if code == 404:
                continue                                             # not listed that month
            if code != 200:
                if r is not None:
                    errors[URL.format(s=s, m=m)] = f"HTTP {code}"    # a 429 or 5xx is a failed month, named, not a month without the coin
                continue
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                parts.append(parse_csv(z.read(z.namelist()[0])))
        if parts:
            pd.concat(parts).drop_duplicates("t").sort_values("t").to_parquet(out / f"{s}.parquet", index=False)
        return sum(len(p) for p in parts)

    with ThreadPoolExecutor(workers) as ex:
        rows = dict(zip(symbols, ex.map(one, symbols)))
    return {"symbols": len(symbols), "with_data": sum(1 for v in rows.values() if v), "rows": sum(rows.values()),
            **({"failed_months": len(errors), "first_failures": dict(list(errors.items())[:5])} if errors else {})}


def events(f: pd.DataFrame) -> pd.DataFrame:
    """Settlements where the interval shortened, one per COOLDOWN, with the crowded side's sign."""
    f = f.sort_values("t").reset_index(drop=True)
    gap = f["t"].diff().dt.total_seconds().div(3600).round()
    prev = gap.shift(1)
    # Only real interval steps count: from 8 h or 4 h to 4 h or 1 h. A missing month leaves one long gap followed by the normal one, which
    # read as "shortened from 1208 h to 8 h" before 2026-11-20 (found in review before any result was read; the 08:05 run saw no data).
    hit = (gap < prev) & prev.isin([4.0, 8.0]) & gap.isin([1.0, 4.0])
    out, last = [], None
    for i in np.flatnonzero(hit.to_numpy()):
        t = f["t"].iat[i]
        if last is not None and t - last < COOLDOWN:
            continue
        side = float(np.sign(f["rate"].iat[i - 1] if i > 0 else f["rate"].iat[i]))
        if side == 0:
            continue
        out.append({"t": t, "side": side, "from_h": prev.iat[i], "to_h": gap.iat[i]})
        last = t
    return pd.DataFrame(out, columns=["t", "side", "from_h", "to_h"])


def trade(daily: pd.DataFrame, entry_day: pd.Timestamp, side: float, hold: int) -> Optional[float]:
    """Net return of shorting the crowded side from the close of entry_day for `hold` days, funding collected, cost paid."""
    idx = daily.index
    if entry_day not in idx:
        return None
    i = idx.get_loc(entry_day)
    if i + hold >= len(idx):
        return None
    c0, c1 = daily["close"].iat[i], daily["close"].iat[i + hold]
    if not (c0 > 0 and c1 > 0):
        return None
    fund = daily["funding"].iloc[i + 1:i + hold + 1].fillna(0.0).sum()
    return float(-side * (c1 / c0 - 1) + side * fund - COST)


def measure(raw: Dict[str, pd.DataFrame], bars: Dict[str, pd.DataFrame], holdout: bool = False) -> dict:
    rows, ctrl = [], []
    for s, f in raw.items():
        d = bars.get(s)
        if d is None or f.empty:
            continue
        ev = events(f)
        ev = ev[(ev["t"] >= SPLIT) if holdout else (ev["t"] < SPLIT)]
        ev_days = set()
        for _, e in ev.iterrows():
            day = d.index[d.index > e["t"]]
            if not len(day):
                continue
            ev_days.add(day[0])
            rows.append({"s": s, "t": str(e["t"]), "side": e["side"], "from_h": e["from_h"], "to_h": e["to_h"],
                         **{f"net_{h}d": trade(d, day[0], e["side"], h) for h in REPORTED}})
        period = d[(d.index >= SPLIT) if holdout else (d.index < SPLIT)]
        near = set()
        for x in ev_days:
            near.update(pd.date_range(x - COOLDOWN, x + COOLDOWN, freq="D"))
        for day, r in period.iterrows():
            if day in near or not r["funding"] or math.isnan(r["funding"]):
                continue
            v = trade(d, day, float(np.sign(r["funding"])), HOLD)
            if v is not None:
                ctrl.append(v)
    ev = pd.DataFrame(rows)
    judged = ev[f"net_{HOLD}d"].dropna() if len(ev) else pd.Series(dtype=float)
    n = len(judged)
    t = float(judged.mean() / judged.std(ddof=1) * math.sqrt(n)) if n > 2 and judged.std(ddof=1) > 0 else 0.0
    c = float(np.mean(ctrl)) if ctrl else float("nan")
    out = {"period": "holdout" if holdout else "development", "events": n,
           **{f"mean_{h}d": (float(ev[f"net_{h}d"].dropna().mean()) if len(ev) else None) for h in REPORTED},
           "t_3d": round(t, 2), "control_mean_3d": c, "control_days": len(ctrl),
           "by_switch": (ev.groupby(["from_h", "to_h"])[f"net_{HOLD}d"].agg(["count", "mean"]).reset_index().to_dict("records") if len(ev) else [])}
    out["verdict"] = "PASS" if (n > 2 and out[f"mean_{HOLD}d"] > 0 and t >= 2 and out[f"mean_{HOLD}d"] > c) else "FAIL"
    return out


def _load_bars(s: str) -> Optional[pd.DataFrame]:
    p = UNIVERSE / f"{s}.parquet"
    if not p.exists():
        return None
    d = pd.read_parquet(p)
    d.index = pd.to_datetime(d.index)
    return d.sort_index()


def run_study(raw: Dict[str, pd.DataFrame], bars: Dict[str, pd.DataFrame], open_holdout: bool = False, opened: Path = OPENED) -> dict:
    """Development always; the holdout only after a development PASS, once, with the opening written before it is read (HL_EDGE 111:
    "Holdout opened once, judged the same way"). Audit 2026-11-21 (S12): `--open-holdout` used to read the holdout whatever development
    said, and recorded nothing. Stricter only: development is unchanged."""
    res = measure(raw, bars, holdout=False)
    res["holdout"] = None
    if not open_holdout:
        return res
    if res.get("verdict") != "PASS":
        res["holdout"] = {"refused": "development did not pass, so the holdout stays locked"}
        return res
    opened = Path(opened)
    if opened.exists() and "cap_switch" in opened.read_text(encoding="utf-8").split():
        res["holdout"] = {"refused": f"opened before ({opened}); a second opening is not new evidence"}
        return res
    opened.parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"cap_switch {pd.Timestamp.now(tz='UTC').isoformat(timespec='seconds')}\n")
    res["holdout"] = measure(raw, bars, holdout=True)
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["download", "run"])
    ap.add_argument("--open-holdout", nargs="?", const="cap_switch", default=None, choices=["cap_switch"],
                    help="the research queue passes its reading name after it: 'cap_switch holdout cap_switch'")
    a = ap.parse_args(argv)
    symbols = sorted(p.stem for p in UNIVERSE.glob("*.parquet"))
    if a.cmd == "download":
        print(json.dumps(download(symbols)))
        return 0
    raw = {p.stem: pd.read_parquet(p) for p in OUT.glob("*.parquet")}
    bars = {s: b for s in raw if (b := _load_bars(s)) is not None}
    res = run_study(raw, bars, open_holdout=bool(a.open_holdout))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    path = REPORT.with_name(f"cap_switch_{'holdout' if isinstance(res.get('holdout'), dict) and 'refused' not in res['holdout'] else res['period']}.json")
    path.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(json.dumps(res, default=str)[:2000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
