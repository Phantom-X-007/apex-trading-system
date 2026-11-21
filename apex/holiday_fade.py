"""Cluster `holiday_fade`: the working weekend fade moved to the longest closures, Asian exchange holidays. Registration:
docs/pending/holiday_fade.md, written 2026-11-20 before any price of a holiday closure was read. Judged forward only.

python -m apex.holiday_fade run                  lists the counted closures since registration and their legs (no return is shown)
python -m apex.holiday_fade run --open-holdout   the verdict, once, refused until 15 closures exist after registration
Each run writes reports/holiday_fade_<UTC time>.json.

Why. `night_fade` (cluster 68) failed its holdout, and the reason the registry gave is that weekends have longer closures and thinner books
than weeknights. The longest closures of all are Asian exchange holidays (Lunar New Year, Chuseok, Golden Week, China's National Day),
when the home market of an `xyz` stock is shut for days and its oracle follows this venue's own book until the home price returns.
Section 11 also ruled that no further closed-session fade would be run on the dates already seen, so this one is judged only on closures
whose last home session comes after its registration.

The arithmetic is weekend_fade's own (hl_xyz.fade_event, the body of weekend_fade): against a move of 1 % or more from the last home
close to four hours before the reopen, in four hours before the reopen and out four hours after, one times capital split by inverse
30-day volatility, the entry side at twice the slippage, funding charged, volume and volatility as known at the last home session. Rounded
to the 4-hour bars, every exchange here reopens between 23:20 and 01:30 UTC (night_fade's table), so the window is weekend_fade's own:
in at 20:00 UTC the evening before the reopen day, out at 04:00 UTC on it. The last home close is night_fade's reference: 12:00 UTC, or
16:00 UTC for Japan, whose night session ends at 15:00.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from .hl_angles import weekend_t
from .hl_xyz import HOUR, NIGHT_LATE_CLOSE, fade_event, fee_bp, median_usd, slip_bp

NAME = "holiday_fade"
REPORTS = Path("reports")
OPENED = Path("reports/holiday_fade_holdout_opened.txt")
REGISTERED = pd.Timestamp("2026-11-20")          # a closure counts only if its last home session is after this day
MIN_SESSIONS = 2
MIN_CLOSURES = 15
T_BAR = 1.5                                       # 112's
DRAWS, SEED = 200, 20261124

# Fixed in code 2026-11-20, before any price of these closures was read. Weekdays on which the home cash market is shut, from each
# exchange's or government's published calendar, read that day:
#   KRX  - the 2027 calendar guidelines (Korea Aerospace Administration, reported by the Korea Herald, 2026) and KRX's year-end closing on
#          31 December. Labor Day's substitute on 2027-05-03 is not confirmed for the exchange; it is a single Monday, so it changes no closure.
#   JPX  - jpx.co.jp "Market Holidays" (2026 and 2027), and JPX's standing closure of 1 to 3 January, which puts 2028-01-03 (a Monday) in.
#   HKEX - circular SEHK CT 077 of 2026-06-01, "Holiday Arrangements for 2027". 2026-12-26 is a Saturday and gives no extra day.
#   SSE / SZSE - the State Council's 2027 holiday schedule (Guo Ban Fa Ming Dian [2026] No. 10, 2026-11-05). The exchanges do not trade
#          the weekend make-up days.
# Extend each year from the published calendars before the year begins, and add the new table's hash to TABLE_VERSIONS with its date in
# the registration; a closure added after its last home session has closed does not count.
HOLIDAYS: Dict[str, tuple] = {
    "KRX": ("2026-12-25", "2026-12-31", "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-01", "2027-05-03", "2027-05-05", "2027-05-13",
            "2027-07-19", "2027-08-16", "2027-09-14", "2027-09-15", "2027-09-16", "2027-10-04", "2027-10-11", "2027-12-27", "2027-12-31"),
    "JPX": ("2026-11-23", "2026-12-31", "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-22", "2027-04-29", "2027-05-03",
            "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11", "2027-09-20", "2027-09-23", "2027-10-11", "2027-11-03", "2027-11-23",
            "2027-12-31", "2028-01-03"),
    "HKEX": ("2026-12-25", "2027-01-01", "2027-02-08", "2027-02-09", "2027-03-26", "2027-03-29", "2027-04-05", "2027-05-13", "2027-06-09",
             "2027-07-01", "2027-09-16", "2027-10-01", "2027-10-08", "2027-12-27"),
    "CN": ("2027-01-01", "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12", "2027-04-05", "2027-05-03",
           "2027-05-04", "2027-05-05", "2027-06-09", "2027-09-15", "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06", "2027-10-07"),
}
TABLE_END = pd.Timestamp("2028-01-04")            # closures are known only up to here; a reopen after it waits for the table's extension
# Home exchange of each NIGHT_LOCAL market, as night_fade (section 11) grouped them. India's RELIANCE and JIO are not in the draft's list.
EXCHANGE_OF: Dict[str, str] = {
    "xyz:SKHX": "KRX", "xyz:SMSN": "KRX", "xyz:HYUNDAI": "KRX",
    "xyz:MINIMAX": "HKEX", "xyz:ZHIPU": "HKEX", "xyz:SHEIN": "HKEX",
    "xyz:GIGADEV": "CN", "xyz:CXMT": "CN", "xyz:UNITREE": "CN", "xyz:CAMBRICON": "CN", "xyz:CATL": "CN", "xyz:AMEC": "CN",
    "xyz:INNOLIGHT": "CN", "xyz:YMTC": "CN",
    "xyz:KIOXIA": "JPX", "xyz:SOFTBANK": "JPX", "xyz:IBIDEN": "JPX",
}


def table_hash(holidays: Dict[str, tuple] = HOLIDAYS, exchange_of: Dict[str, str] = EXCHANGE_OF) -> str:
    blob = json.dumps({"holidays": {k: list(v) for k, v in sorted(holidays.items())}, "exchange_of": dict(sorted(exchange_of.items())),
                       "table_end": str(TABLE_END.date())}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


TABLE_VERSIONS = {"61a313bbd97e": "registered 2026-11-20"}       # first 12 hex of table_hash(), one per registered version of the table


# ------------------------------------------------------------------------------------------------ closures
def closures(holidays: Dict[str, tuple] = HOLIDAYS, after: pd.Timestamp = REGISTERED, end: pd.Timestamp = TABLE_END) -> List[dict]:
    """Each run of shut weekdays (weekends inside it bridged) of MIN_SESSIONS or more, with its last home session before and its reopen
    after. A Monday reopen is left out: that window is weekend_fade's, so no position is counted twice (as night_fade left Sunday nights
    to it). Only closures whose last home session is after `after` and whose reopen is inside the table."""
    out = []
    for ex, days in holidays.items():
        shut = set(pd.to_datetime(list(days)))
        if not shut:
            continue
        bdays = pd.bdate_range(min(shut) - pd.Timedelta(days=10), max(shut) + pd.Timedelta(days=10))
        run: List[pd.Timestamp] = []
        for day in bdays:
            if day in shut:
                run.append(day)
                continue
            if run:
                last = bdays[bdays.get_loc(run[0]) - 1]
                if len(run) >= MIN_SESSIONS and day.dayofweek != 0 and last > after and day <= end:
                    out.append({"exchange": ex, "last": last, "reopen": day, "sessions": len(run)})
                run = []
    return sorted(out, key=lambda c: (c["reopen"], c["exchange"]))


def stamps(c: dict, stale_info: bool = False) -> dict:
    """4-hour stamps (each bar's open, so its close is the price 4 hours later) for a closure: the last home close, the signal, the entry
    at 20:00 UTC the evening before the reopen day, the exit at 04:00 UTC on it."""
    late_close = c["exchange"] == "JPX"
    ref = c["last"] + (12 if late_close else 8) * HOUR
    entry = c["reopen"] - pd.Timedelta(days=1) + 16 * HOUR
    return {"ref": ref, "info": entry - 4 * HOUR if stale_info else entry, "entry": entry, "exit": c["reopen"]}


def holiday_fade(d: Dict[str, object], cs: Optional[List[dict]] = None, stale_info: bool = False, cost_mult: float = 1.0,
                 standard_fee: bool = False, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """One row per counted closure that traded: exchange, reopen, the book's return at one times capital, its trades."""
    cs = closures() if cs is None else cs
    P, H = d["P"], d["H"]
    med, vol = median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
    slip = slip_bp(med)
    rows = []
    for c in cs:
        names = [m for m, ex in EXCHANGE_OF.items() if ex == c["exchange"] and m in d["H4"].columns]
        if not names:
            continue
        C = d["H4"][names]
        s = stamps(c, stale_info)
        if not all(t in C.index for t in (s["ref"], s["info"], s["entry"], s["exit"])) or c["last"] not in med.index:
            continue
        got = fade_event(C, H, med, vol, slip, fee_bp(d["growth"], C.columns, standard_fee), s["ref"], s["info"], s["entry"], s["exit"],
                         c["last"], rng=rng, cost_mult=cost_mult)
        if got is not None:
            rows.append({"exchange": c["exchange"], "reopen": c["reopen"], "sessions": c["sessions"], "ret": got[0], "trades": got[1]})
    return pd.DataFrame(rows, columns=["exchange", "reopen", "sessions", "ret", "trades"])


def by_reopen(rows: pd.DataFrame) -> pd.Series:
    """Closures sharing a reopen day (Lunar New Year in Seoul and Hong Kong) are one observation, their mean, so t is not overstated."""
    return rows.groupby("reopen")["ret"].mean().sort_index() if len(rows) else pd.Series(dtype=float)


def passes(n_closures: int, mean: float, t: float, late: float, double: float, control_mean: float) -> bool:
    """112's bar on these closures: mean above zero with t of 1.5 or more, positive a bar late and at double cost, a random side's mean at
    or below zero, and at least 15 counted closures."""
    return n_closures >= MIN_CLOSURES and mean > 0 and t >= T_BAR and late > 0 and double > 0 and control_mean <= 0


def readiness(d: Dict[str, object]) -> dict:
    """The stage before the verdict: the table is a registered one, and enough closures since registration traded. Reads which markets
    moved enough to trade, never a return."""
    h = table_hash()
    rows = holiday_fade(d)
    return {"table_hash": h, "table_registered": h[:12] in TABLE_VERSIONS, "closures_in_table": len(closures()),
            "closures_traded": int(len(rows)), "reopen_days": int(rows["reopen"].nunique()) if len(rows) else 0,
            "legs": int(rows["trades"].sum() // 2) if len(rows) else 0,
            "list": [{"exchange": r.exchange, "reopen": str(r.reopen.date()), "sessions": int(r.sessions), "legs": int(r.trades // 2)} for r in rows.itertuples()],
            "pass": bool(h[:12] in TABLE_VERSIONS and len(rows) >= MIN_CLOSURES)}


def verdict(d: Dict[str, object], seed: int = SEED, draws: int = DRAWS) -> dict:
    rows = holiday_fade(d)
    r = by_reopen(rows)
    late, double, std = by_reopen(holiday_fade(d, stale_info=True)), by_reopen(holiday_fade(d, cost_mult=2.0)), by_reopen(holiday_fade(d, standard_fee=True))
    rng = np.random.default_rng(seed)
    ctrl = [float(by_reopen(holiday_fade(d, rng=rng)).mean()) for _ in range(draws)]
    t = weekend_t(r)
    cm = float(np.nanmean(ctrl)) if ctrl else 0.0
    return {"closures": int(len(rows)), "reopen_days": int(len(r)), "mean": round(float(r.mean()), 6), "t": round(t, 3),
            "total": round(float((1 + r).prod() - 1), 5), "up_share": round(float((r > 0).mean()), 3), "late_mean": round(float(late.mean()), 6),
            "double_cost_mean": round(float(double.mean()), 6), "standard_fee_mean": round(float(std.mean()), 6),
            "control_mean": round(cm, 6), "control_sd": round(float(np.nanstd(ctrl)), 6),
            "by_closure": [{"exchange": x.exchange, "reopen": str(x.reopen.date()), "ret": round(float(x.ret), 6)} for x in rows.itertuples()],
            "pass": bool(passes(len(rows), float(r.mean()), t, float(late.mean()), float(double.mean()), cm))}


# ------------------------------------------------------------------------------------------------ the run
def load_inputs() -> Dict[str, object]:
    """The venue's own finished bars for the `xyz` markets, as weekend_fade reads them."""
    from .hl_xyz import load
    return load()


def write_report(rep: dict, root: Path = REPORTS, now: Optional[pd.Timestamp] = None) -> Path:
    t = (now if now is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y%m%dT%H%M%SZ")
    p = Path(root) / f"{NAME}_{t}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    return p


def _note_opened(opened: Path) -> bool:
    opened.parent.mkdir(parents=True, exist_ok=True)
    before = opened.exists() and NAME in opened.read_text(encoding="utf-8").split()
    if before:
        print(f"note: {NAME}'s verdict was opened before, so this repeats the same numbers and is not new evidence")
    with open(opened, "a", encoding="utf-8") as f:
        f.write(NAME + "\n")
    return before


def run(open_holdout: bool = False, load: Callable = load_inputs, reports: Path = REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None) -> dict:
    d = load()
    rep = {"name": NAME, "registration": "docs/pending/holiday_fade.md", "development": readiness(d)}
    print(f"{NAME} closures since registration: {json.dumps(rep['development'], default=str)}", flush=True)
    if open_holdout:
        if not rep["development"]["pass"]:
            why = "the holiday table is not a registered one" if not rep["development"]["table_registered"] else \
                f"{rep['development']['closures_traded']} closures of the {MIN_CLOSURES} needed"
            rep["holdout"] = f"refused: {why}, so the verdict stays locked"
            print(f"{NAME}: {rep['holdout']}", flush=True)
            rep["report"] = str(write_report(rep, reports, now))
            raise SystemExit(f"{NAME}: {rep['holdout']}")
        rep["holdout_opened_before"] = _note_opened(opened)
        rep["holdout"] = verdict(d)
        print(f"{NAME} VERDICT: {json.dumps(rep['holdout'], default=str)}", flush=True)
    rep["report"] = str(write_report(rep, reports, now))
    return rep


def main(argv: Optional[list] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, choices=[NAME],
                    help="open the locked period once; the research queue's 'NAME holdout NAME' passes the name after it")
    return run(bool(ap.parse_args(argv).open_holdout))


if __name__ == "__main__":
    main()
