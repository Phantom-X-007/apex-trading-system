"""Every forward paper book in one table: python -m apex.hl_scoreboard

Reads only. Forward returns are the scored paper records. The backtest column says what each book showed before, with its status, so nobody reads the two as one thing.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from .hl_status import SHADOW, _json

# Book, its files, what its backtest showed. Figures are from docs/HL_EDGE.md, on dates already seen
BOOKS: Tuple[Tuple[str, str, str], ...] = (
    ("full_stack", "full_stack", "65.5 % a year, 10 months, passed"),
    ("full_stack_7", "full_stack_7", "71.0 % a year, 10 months, carry on all seven weekdays, seen dates"),
    ("full_stack_w", "full_stack_w", "82.0 % a year, 10 months, carry on 100 coins and all seven weekdays, seen dates"),
    ("full_stack_c", "full_stack_c", "full_stack_w with no coin past 5 % of capital. Holdout Sharpe of its carry 1.96 against 1.97"),
    ("full_stack_c2", "full_stack_c2", "full_stack_c with carry at 20 % vol and the same cap per coin, cluster 148"),
    ("full_stack_u", "full_stack_u", "full_stack_c plus the unlock book, cluster 150, seen dates"),
    ("unlock_hl", "unlock_hl", "1.77 then 0.60 on this venue's coins, survives; 0.82 then 1.46 on Binance's"),
    ("full_stack_u30", "full_stack_u30", "full_stack_c plus the 30-day unlock book, cluster 152, seen dates"),
    ("unlock_30_hl", "unlock_30_hl", "1.80 then 1.45 on this venue's coins, survives; 1.28 then 1.50 on Binance's"),
    ("full_stack_n", "full_stack_n", "carry and unlocks as one netted book, with HYPE and the fade, cluster 160, seen dates"),
    ("full_stack_m", "full_stack_m", "the same, with risk moved from carry as funding shrinks, cluster 159, seen dates"),
    ("full_stack_b", "full_stack_b", "the netted book with the unlock blend, fixed before its holdout, 91.2 %, seen dates"),
    ("full_stack_90", "full_stack_90", "the netted book with unlock_90, chosen after seeing it, 108.2 %, seen dates"),
    ("full_stack_max", "full_stack_max", "the sleeves summed, cluster 138, seen dates"),
    ("stack_guard", "stack_guard", "56.5 % a year, 10 months, no better than full_stack"),
    ("multi_fade_100", "multi_fade_100", "43.0 % a year, 10 months, passed"),
    ("multi_fade_50", "multi_fade_50", "25.7 % a year, 10 months, passed"),
    ("multi_fade_25", "multi_fade_25", "17.8 % a year, 10 months, passed"),
    ("pm_core_10", "pm_core_10", "16.3 % a year, 22 months, passed. Lead book"),
    ("hl_core", "hl_core", "12.9 % a year, 22 months, passed"),
    ("weekend_fade", "weekend_fade", "+30.5 % over 43 weekends, passed its holdout"),
    ("weekend_nh", "weekend_nh", "+32.0 % over 40 weekends, seen first"),
    ("multi_10", "multi_10", "12.3 % a year, passed"),
    ("xs_ml_net", "xs_ml_net", "Sharpe 2.09 then 0.64 on a holdout it had partly seen. Survived, fails the gates"),
    ("night_fade", "night_fade", "failed its holdout"),
    ("twin_gap", "twin_gap", "failed"),
    ("lever_gap", "lever_gap", "failed"),
    ("premium_fade", "premium_fade", "failed development"),
    ("overnight", "overnight", "failed development"),
    ("xyz_carry", "xyz_carry", "failed development"),
    ("xyz_crowd", "xyz_crowd", "failed its holdout"),
    ("dex_gap", "dex_gap", "failed"),
    ("copy_book", "copy_book", "no backtest: vetted wallets and vaults mirrored an hour late, forward only, judged against copy_random (docs/pending/copy_book.md)"),
    ("copy_random", "copy_random", "copy_book's control: random accounts from the same universe, same size, no stop"),
    # The 2026-11-21 audit's forward-only records (apex/fund/paper_ideas.py), kept in state/fund/paper_ideas: each OFF until switched on
    ("pilot_twin", "../paper_ideas/pilot_twin", "no backtest of this shape: the mainnet pilot's own book (mainnet.run_kwargs) on paper, a record (docs/pending/audit_pilot_twin.md)"),
    ("netted_pilot_twin", "../paper_ideas/netted_pilot_twin", "forward only: carry+unlock_blend netted at the mainnet pilot's exact caps (3x carry, 2x gross, 5 % coin), OFF until enabled"),
    ("carry_sameday", "../paper_ideas/carry_sameday", "forward only: the live carry on same-day Binance funding from predictedFundings, judged at 52 weeks (docs/pending/audit_carry_sameday.md)"),
    ("carry_glide_late", "../paper_ideas/carry_glide_late", "forward only: cluster 130's daily rebuild and 25 % glide on the live late signal, judged at 52 weeks (docs/pending/audit_carry_glide_late.md)"),
)


def row(name: str, file: str, shadow: Path) -> Optional[dict]:
    p = Path(shadow) / f"{file}_daily.parquet"
    if not p.exists():
        return None
    r = pd.read_parquet(p)["net"].dropna()
    if not len(r):
        return {"days": 0, "total": 0.0, "dd": 0.0, "worst": 0.0}
    eq = (1 + r).cumprod()
    return {"days": int((r.index[-1] - r.index[0]).days) + 1, "total": float(eq.iloc[-1] - 1), "dd": float((1 - eq / eq.cummax().clip(lower=1.0)).max()), "worst": float(r.min())}


def verdicts(shadow: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for f in ("summary.json", "xyz_summary.json"):
        for k, v in _json(Path(shadow) / f).items():
            if isinstance(v, dict) and "verdict" in v:
                out[k] = v["verdict"]
    return out


RUNNERS: Tuple[Tuple[str, str], ...] = (("paper", "hl_core"), ("stack", "full_stack"), ("stack_c", "full_stack_c"), ("stack_n", "full_stack_n"),
                                        ("stack_max", "full_stack_max"), ("stack_max_1k", ""), ("stack_lab", ""), ("stack_max/testnet", ""),
                                        ("stack_max_1k/testnet", ""), ("stack/testnet", ""), ("pilot_twin", "../paper_ideas/pilot_twin"),
                                        ("netted_pilot_twin", "../paper_ideas/netted_pilot_twin"))   # stack/testnet: the account from 2026-11-13 (section 71)     # stack_max_1k: the $1,000 copy's paper twin, not a scored book (section 69)
TRANSFER = 0.10              # a cycle's equity change past this, AT a recorded reset of the count, is read as the reset's re-funding (HL_EDGE 95)
RESET_EVENTS = ("reset", "transfer", "deposit", "withdrawal", "refund")
# HL_EDGE 95 (FOUNDRY audit 2026-11-18). Until then any cycle move over 10 % was dropped as a "transfer", so a real 10 %+ loss in one cycle vanished
# from a runner's return and drawdown. Now a move is left out only where an explicit event says the equity was reset or moved:
#   - a journal line that says so: "event" one of RESET_EVENTS, or a truthy "reset"/"transfer" key: the move up to that line is left out, any size;
#   - for a testnet copy, a reset of its count by the owner in state/app/desk.json (testnet_since, previous_resets[].testnet_since): a move over
#     TRANSFER across that time is left out (the testnet account is re-funded at such resets; nothing smaller is assumed to be a transfer).
# No other source of such events exists (paper runners write none). Every move left out is listed; every other move, however large, is P&L.
STALE_H = 2.0                # a runner whose journal was last written longer ago than this shows its equity as stale
LATE_H = 26.0                # ...but the word "stale" (which the daily report lists as a problem) only past a day: the stacks trade daily,
                             # so 2-26 h is normal and every morning's report flagged all runners (seen 2026-11-13)


def _naive_utc(t) -> pd.Timestamp:
    t = pd.Timestamp(t)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def desk_resets(desk: Path) -> List[pd.Timestamp]:
    """The testnet count's resets the owner recorded (apex/app/trading.reset_record): the current testnet_since and each previous one."""
    d = _json(Path(desk))
    out = []
    for r in [d] + list(d.get("previous_resets") or []):
        try:
            if r.get("testnet_since"):
                out.append(_naive_utc(r["testnet_since"]))
        except (ValueError, TypeError, AttributeError):
            continue
    return sorted(out)


