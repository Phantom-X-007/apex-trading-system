"""Cluster `fade_cross_only`: the weekend fade on the builder markets the mainnet pilot can actually open, judged on forward weekends.
Registration: docs/pending/fade_cross_only.md, written 2026-11-21 before any run (audit draft idea 5, docs/pending/audit_fade_cross_only.md).

python -m apex.fade_cross_only run                  build check, the NOT EVIDENCE restatement on seen dates, and the forward counts
python -m apex.fade_cross_only run --open-holdout   the forward verdict, once, refused before 26 counted weekends (15 traded)
Each run writes reports/fade_cross_only_<UTC time>.json; the opening is recorded in reports/fade_cross_only_holdout_opened.txt first.

Why. weekend_fade (cluster 62) is scored on every `xyz` market with $1M of 30-day median volume. The mainnet pilot opens only cross-margin
builder markets under a unified account (mainnet.builder_markets: margin mode "cross" and not delisted; MainnetVenue.openable also refuses
`onlyIsolated`). 98 of 120 `xyz` markets were isolated-only on 2026-11-08 (HL_EDGE 36), and HL_EDGE 86 names the cross set that day as CL,
SILVER, SP500 and XYZ100. So the fade the pilot can trade is a different, much smaller book than the one scored, and it has never been scored.

The markets. The cross set read from data/hl/xyz/universe.json (the venue's own `meta` per dex, refreshed by the hourly builder-bar step):
dex `xyz`, not `isDelisted`, `marginMode` not "noCross" or "strictIsolated", `onlyIsolated` not true. It is frozen at the first run into
reports/fade_cross_only_universe.json and never re-read for the verdict; later runs report today's set beside it. Each market's margin mode
on past dates is not recorded, so the seen-dates restatement applies today's set to every date (a look-ahead on the universe, stated).

The books, weekend by weekend through hl_xyz.fade_event (fade_forward.weekend), restricted to those markets:
  (a) the bar's book: weekend_fade at one times capital (entry Sunday 20:00, exit Monday 04:00 UTC, a move of 1 % from Saturday 00:00,
      inverse volatility, fees as recorded, slippage by rank, twice on the way in, funding charged, delist_exit as the forward records);
  (b) reported: the size the pilot holds, stack_exec.fade_stress_scale (a 15 % move against every leg costs at most 4 %) then
      stack_exec.net_caps at NET_XYZ_CAP 0.10 (stack_core's added sleeves are crypto only, so the builder cap acts on the fade alone).
Control: a random side per leg (fade_event's rng), DRAWS draws, seed SEED, on the same weekends.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from . import fade_forward as ff
from .live.stack_exec import ISOLATED, fade_stress_scale, net_caps

NAME = "fade_cross_only"
SEED = 20261125
UNIVERSE = Path("data/hl/xyz/universe.json")
FROZEN = ff.REPORTS / "fade_cross_only_universe.json"
OPENED = ff.REPORTS / "fade_cross_only_holdout_opened.txt"
NOT_EVIDENCE = ("NOT EVIDENCE: weekend_fade's development and holdout weekends were read for the full fade, and HL_EDGE 11 rules out "
                "further closed-session variants on them. This restatement may only argue for less risk (switching the pilot's builder "
                "fade off); it can never support keeping or enlarging it.")


# ------------------------------------------------------------------------------------------------ the markets
def cross_markets(listed: dict) -> List[str]:
    """The `xyz` markets the pilot may open, by the venue's own flags: mainnet.builder_markets' rule plus openable()'s onlyIsolated check."""
    out = []
    for u in listed.get("xyz", []):
        name = str(u.get("name", ""))
        if not name.startswith("xyz:") or u.get("isDelisted") or u.get("onlyIsolated") is True or u.get("marginMode") in ISOLATED:
            continue
        out.append(name)
    return sorted(out)


def _hash(markets: List[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(markets)).encode("utf-8")).hexdigest()[:12]


def frozen_markets(universe: Path = UNIVERSE, frozen: Path = FROZEN, now: Optional[pd.Timestamp] = None) -> dict:
    """The list frozen at the first run, and today's beside it. The verdict reads only the frozen one."""
    today = cross_markets(json.loads(Path(universe).read_text(encoding="utf-8")))
    if Path(frozen).exists():
        rec = json.loads(Path(frozen).read_text(encoding="utf-8"))
        if _hash(rec["markets"]) != rec["hash"]:
            raise SystemExit(f"{frozen} does not match its own hash: the frozen list was edited, so this study cannot run")
    else:
        now = now if now is not None else pd.Timestamp.now(tz="UTC")
        rec = {"frozen_at": now.isoformat(timespec="seconds"), "source": str(universe), "markets": today, "hash": _hash(today)}
        Path(frozen).parent.mkdir(parents=True, exist_ok=True)
        Path(frozen).write_text(json.dumps(rec, indent=1), encoding="utf-8")
    return {**rec, "today": today, "added_since": sorted(set(today) - set(rec["markets"])),
            "dropped_since": sorted(set(rec["markets"]) - set(today))}


# ------------------------------------------------------------------------------------------------ the books
def pilot_scale(legs: pd.DataFrame) -> float:
    """The pilot's size for these legs: fade_stress_scale, then the 0.10 net builder cap with nothing else in the builder net."""
    raw = {c: float(r.side * r.w) for c, r in legs.iterrows()}
    k = fade_stress_scale(raw)
    _, _, caps = net_caps({}, {c: v * k for c, v in raw.items()})          # NET_CRYPTO_CAP, NET_XYZ_CAP: no crypto leg here
    return k * caps["xyz"]


