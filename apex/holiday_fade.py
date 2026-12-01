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
from . import hl_xyz as x
from .hl_xyz import HOUR, NIGHT_LATE_CLOSE, fade_event, fee_bp, median_usd, slip_bp
from .validation.holdout import open_once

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


# ------------------------------------------------------------------------------------------------ Wave 45-C: global closure calendars
# Additive entrypoints for 14C row D ("register a sister trial that adds more exchange-closure calendars"). Registration page:
# docs/pending/holiday_fade_global_calendars.md. Nothing above this line changes: HOLIDAYS, table_hash(), TABLE_VERSIONS and the parent's bar
# are untouched, so the parent's hash 61a313bbd97e and its tests stay exactly as registered. Research only: no order, no network.
GLOBAL_SCHEMA = "apex.holiday_fade_global.v1"
GLOBAL_REGISTRATION = "docs/pending/holiday_fade_global_calendars.md"
GLOBAL_SEED, GLOBAL_DRAWS, GLOBAL_MIN_OBS = 20261129, 200, 15
GLOBAL_TABLE_VERSIONS: Dict[str, str] = {}            # first 12 hex of global_table_hash() per registered version; empty until the owner registers one

# NYSE (US) full-day closures, derived from the exchange's published holiday rules (a holiday on a Saturday is observed the Friday before, on a
# Sunday the Monday after; no Friday closure for a Saturday 1 January) for Thanksgiving 2026 through 2027, and cross-checked in the tests against
# hl_xyz.US_HOLIDAY_MONDAYS. A weekday closure before a weekend reopens on a Monday and is left out by the same Monday rule as the parent's.
NYSE_HOLIDAYS = ("2026-11-26", "2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
                 "2027-09-06", "2027-11-25", "2027-12-24")
# Calendars the 14C row names that are NOT frozen here. A closure date typed from memory is the table error the registration forbids, and the
# secondary sources searched on 2026-12-01 disagree on counts (15 to 19 NSE days for 2026) and the 2027 lists are not yet published: so these
# carry NO dates until a PR reads each exchange's own published list and records the source and the day it was read (see global_calendar_registry).
PENDING_EXCHANGES = {
    "NSE": "India (NSE/BSE): published 2027 list not yet released; secondary sources disagree",
    "TADAWUL": "Saudi Arabia: Sunday-Thursday week and Islamic-calendar closures announced late",
    "ADX": "Abu Dhabi: Islamic-calendar closures announced late",
    "DFM": "Dubai: Islamic-calendar closures announced late",
}
# Single stocks listed on a US exchange among the xyz markets: everything that is not an Asian night-market name, an index, a commodity, a
# currency or a fund (the names lockup_short.NOT_STOCKS excludes).
_NOT_US_STOCKS = frozenset(x.INDICES + tuple(f"xyz:{n}" for n in (
    "GOLD", "SILVER", "CL", "BRENTOIL", "NATGAS", "COPPER", "PLATINUM", "PALLADIUM", "EUR", "GBP", "JPY", "JP225", "KR200", "NIFTY", "EWJ", "EWY",
    "SMH", "SOXL", "KORU", "SNXX", "TLT", "BTC", "DRAM")))
# Window per exchange as 4-hour bar-open offsets in hours: (ref from the last home day's 00:00, entry from the reopen day's 00:00, exit from the
# reopen day's 00:00). The parent's four exchanges use the parent's own stamps() unchanged. Fixed in this commit, before any price of a global
# closure was read; NSE reopens at 03:45 UTC and NYSE at 13:30-14:30 UTC, so the parent's "four hours either side of the reopen" is applied to their
# own reopen and not to the Asian 00:00 UTC one.
GLOBAL_WINDOWS = {"NSE": (8, -4, 4), "NYSE": (16, 8, 16)}


def global_calendar_registry(extra: Optional[Dict[str, dict]] = None) -> Dict[str, dict]:
    """exchange -> {dates, status, source, read_on}. The parent's four tables are referenced, not copied. `extra` may fill a pending exchange (or
    replace one) but only with dates AND a non-empty source AND the day it was read: a table without provenance is refused."""
    reg: Dict[str, dict] = {ex: {"dates": tuple(days), "status": "FROZEN_PARENT_TABLE", "source": "docs/pending/holiday_fade.md", "read_on": "2026-11-20"}
                            for ex, days in HOLIDAYS.items()}
    reg["NYSE"] = {"dates": NYSE_HOLIDAYS, "status": "RULE_DERIVED_NYSE_HOLIDAY_RULES", "source": "NYSE published holiday rules", "read_on": "2026-12-01"}
    for ex, why in PENDING_EXCHANGES.items():
        reg[ex] = {"dates": (), "status": "PENDING_PUBLISHED_TABLE", "source": why, "read_on": None}
    for ex, meta in (extra or {}).items():
        dates, src, read_on = tuple(meta.get("dates", ())), str(meta.get("source", "")).strip(), meta.get("read_on")
        if not dates or not src or not read_on:
            raise ValueError(f"REFUSED: calendar {ex!r} needs dates, a published source and the day it was read")
        reg[ex] = {"dates": dates, "status": "FROZEN_FROM_PUBLISHED_LIST", "source": src, "read_on": str(read_on)}
    return reg