def runner_row(journal: Path, since: Optional[pd.Timestamp] = None, until: Optional[pd.Timestamp] = None,
               now: Optional[pd.Timestamp] = None, resets: Optional[List[pd.Timestamp]] = None) -> Optional[dict]:
    """An order runner's own record from its journal: the orders it sent at the prices of the hour, funding charged, at the size it really holds.
    since/until cut it to a span: from its last cycle at or before since (its equity then) to its last cycle at or before until.
    stale: the journal's last write is older than STALE_H hours, so its equity is that old (a paper runner writes only when it trades)."""
    import json
    if not Path(journal).exists():
        return None
    eq, wrote, marked = [], None, []
    for line in Path(journal).read_text(encoding="utf-8").splitlines():
        try:
            j = json.loads(line)
            if j.get("ran"):
                t = _naive_utc(j["ran"])
                wrote = t if wrote is None or t > wrote else wrote
                if str(j.get("event") or "").lower() in RESET_EVENTS or j.get("reset") or j.get("transfer"):
                    marked.append(t)                       # an explicit reset or transfer, written by the runner
            if j.get("equity") and j.get("ran"):
                eq.append((_naive_utc(j["ran"]), float(j["equity"])))
        except (ValueError, TypeError):
            continue
    resets = [_naive_utc(r) for r in (resets or [])]
    if since is not None:
        since = _naive_utc(since)
        base = [e for e in eq if e[0] <= since][-1:]
        eq = base + [e for e in eq if e[0] > since]
    if until is not None:
        eq = [e for e in eq if e[0] <= _naive_utc(until)]
    if len(eq) < 2:
        return None
    level, peak, dd, moved, dropped, big_kept = 1.0, 1.0, 0.0, 0, [], 0
    for (ta, a), (tb, b) in zip(eq, eq[1:]):
        move = b / a - 1
        said = any(ta < m <= tb for m in marked)
        at_reset = abs(move) > TRANSFER and any(ta < r <= tb for r in resets)
        if said or at_reset:
            moved += 1
            dropped.append({"from": ta, "to": tb, "move": move, "why": "journal event" if said else "testnet count reset"})
            continue
        big_kept += abs(move) > TRANSFER
        level *= b / a
        peak = max(peak, level)
        dd = max(dd, 1 - level / peak)
    now = _naive_utc(now) if now is not None else _now()
    age = (now - wrote).total_seconds() / 3600 if wrote is not None else None
    return {"start": eq[0][0], "last": eq[-1][0], "days": (eq[-1][0] - eq[0][0]).total_seconds() / 86400, "total": level - 1, "dd": dd,
            "equity": eq[-1][1], "transfers": moved, "dropped": dropped, "large_moves_kept": big_kept,
            "last_write": wrote, "age_h": age, "stale": age is not None and age > STALE_H}