def book_fn(markets: List[str], size: str = "research") -> ff.WeekendFn:
    """(a) size "research": one times capital; (b) size "pilot": pilot_scale times that."""
    def fn(d, s, prep, **kw):
        got = ff.weekend(d, s, prep, columns=markets, delist_exit=True, **kw)
        if got is None:
            return None
        ret, trades, legs = got
        return (ret * pilot_scale(legs), trades) if size == "pilot" else (ret, trades)
    return fn


def books(d: Dict[str, object], markets: List[str], start: pd.Timestamp, end: Optional[pd.Timestamp] = None,
          draws: int = ff.DRAWS) -> dict:
    a, b = book_fn(markets), book_fn(markets, "pilot")
    base = ff.run_book(d, a, start, end)
    out = {"research": ff.score(base["weekly"], base["traded"]),
           "stale": ff.score(ff.run_book(d, a, start, end, stale_info=True)["weekly"]),
           "double_cost": ff.score(ff.run_book(d, a, start, end, cost_mult=2.0)["weekly"]),
           "standard_fee": ff.score(ff.run_book(d, a, start, end, standard_fee=True)["weekly"]),
           "pilot_size": ff.score(ff.run_book(d, b, start, end)["weekly"]),
           "control": ff.control(d, a, start, end, seed=SEED, draws=draws), "trades": base["trades"]}
    return out


def verdict(m: dict) -> dict:
    """The registered bar on the forward weekends (docs/pending/fade_cross_only.md)."""
    r = m["research"]
    cond = {"sharpe_above_0.5": r["sharpe"] > ff.HOLD_SHARPE, "stale_above_0": m["stale"]["sharpe"] > 0,
            "double_cost_above_0": m["double_cost"]["sharpe"] > 0,
            f"above_control_p{ff.CONTROL_PCT}": m["control"][f"p{ff.CONTROL_PCT}"] is not None and r["sharpe"] > m["control"][f"p{ff.CONTROL_PCT}"],
            "max_dd_within_15pct": r["max_dd"] <= ff.FADE_DD_LIMIT, f"traded_at_least_{ff.MIN_TRADED}": r["traded"] >= ff.MIN_TRADED}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": r["dsr"], "dsr_trials": r["trials"]}


def build_check(d: Dict[str, object]) -> dict:
    """This study's loop must give weekend_fade's own returns on the seen dates with every market in (returns compared, never Sharpes)."""
    return ff.build_check(d)


# ------------------------------------------------------------------------------------------------ the run
def load_inputs() -> Dict[str, object]:
    from .hl_xyz import load
    return load()


def run(open_holdout: bool = False, load: Callable[[], Dict[str, object]] = load_inputs, universe: Path = UNIVERSE, frozen: Path = FROZEN,
        reports: Path = ff.REPORTS, opened: Path = OPENED, now: Optional[pd.Timestamp] = None, draws: int = ff.DRAWS,
        restate: bool = True) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = load()
    mk = frozen_markets(universe, frozen, now)
    markets = mk["markets"]
    rep: dict = {"name": NAME, "registration": "docs/pending/fade_cross_only.md", "ran": now.isoformat(timespec="seconds"),
                 "markets": mk, "forward_from": str(ff.FORWARD_FROM.date())}
    rep["build_check"] = bc = build_check(d)
    print(f"{NAME}: {len(markets)} frozen cross markets {markets} (today {len(mk['today'])}; added {mk['added_since']}, dropped {mk['dropped_since']})",
          flush=True)
    print(f"{NAME} build check (this loop equals weekend_fade on {ff.SEEN[0]}..{ff.SEEN[1]}): {json.dumps(bc)}", flush=True)
    if restate:
        a, b = (pd.Timestamp(t) for t in ff.SEEN)
        seen = books(d, markets, a, b, draws=0)
        seen.pop("control")
        rep["restatement_seen_dates"] = {"label": NOT_EVIDENCE, **seen}
        print(f"{NAME} restatement {ff.SEEN[0]}..{ff.SEEN[1]} -- {NOT_EVIDENCE}", flush=True)
        for k in ("research", "pilot_size", "double_cost", "stale"):
            print(f"  {k:12s} {ff.fmt(seen[k])}", flush=True)
    fwd = ff.run_book(d, book_fn(markets), ff.FORWARD_FROM)
    rep["forward_counts"] = rd = ff.ready(ff.counts(fwd))
    print(f"{NAME} forward weekends since {ff.FORWARD_FROM.date()} (counts only): {json.dumps(rd)}", flush=True)
    rep["holdout_status"] = "locked"
    if open_holdout:
        why = ff.open_guard(NAME, rd, bc["pass"], opened)
        if why:
            rep["holdout_status"] = why
            print(f"{NAME}: {why}", flush=True)
        else:
            ff.note_opened(NAME, opened, now)
            m = books(d, markets, ff.FORWARD_FROM, draws=draws)
            v = verdict(m)
            rep["forward"], rep["verdict"] = m, v
            rep["holdout_status"] = "opened"
            for k in ("research", "pilot_size", "stale", "double_cost", "standard_fee"):
                print(f"  {k:12s} {ff.fmt(m[k])}", flush=True)
            print(f"  control: {json.dumps(m['control'])}", flush=True)
            print(f"{NAME} FORWARD VERDICT: {'PASSES' if v['pass'] else 'FAILS'} {json.dumps(v['conditions'])}; DSR {v['dsr']} at "
                  f"{v['dsr_trials']} trials. A pass keeps the pilot's builder fade a candidate on paper; any live change is the owner's.", flush=True)
    rep["report"] = str(ff.write_report(NAME, rep, reports, now))
    return rep


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, choices=[NAME],
                    help="open the forward verdict once; the research queue's 'NAME holdout NAME' passes the name after it")
    run(bool(ap.parse_args(argv).open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