def global_table_hash(registry: Optional[Dict[str, dict]] = None) -> str:
    reg = registry if registry is not None else global_calendar_registry()
    blob = json.dumps({ex: {"dates": list(m["dates"]), "status": m["status"]} for ex, m in sorted(reg.items())}, sort_keys=True)
    return hashlib.sha256((blob + "|" + str(TABLE_END.date())).encode("utf-8")).hexdigest()


def global_exchange_of(columns) -> Dict[str, str]:
    """Home exchange of each xyz market present: the parent's Asian map, India's two names on NSE, every other single stock on NYSE."""
    have = set(columns)
    out = dict(EXCHANGE_OF)
    out.update({"xyz:RELIANCE": "NSE", "xyz:JIO": "NSE"})
    for c in have:
        if str(c).startswith("xyz:") and c not in out and c not in x.NIGHT_LOCAL and c not in _NOT_US_STOCKS:
            out[c] = "NYSE"
    return {m: ex for m, ex in out.items() if m in have}


def global_holiday_calendar_events(registry: Optional[Dict[str, dict]] = None, *, after: pd.Timestamp = REGISTERED, end: pd.Timestamp = TABLE_END) -> List[dict]:
    """Closures across every frozen calendar: a run of shut weekdays (weekends bridged), reopen not on a Monday (weekend_fade's window), last home
    session after `after`, reopen inside the table. Stratum A = two or more sessions (counts toward the 15); stratum B = exactly one session,
    reopen Tuesday to Friday (reported apart, never pooled with A). Each row carries `observation` = its reopen day: closures sharing it are one."""
    reg = registry if registry is not None else global_calendar_registry()
    out: List[dict] = []
    for ex, meta in reg.items():
        shut = set(pd.to_datetime(list(meta["dates"])))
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
                if day.dayofweek != 0 and last > after and day <= end:
                    out.append({"exchange": ex, "last": last, "reopen": day, "sessions": len(run), "stratum": "A" if len(run) >= MIN_SESSIONS else "B",
                                "observation": str(day.date())})
                run = []
    return sorted(out, key=lambda c: (c["reopen"], c["exchange"]))


def global_projection(events: List[dict], target: int = GLOBAL_MIN_OBS) -> dict:
    """Stratum A and B observation counts (closures sharing a reopen day merged) and the reopen day A reaches `target`, or None."""
    a = sorted({e["observation"] for e in events if e["stratum"] == "A"})
    b = sorted({e["observation"] for e in events if e["stratum"] == "B"})
    return {"closures_a": sum(1 for e in events if e["stratum"] == "A"), "observations_a": len(a), "closures_b": sum(1 for e in events if e["stratum"] == "B"),
            "observations_b": len(b), "target": target, "a_reaches_target_on": a[target - 1] if len(a) >= target else None,
            "b_reaches_target_on": b[target - 1] if len(b) >= target else None,
            "by_exchange": {ex: sum(1 for e in events if e["exchange"] == ex) for ex in sorted({e["exchange"] for e in events})}}


def global_stamps(c: dict, stale_info: bool = False) -> Optional[dict]:
    """The 4-hour stamps of a closure: the parent's own for its four exchanges, GLOBAL_WINDOWS for NSE and NYSE, None for an exchange with no window."""
    if c["exchange"] in HOLIDAYS:
        return stamps(c, stale_info)
    win = GLOBAL_WINDOWS.get(c["exchange"])
    if win is None:
        return None
    ref_off, entry_off, exit_off = win
    ref = c["last"] + ref_off * HOUR
    entry = c["reopen"] + entry_off * HOUR
    return {"ref": ref, "info": entry - 4 * HOUR if stale_info else entry, "entry": entry, "exit": c["reopen"] + exit_off * HOUR}