def same_span_lines(name: str, r: dict, exec_dir: Path, now: Optional[pd.Timestamp] = None) -> List[str]:
    """A testnet copy against its paper runner over the identical hours. Each runner's own row starts at its own first cycle, so the two
    rows above do not compare. The like-for-like figure is the paper book modelled over the copy's exact span (python -m apex.live.testnet_gap);
    the paper journal's nearest cycles are shown beside it, since it writes equity only when it trades."""
    paper = name.split("/")[0]
    out = []
    try:
        from .live import testnet_gap
        g = testnet_gap.saved(paper, exec_dir)
        line = testnet_gap.same_span_line(g)
    except Exception as e:                                 # a damaged report must never cost the rows above
        g, line = {}, f"  same span: the saved testnet gap could not be read ({type(e).__name__})"
    if line:
        behind = (r["last"] - _naive_utc(g["to"])).total_seconds() / 3600 if g.get("to") else 0.0
        out.append(line + (f"; computed {behind:.1f} h before the copy's last cycle" if behind > STALE_H else ""))
    else:
        out.append("  same span: not computed yet (python -m apex.live.testnet_gap)")
    p = runner_row(exec_dir / paper / "journal.jsonl", since=r["start"], until=r["last"], now=now)
    if p is not None:
        out.append(f"  {paper} journal over its nearest cycles, {p['start']:%m-%d %H:%M} to {p['last']:%m-%d %H:%M} UTC: {p['total']:+.2%} "
                   f"against the copy's {r['start']:%m-%d %H:%M} to {r['last']:%m-%d %H:%M}")
    return out


def runner_lines(shadow: Path = SHADOW, exec_dir: Optional[Path] = None, now: Optional[pd.Timestamp] = None) -> List[str]:
    """The order runners beside the scored book each one follows. They differ: the runners cut the weekend fade for the stress test and fit margin."""
    exec_dir = Path(exec_dir) if exec_dir is not None else Path(shadow).parent.parent / "hl_core_exec"
    out = []
    desk = Path(exec_dir).parent / "app" / "desk.json"
    for name, book in RUNNERS:
        r = runner_row(exec_dir / name / "journal.jsonl", now=now, resets=desk_resets(desk) if name.endswith("/testnet") else None)
        if r is None:
            continue
        scored = row(book, book, shadow) if book else None
        tail = f"  scored {book} {scored['total']:+.2%} over {scored['days']} days" if scored else ""
        tail += f"  ({r['transfers']} transfer left out)" if r["transfers"] else ""
        tail += f"  ({r['large_moves_kept']} cycle move over {TRANSFER:.0%} kept as P&L: no reset recorded)" if r["large_moves_kept"] else ""
        ended = name.endswith("/testnet") and _json(exec_dir / name / "testnet_status.json").get("status") == "handed_over"
        if ended:                                      # a copy handed to another runner has no more cycles to come: not stale
            tail += f"  record ended {r['last_write']:%m-%d %H:%M} UTC, handed over to {_json(exec_dir / name / 'testnet_status.json').get('to')}"
        elif r["stale"] and r["age_h"] <= LATE_H:        # a runner writes only when it trades; the stacks trade once a day on schedule
            tail += f"  equity as of its last trade, {r['last_write']:%m-%d %H:%M} UTC ({r['age_h']:.1f} h ago)"
        elif r["stale"]:
            tail += f"  equity as of {r['last_write']:%m-%d %H:%M} UTC, stale ({r['age_h']:.1f} h): no trade in over a day"
        out.append(f"{name:18s} {r['days']:5.1f} {r['total']:+9.2%} {r['dd']:8.2%}  equity {r['equity']:>10,.2f}{tail}")
        out += [f"  left out: {x['move']:+.1%} from {x['from']:%m-%d %H:%M} to {x['to']:%m-%d %H:%M} UTC ({x['why']})" for x in r["dropped"]]
        if name.endswith("/testnet"):
            out += same_span_lines(name, r, exec_dir, now)
    if out:
        out = ["Order runners (orders at the hour's prices, funding charged, at the size really held; the testnet line is real fills on demo money)",
               f"{'Runner':18s} {'Days':>5s} {'Return':>9s} {'Max DD':>8s}"] + out
        out.append("  A runner under its scored book is mostly the weekend fade: scored at full size, held at the stress-tested size. Quote the runner.")
    return out


def table(shadow: Path = SHADOW) -> List[str]:
    v = verdicts(shadow)
    lines = [f"{'Book':16s} {'Days':>5s} {'Return':>9s} {'Max DD':>8s} {'Worst day':>10s}  {'Verdict':11s} Backtest"]
    for name, file, back in BOOKS:
        r = row(name, file, shadow)
        if r is None:
            lines.append(f"{name:16s} {'':>5s} {'not started':>9s} {'':>8s} {'':>10s}  {v.get(name, ''):11s} {back}")
        else:
            lines.append(f"{name:16s} {r['days']:5d} {r['total']:+9.2%} {r['dd']:8.2%} {r['worst']:+10.2%}  {v.get(name, '?'):11s} {back}")
    cost = _json(Path(shadow) / "xyz_summary.json").get("weekend_fade_cost") or {}
    if cost.get("weekends_measured"):
        lines.append(f"\nweekend_fade at real slippage: {cost['return_real']:+.2%}, against {cost['return_assumed']:+.2%} as assumed, over {cost['weekends_measured']} measured weekends")
    est = _json(Path(shadow).parent / "estate_shadow" / "summary.json")
    for k, r in (est.get("rules") or {}).items():
        lines.append(f"{k:16s} {'':>5s} {('%+.2f%%' % (100 * r['total_net'])) if r.get('total_net') is not None else 'not started':>9s} {'':>8s} {'':>10s}  {r.get('verdict', 'error'):11s} "
                     f"estate shadow, cluster {r.get('cluster', '?')}, from {r.get('start', '?')}, {r.get('closed', 0)} closed trades")
    try:
        run = runner_lines(shadow)
        lines += ([""] + run) if run else []
    except Exception as e:                                 # a damaged journal must never cost the table above
        lines.append(f"\nOrder runners: could not be read ({type(e).__name__})")
    try:
        from .fund.ledger import board_lines
        lines += [""] + board_lines(shadow=shadow)
    except Exception as e:                                 # the ledger's view must never cost the table above
        lines.append(f"\nForward ledger: could not be read ({type(e).__name__})")
    lines.append("\nPaper only. No real money. A forward return under about 12 weeks says almost nothing.")
    return lines


if __name__ == "__main__":
    print("\n".join(table()))