def _prep(d: Dict[str, object]):
    med = median_usd(d["Q"])
    vol = np.log(d["P"]).diff().rolling(30, min_periods=10).std()
    return d["H"], med, vol, slip_bp(med)


def global_fade_decisions(d: Dict[str, object], events: List[dict], exchange_of: Optional[Dict[str, str]] = None, leaky: bool = False) -> List[dict]:
    """Causal decisions only: for each closure, the markets whose move from the last home close to `info` is FADE_MIN_MOVE or more, with the volume
    and volatility known on the last home day, and the side that fades it. Reads no price after `entry` unless `leaky` (the negative control reads the
    exit price to pick the side, which the proof must catch). No return is computed here."""
    from .hl_xyz import FADE_MIN_MOVE, MIN_USD
    exchange_of = global_exchange_of(d["H4"].columns) if exchange_of is None else exchange_of
    _, med, vol, _ = _prep(d)
    rows: List[dict] = []
    for c in events:
        names = [m for m, ex in exchange_of.items() if ex == c["exchange"] and m in d["H4"].columns]
        s = global_stamps(c)
        if not names or s is None:
            continue
        C = d["H4"][names]
        if not all(t in C.index for t in (s["ref"], s["info"], s["entry"], s["exit"])) or c["last"] not in med.index:
            continue
        move = np.log(C.loc[s["info"]] / C.loc[s["ref"]])
        known = med.loc[c["last"]].reindex(C.columns).ge(MIN_USD) & vol.loc[c["last"]].reindex(C.columns).gt(0) & C.loc[s["entry"]].notna()
        for m in names:
            if bool(known[m]) and abs(float(move[m])) >= FADE_MIN_MOVE:
                side = float(-np.sign(move[m]))
                if leaky:
                    side = float(np.sign(C.loc[s["exit"], m] / C.loc[s["entry"], m] - 1.0)) or 1.0
                rows.append({"exchange": c["exchange"], "reopen": str(c["reopen"].date()), "stratum": c["stratum"], "market": m, "side": side,
                             "decided_at": str(s["entry"])})
    return rows


def global_holiday_fade(d: Dict[str, object], events: List[dict], exchange_of: Optional[Dict[str, str]] = None, stale_info: bool = False,
                        cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """The parent's holiday_fade loop over the global closures: hl_xyz.fade_event unchanged, one row per closure that traded."""
    exchange_of = global_exchange_of(d["H4"].columns) if exchange_of is None else exchange_of
    H, med, vol, slip = _prep(d)
    rows = []
    for c in events:
        names = [m for m, ex in exchange_of.items() if ex == c["exchange"] and m in d["H4"].columns]
        s = global_stamps(c, stale_info)
        if not names or s is None:
            continue
        C = d["H4"][names]
        if not all(t in C.index for t in (s["ref"], s["info"], s["entry"], s["exit"])) or c["last"] not in med.index:
            continue
        got = fade_event(C, H, med, vol, slip, fee_bp(d["growth"], C.columns, standard_fee), s["ref"], s["info"], s["entry"], s["exit"], c["last"],
                         rng=rng, cost_mult=cost_mult)
        if got is not None:
            rows.append({"exchange": c["exchange"], "reopen": c["reopen"], "sessions": c["sessions"], "stratum": c["stratum"], "ret": got[0], "trades": got[1]})
    return pd.DataFrame(rows, columns=["exchange", "reopen", "sessions", "stratum", "ret", "trades"])


def _digest_rows(rows: List[dict]) -> str:
    return hashlib.sha256(json.dumps(sorted(rows, key=lambda r: (r["decided_at"], r["market"])), sort_keys=True).encode("utf-8")).hexdigest()


def global_fade_prefix_proof(d: Dict[str, object], events: List[dict], exchange_of: Optional[Dict[str, str]] = None, seed: int = GLOBAL_SEED) -> dict:
    """prefix_sha256 of every decision taken at or before a cut placed at the first traded closure's entry: replacing every price, volume and
    funding row after the cut with independent random data must leave it bit-identical, and the leaky variant (side read from the exit) must not."""
    exchange_of = global_exchange_of(d["H4"].columns) if exchange_of is None else exchange_of
    base = global_fade_decisions(d, events, exchange_of)
    if not base:
        return {"cut": None, "prefix_sha256": None, "prefix_equal": False, "negative_control_caught": False, "decisions_in_prefix": 0, "vacuous": True, "proof_passed": False}
    cut = pd.Timestamp(min(r["decided_at"] for r in base))
    rng = np.random.default_rng(seed)

    def poison(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        m = out.index > cut
        if m.any():
            out.loc[m] = np.abs(out.loc[m].to_numpy(dtype=float)) * rng.uniform(0.5, 2.0, (int(m.sum()), out.shape[1])) + 1e-6
        return out

    d2 = dict(d)
    for k in ("P", "Q", "H4", "H"):
        d2[k] = poison(d[k])

    def digest(dd: Dict[str, object], leaky: bool) -> str:
        return _digest_rows([r for r in global_fade_decisions(dd, events, exchange_of, leaky) if pd.Timestamp(r["decided_at"]) <= cut])

    h0, h1 = digest(d, False), digest(d2, False)
    caught = digest(d, True) != digest(d2, True)
    n = sum(1 for r in base if pd.Timestamp(r["decided_at"]) <= cut)
    return {"cut": str(cut), "prefix_sha256": h0, "prefix_equal": bool(h0 == h1), "negative_control_caught": bool(caught), "decisions_in_prefix": n,
            "vacuous": n == 0, "proof_passed": bool(h0 == h1 and caught and n > 0)}


def evaluate_global_holiday_fade(d: Dict[str, object], *, registry: Optional[Dict[str, dict]] = None, open_verdict: bool = False,
                                 seed: int = GLOBAL_SEED, draws: int = GLOBAL_DRAWS, as_of: Optional[pd.Timestamp] = None) -> dict:
    """The sister trial's readiness (and, once, its verdict). Default: counts, the projection and the causal proof, with NO return shown. The verdict
    (`open_verdict=True`) is refused until the table's hash is a registered one and 15 stratum-A observations have traded, as the parent's is."""
    reg = registry if registry is not None else global_calendar_registry()
    events = global_holiday_calendar_events(reg)
    h = global_table_hash(reg)
    registered = h[:12] in GLOBAL_TABLE_VERSIONS
    exchange_of = global_exchange_of(d["H4"].columns)
    now = pd.Timestamp(as_of) if as_of is not None else d["H4"].index.max()
    closed = [c for c in events if c["reopen"] + 4 * HOUR <= now]
    dec = global_fade_decisions(d, closed, exchange_of)
    traded_obs = {(r["reopen"], r["stratum"]) for r in dec}
    n_a = len({o for o, st in traded_obs if st == "A"})
    out = {"schema": GLOBAL_SCHEMA, "registration": GLOBAL_REGISTRATION, "table_hash": h, "table_registered": registered,
           "calendars": {ex: {"status": m["status"], "closure_days": len(m["dates"])} for ex, m in sorted(reg.items())},
           "projection": global_projection(events), "closures_closed": len(closed), "observations_traded": {"A": n_a, "B": len({o for o, st in traded_obs if st == "B"})},
           "decisions": len(dec), "causality": global_fade_prefix_proof(d, closed, exchange_of, seed), "paper_shadow_only": True, "live_order_capable": False,
           "promotion_claim": "NONE", "verdict": None}
    out["status"] = ("TABLE_NOT_REGISTERED" if not registered else "WAITING_FOR_15_OBSERVATIONS" if n_a < GLOBAL_MIN_OBS else "VERDICT_READY")
    if open_verdict:
        if not registered or n_a < GLOBAL_MIN_OBS:
            raise ValueError(f"REFUSED: verdict stays locked ({out['status']}; {n_a} of {GLOBAL_MIN_OBS} stratum-A observations)")
        a_events = [c for c in closed if c["stratum"] == "A"]
        rows = global_holiday_fade(d, a_events, exchange_of)
        r = by_reopen(rows)
        late = by_reopen(global_holiday_fade(d, a_events, exchange_of, stale_info=True))
        double = by_reopen(global_holiday_fade(d, a_events, exchange_of, cost_mult=2.0))
        g = np.random.default_rng(seed)
        ctrl = [float(by_reopen(global_holiday_fade(d, a_events, exchange_of, rng=g)).mean()) for _ in range(draws)]
        cm = float(np.nanmean(ctrl)) if ctrl else 0.0
        t = weekend_t(r)
        out["verdict"] = {"closures": int(len(rows)), "reopen_days": int(len(r)), "mean": round(float(r.mean()), 6), "t": round(t, 3), "late_mean": round(float(late.mean()), 6),
                          "double_cost_mean": round(float(double.mean()), 6), "control_mean": round(cm, 6),
                          "pass": bool(passes(len(rows), float(r.mean()), t, float(late.mean()), float(double.mean()), cm))}
    return out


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
    return open_once(NAME, opened, __file__, "verdict")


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
