"""Shock recorder v0 (APEX 2.0): events that propagate to linked markets, found in what APEX already records, written to state/shocks/<date>.jsonl.

python -m apex.shocks             scan now (scripts/fund_tick.py does this each hour)
python -m apex.shocks recent      the last 48 hours of events, newest first

Why: a skilled wallet leaving a coin, a funding spike, a delisting notice, a liquidation cluster or an oracle gap rarely stays in one market.
Before any rule can be registered on "the move spreads to linked coins", the events and their links have to be written down with the time each
was seen; later their effect on the linked coins can be counted from the tapes without anything being fitted now. READ-ONLY: nothing here
trades, sizes, signals or changes a limit, and no other module reads these files except the app's /api/shocks (docs/pending/shocks_wiring.md).

What is read (all of it already recorded; a missing source is skipped and named in scan's return, never fatal):
  skilled_wallet_exit   state/wallet_book/snaps (apex/wallet_book.py), the "ranked" cohort: position cut by half or more between two hourly snapshots
  vault_exit            state/vault_book/snaps (apex/vault_book.py), user vaults only (HLP's inventory mirrors taker flow, it is not a decision)
  funding_spike         data/hl/tape/ctx (apex/hl_recorder.py): the hourly funding rate far above its own norm
  oracle_gap            the same ctx rows: oracle far from mark (builder markets follow a deployer's oracle; a gap means the book is not following it)
  liquidation_cluster   (a) wallet book positions within a few percent of their liquidation price, mark from ctx; (b) data/hl/stats daily notional liquidated
  delisting_notice      data/notices/notices.parquet (apex/data/notices.py): a Binance spot delisting; monitoring_tag: a monitoring-tag notice
  gate_closed           state/gates (apex/gate_recorder.py): Binance deposits or withdrawals of a coin newly shut
  exchange_flag         the same: an Upbit warning or caution flag newly on
  outcome_jump          data/hl/outcomes (apex/hl_outcomes.py): an outcome market's price jumped between two snapshots; the coin is its underlying perp
Not available: no recorder keeps individual liquidation events or a sector map beyond data/events/sectors.json, so (b) is a daily total and sectors
are CoinGecko's category lists as downloaded by apex/hl_supply.py.

Event (one JSON line): id, type, coin, size, size_unit, source (the file it came from), detected_at (this scan's time, UTC), event_time (when the
underlying data says it happened, UTC), detail (type-specific), links, linked.
  links = {"sector": [...], "books": [...], "oracle_dex": [...]} coins linked by the same CoinGecko sector, by being held together by the book's
  wallets and vaults, or by sharing a builder dex or the same underlying on another dex; each list is capped at LINK_CAP. linked is their union.
Scans are idempotent: an event already written (same id) is not written again, and a type and coin is not repeated inside its COOLDOWN_H.
"""
from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set

import numpy as np
import pandas as pd

OUT = Path("state/shocks")
PATHS: Dict[str, Path] = {
    "wallet": Path("state/wallet_book"), "vault": Path("state/vault_book"), "gates": Path("state/gates"),
    "notices": Path("data/notices/notices.parquet"), "tape": Path("data/hl/tape"),
    "liquidated": Path("data/hl/stats/daily_notional_liquidated_by_coin.parquet"),
    "outcomes": Path("data/hl/outcomes"), "sectors": Path("data/events/sectors.json"),
}

# ------------------------------------------------------------------------------------------------ thresholds (v0: round numbers, fixed before any outcome was read)
SCAN_WINDOW_H = 3                # a snapshot, tape row or outcome row older than this is for an earlier scan; the tick runs hourly, so a missed run or two is still covered
RECENT_H = 48                    # /api/shocks serves this many hours
WALLET_EXIT_FRAC = 0.5           # a ranked wallet cut a coin's position by at least this share between two hourly snapshots (a trim is routine; a half is a decision)
WALLET_EXIT_MIN_USD = 250_000.0  # and held at least this much of it before: the cohort's median wallet is small, and a $20k wallet moves nothing
WALLET_EXIT_COIN_USD = 500_000.0 # exits summed over ranked wallets in one coin; a single qualifying wallet of $250k is not yet an event
VAULT_EXIT_FRAC = 0.5            # the same cut for a user vault
VAULT_EXIT_MIN_USD = 500_000.0   # a vault holds fewer, larger positions than a wallet
VAULT_EXIT_COIN_USD = 1_000_000.0
FUNDING_SPIKE_ABS = 0.0004       # funding per hour, as a fraction: Hyperliquid's floor is 0.0000125 (10.95 % a year); 0.04 % an hour is about 350 % a year
FUNDING_SPIKE_MULT = 10.0        # and at least this multiple of the coin's own median |funding| over the 24 hours before, so a coin that always pays a lot is not an event
FUNDING_BASELINE_FLOOR = 0.0000125   # the median is not allowed below the venue's floor, or a coin at exactly zero would make any print a spike
LIQ_NEAR_FRAC = 0.05             # a position is "at risk" when the mark is within this share of its liquidation price
LIQ_CLUSTER_USD = 2_000_000.0    # at-risk position value summed over the book's wallets in one coin; the cohort carries little leverage (wallet_book's docstring)
LIQ_REALIZED_MIN_USD = 5_000_000.0   # daily notional liquidated on a coin (Hyperliquid's stats)
LIQ_REALIZED_MULT = 5.0          # and at least this multiple of that coin's median day over the 30 before
ORACLE_GAP_BP = 30.0             # median |oracle / mark - 1| over the last hour; a normal liquid perp sits in single digits
ORACLE_MIN_ROWS = 10             # ctx rows an hour needed (one a minute is recorded), so a single bad print is not a gap
OUTCOME_JUMP = 0.15              # an outcome market's mid moved this many probability points between two snapshots
OUTCOME_SETTLE_MARGIN_H = 1.0    # ignore a jump this close to expiry: a market going to 0 or 1 as it settles is the plan, not a shock (apex/hl_outcomes.py)
NOTICE_LOOKBACK_H = 48           # notices are downloaded when someone runs apex.data.notices, so a notice is looked for this long after its release
LINK_CAP = 25                    # coins per link kind
LINK_MIN_COHOLDERS = 3           # a coin is "held together" with another when at least this many wallets or vaults hold both
COOLDOWN_H: Dict[str, float] = {"skilled_wallet_exit": 6, "vault_exit": 6, "funding_spike": 6, "oracle_gap": 6, "liquidation_cluster": 12,
                                "gate_closed": 0, "exchange_flag": 0, "delisting_notice": 0, "monitoring_tag": 0, "outcome_jump": 1}
DEFAULT_COOLDOWN_H = 6           # the same state seen every hour is one event, not 24

SECTOR_BOOKS_GROUPS_EXCLUDED = ("hlp",)     # HLP holds every coin, so linking by what it holds links everything to everything

UTC_SUFFIX = "Z"


# ------------------------------------------------------------------------------------------------ small helpers
def _now(now: Optional[pd.Timestamp]) -> pd.Timestamp:
    t = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    return (t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")).tz_localize(None)


def _iso(t: pd.Timestamp) -> str:
    return pd.Timestamp(t).isoformat(timespec="seconds") + UTC_SUFFIX


def base_symbol(coin: str, known: Optional[Set[str]] = None) -> str:
    """BTC for "xyz:BTC", "1000PEPE" and "kPEPE"; only a leading k that leaves a known symbol is dropped."""
    c = str(coin).split(":")[-1].upper()
    for p in ("1000000", "1000", "1M"):
        if c.startswith(p) and len(c) > len(p):
            c = c[len(p):]
            break
    if known and c not in known and c.startswith("K") and c[1:] in known:
        c = c[1:]
    return c


def _dex(coin: str) -> Optional[str]:
    return str(coin).split(":")[0] if ":" in str(coin) else None


def _event(kind: str, coin: str, size: float, unit: str, source: Path, now: pd.Timestamp, event_time: pd.Timestamp, key: str, detail: dict) -> dict:
    eid = hashlib.sha1(f"{kind}|{coin}|{key}".encode()).hexdigest()[:16]
    return {"id": eid, "type": kind, "coin": coin, "size": round(float(size), 6), "size_unit": unit, "source": str(source).replace("\\", "/"),
            "detected_at": _iso(now), "event_time": _iso(event_time), "detail": detail}


def _hour_files(root: Path, since: pd.Timestamp, until: pd.Timestamp) -> List[tuple]:
    """(hour, path) of state/<book>/snaps/<day>/<HH>.parquet inside [since, until], oldest first."""
    out = []
    for p in (Path(root) / "snaps").glob("*/*.parquet"):
        try:
            h = pd.Timestamp(f"{p.parent.name} {p.stem}:00")
        except ValueError:
            continue
        if since <= h <= until:
            out.append((h, p))
    return sorted(out)


# ------------------------------------------------------------------------------------------------ tape
class Tape:
    """The last 25 hours of the recorder's ctx rows (time ms, coin, mark, oracle, funding), read once per scan."""

    def __init__(self, root: Path, now: pd.Timestamp) -> None:
        self.d = pd.DataFrame({"time": pd.Series(dtype=float), "coin": pd.Series(dtype=str), "mark": pd.Series(dtype=float), "oracle": pd.Series(dtype=float),
                               "funding": pd.Series(dtype=float), "at": pd.Series(dtype="datetime64[ns]")})
        try:
            from .tape_io import hour_paths, read_path
            paths = hour_paths(Path(root), "ctx")
        except Exception:
            return
        lo = now - pd.Timedelta(hours=25)
        frames = []
        for p in paths:
            try:
                h = pd.Timestamp(f"{p.parent.name} {p.name[:2]}:00")
            except ValueError:
                continue
            if h < lo.floor("h") or h > now:
                continue
            try:
                frames.append(read_path(p, usecols=["time", "coin", "mark", "oracle", "funding"]))
            except Exception:                                          # one unreadable hour is not a reason to read nothing
                continue
        if frames:
            d = pd.concat(frames, ignore_index=True)
            for c in ("time", "mark", "oracle", "funding"):
                d[c] = pd.to_numeric(d[c], errors="coerce")
            d["coin"] = d["coin"].astype(str)
            d["at"] = pd.to_datetime(d["time"], unit="ms")
            self.d = d.dropna(subset=["time"])

    @property
    def coins(self) -> Set[str]:
        return set(self.d["coin"]) if len(self.d) else set()

    def last_hour(self, now: pd.Timestamp) -> pd.DataFrame:
        return self.d[(self.d["at"] > now - pd.Timedelta(hours=1)) & (self.d["at"] <= now)]

    def prior_day(self, now: pd.Timestamp) -> pd.DataFrame:
        return self.d[(self.d["at"] > now - pd.Timedelta(hours=25)) & (self.d["at"] <= now - pd.Timedelta(hours=1))]

    def last_mark(self, now: pd.Timestamp) -> Dict[str, float]:
        d = self.d[(self.d["at"] > now - pd.Timedelta(hours=2)) & (self.d["at"] <= now)].dropna(subset=["mark"])
        return d.sort_values("at").groupby("coin")["mark"].last().to_dict() if len(d) else {}


# ------------------------------------------------------------------------------------------------ detectors (each returns a list of events)
def _book_exits(book: str, state: Path, group: str, frac: float, min_usd: float, coin_usd: float, kind: str, now: pd.Timestamp) -> List[dict]:
    ident = "wallet" if book == "wallet" else "vault"
    col = "cohort" if book == "wallet" else "group"
    hours = _hour_files(state, now - pd.Timedelta(hours=SCAN_WINDOW_H + 2), now)
    out = []
    for (ha, pa), (hb, pb) in zip(hours, hours[1:]):
        if hb < now - pd.Timedelta(hours=SCAN_WINDOW_H) or hb - ha > pd.Timedelta(hours=2):
            continue                                                   # a snapshot pair across a long gap says nothing about when a position went
        a, b = pd.read_parquet(pa), pd.read_parquet(pb)
        a, b = a[a[col] == group], b[b[col] == group]
        read_b = set(b[ident])                                         # a wallet not read in the second hour left no evidence either way
        a = a[(a["coin"] != "") & a[ident].isin(read_b)]
        held_b = b[b["coin"] != ""].set_index([ident, "coin"])["value"]
        per_coin: Dict[str, List[float]] = {}
        for r in a.itertuples():
            before = abs(float(r.value))
            if before < min_usd:
                continue
            nxt = float(held_b.get((getattr(r, ident), r.coin), 0.0))
            after = max(0.0, nxt * np.sign(r.value))                   # a flip to the other side is a full exit of this one
            if before - after >= frac * before:
                per_coin.setdefault(r.coin, []).append(before - after)
        for coin, cuts in per_coin.items():
            if sum(cuts) >= coin_usd:
                side = "long" if (a[(a["coin"] == coin)]["value"].sum() > 0) else "short"
                out.append(_event(kind, coin, sum(cuts), "usd", pb, now, hb + pd.Timedelta(hours=1), f"{hb}", {"holders_exiting": len(cuts), "side": side, "from_hour": str(ha), "to_hour": str(hb)}))
    return out


def detect_wallet_exits(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    return _book_exits("wallet", P["wallet"], "ranked", WALLET_EXIT_FRAC, WALLET_EXIT_MIN_USD, WALLET_EXIT_COIN_USD, "skilled_wallet_exit", now)


def detect_vault_exits(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    return _book_exits("vault", P["vault"], "user", VAULT_EXIT_FRAC, VAULT_EXIT_MIN_USD, VAULT_EXIT_COIN_USD, "vault_exit", now)


def detect_funding_spikes(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    last, prior = tape.last_hour(now).dropna(subset=["funding"]), tape.prior_day(now).dropna(subset=["funding"])
    if not len(last):
        return []
    norm = prior.assign(a=prior["funding"].abs()).groupby("coin")["a"].median()
    out = []
    for coin, g in last.groupby("coin"):
        f = float(g["funding"].median())
        base = max(float(norm.get(coin, 0.0)), FUNDING_BASELINE_FLOOR)
        if abs(f) >= FUNDING_SPIKE_ABS and abs(f) >= FUNDING_SPIKE_MULT * base:
            out.append(_event("funding_spike", coin, abs(f) * 1e4, "bp_per_hour", P["tape"] / "ctx", now, pd.Timestamp(g["at"].max()), f"{coin}|{now.floor('h')}",
                              {"rate_per_hour": f, "side": "longs_pay" if f > 0 else "shorts_pay", "x_normal": round(abs(f) / base, 1)}))
    return out


def detect_oracle_gaps(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    last = tape.last_hour(now).dropna(subset=["mark", "oracle"])
    last = last[(last["mark"] > 0) & (last["oracle"] > 0)]
    out = []
    for coin, g in last.groupby("coin"):
        if len(g) < ORACLE_MIN_ROWS:
            continue
        gap = (g["oracle"] / g["mark"] - 1.0) * 1e4
        m = float(gap.median())
        if abs(m) >= ORACLE_GAP_BP:
            out.append(_event("oracle_gap", coin, abs(m), "bp", P["tape"] / "ctx", now, pd.Timestamp(g["at"].max()), f"{coin}|{now.floor('h')}",
                              {"oracle_above_mark": bool(m > 0), "rows": int(len(g))}))
    return out


def detect_liquidation_clusters(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    out = []
    marks = tape.last_mark(now)
    hours = _hour_files(P["wallet"], now - pd.Timedelta(hours=SCAN_WINDOW_H), now)
    if hours and marks:                                                # (a) positions near liquidation in the newest snapshot
        h, p = hours[-1]
        d = pd.read_parquet(p)
        d = d[(d["coin"] != "") & d["liq"].notna()]
        risk: Dict[str, List[float]] = {}
        for r in d.itertuples():
            m = marks.get(r.coin)
            if not m or m <= 0:
                continue
            near = (r.szi > 0 and 0 < (m - r.liq) / m <= LIQ_NEAR_FRAC) or (r.szi < 0 and 0 < (r.liq - m) / m <= LIQ_NEAR_FRAC)
            if near:
                risk.setdefault(r.coin, []).append(abs(float(r.value)))
        for coin, v in risk.items():
            if sum(v) >= LIQ_CLUSTER_USD:
                out.append(_event("liquidation_cluster", coin, sum(v), "usd", p, now, h + pd.Timedelta(hours=1), f"risk|{coin}|{h}", {"kind": "at_risk", "positions": len(v), "within": LIQ_NEAR_FRAC}))
    f = P["liquidated"]
    if f.exists():                                                     # (b) a day's liquidations that stand out against the coin's own record
        d = pd.read_parquet(f)
        d["time"] = pd.to_datetime(d["time"])
        v = d.pivot_table(index="time", columns="coin", values="daily_notional_liquidated", aggfunc="last").sort_index()
        for day in v.index[v.index >= (now - pd.Timedelta(hours=48)).normalize()]:
            hist = v.loc[(v.index < day) & (v.index >= day - pd.Timedelta(days=30))]
            for coin, x in v.loc[day].dropna().items():
                med = float(hist[coin].median()) if coin in hist and len(hist) else 0.0
                if x >= LIQ_REALIZED_MIN_USD and x >= LIQ_REALIZED_MULT * max(med, 1.0):
                    out.append(_event("liquidation_cluster", coin, float(x), "usd", f, now, day + pd.Timedelta(days=1), f"day|{coin}|{day.date()}", {"kind": "realized_day", "day": str(day.date()), "x_median_day": round(float(x) / max(med, 1.0), 1)}))
    return out


def detect_notices(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    f = P["notices"]
    if not f.exists():
        return []
    d = pd.read_parquet(f)
    d["released"] = pd.to_datetime(d["released"])
    d = d[(d["released"] <= now) & (d["released"] > now - pd.Timedelta(hours=NOTICE_LOOKBACK_H))]
    out = []
    for r in d.itertuples():
        kind = {"delist": "delisting_notice", "tag": "monitoring_tag"}.get(r.kind)
        coin = base_symbol(str(r.coin)[:-4] if str(r.coin).endswith("USDT") else str(r.coin))
        if kind and coin:
            out.append(_event(kind, coin, 1.0, "notice", f, now, r.released, f"{coin}|{r.released}", {"title": str(r.title)[:200], "perp": str(r.coin)}))
    return out


def detect_gates(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    out = []

    def newest_two(kind: str):
        hs = _hour_files_flat(P["gates"] / kind, now - pd.Timedelta(hours=SCAN_WINDOW_H + 2), now)
        return hs[-2:] if len(hs) >= 2 and hs[-1][0] >= now - pd.Timedelta(hours=SCAN_WINDOW_H) else None
    two = newest_two("binance_gates")
    if two:
        (_, pa), (hb, pb) = two
        a, b = pd.read_parquet(pa).drop_duplicates("coin").set_index("coin"), pd.read_parquet(pb).drop_duplicates("coin").set_index("coin")
        for coin in b.index.intersection(a.index):
            shut = [c for c in ("deposit_all", "withdraw_all") if bool(a.at[coin, c]) and not bool(b.at[coin, c])]
            if shut:
                out.append(_event("gate_closed", base_symbol(coin), float(len(shut)), "switches", pb, now, hb, f"{coin}|{hb}", {"closed": shut, "venue": "binance"}))
    two = newest_two("upbit_flags")
    if two:
        (_, pa), (hb, pb) = two
        a, b = pd.read_parquet(pa).set_index("market"), pd.read_parquet(pb).set_index("market")
        flags = [c for c in b.columns if c not in ("market", "at") and b[c].dtype == bool]
        for m in b.index.intersection(a.index):
            new = [c for c in flags if c in a.columns and bool(b.at[m, c]) and not bool(a.at[m, c])]
            if new:
                out.append(_event("exchange_flag", base_symbol(str(m).split("-")[-1]), float(len(new)), "flags", pb, now, hb, f"{m}|{hb}", {"flags": new, "venue": "upbit", "market": str(m)}))
    return out


def _hour_files_flat(folder: Path, since: pd.Timestamp, until: pd.Timestamp) -> List[tuple]:
    out = []
    for p in Path(folder).glob("*/*.parquet"):
        try:
            h = pd.Timestamp(f"{p.parent.name} {p.stem}:00")
        except ValueError:
            continue
        if since <= h <= until:
            out.append((h, p))
    return sorted(out)


def detect_outcome_jumps(P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> List[dict]:
    files = [P["outcomes"] / f"{day}.parquet" for day in sorted({str((now - pd.Timedelta(hours=h)).date()) for h in (0, SCAN_WINDOW_H + 1)})]
    frames = [pd.read_parquet(f, columns=["ts", "outcome", "bid", "ask", "perp", "expiry"]) for f in files if f.exists()]
    if not frames:
        return []
    d = pd.concat(frames, ignore_index=True)
    d["ts"], d["expiry"] = pd.to_datetime(d["ts"]), pd.to_datetime(d["expiry"])
    d["mid"] = (d["bid"] + d["ask"]) / 2.0
    d = d.dropna(subset=["mid", "perp"]).sort_values(["outcome", "ts"])
    d["prev"], d["prev_ts"] = d.groupby("outcome")["mid"].shift(), d.groupby("outcome")["ts"].shift()
    j = d[(d["ts"] > now - pd.Timedelta(hours=SCAN_WINDOW_H)) & (d["ts"] <= now) & d["prev"].notna()]
    out = []
    for r in j.itertuples():
        if abs(r.mid - r.prev) >= OUTCOME_JUMP and not (pd.notna(r.expiry) and r.expiry - r.ts <= pd.Timedelta(hours=OUTCOME_SETTLE_MARGIN_H)):
            out.append(_event("outcome_jump", str(r.perp), abs(r.mid - r.prev), "prob", P["outcomes"] / f"{r.ts.date()}.parquet", now, r.ts, f"{r.outcome}|{r.ts}",
                              {"outcome": int(r.outcome), "from": round(float(r.prev), 4), "to": round(float(r.mid), 4)}))
    return out


DETECTORS: Dict[str, Callable] = {
    "wallet_book": detect_wallet_exits, "vault_book": detect_vault_exits, "funding": detect_funding_spikes, "oracle": detect_oracle_gaps,
    "liquidations": detect_liquidation_clusters, "notices": detect_notices, "gates": detect_gates, "outcomes": detect_outcome_jumps,
}


# ------------------------------------------------------------------------------------------------ links
class Links:
    """Which coins an event's coin is tied to. Built once per scan from the newest wallet and vault snapshots, the sector lists and the tape's coin list."""

    def __init__(self, P: Dict[str, Path], now: pd.Timestamp, tape: Tape) -> None:
        self.holders: Dict[str, Set[str]] = {}                         # coin -> who holds it
        self.held_by: Dict[str, Set[str]] = {}                         # who -> coins
        for key, col in (("wallet", "wallet"), ("vault", "vault")):
            hours = _hour_files(P[key], now - pd.Timedelta(hours=SCAN_WINDOW_H + 24), now)
            if not hours:
                continue
            try:
                d = pd.read_parquet(hours[-1][1])
            except Exception:
                continue
            if "group" in d.columns:
                d = d[~d["group"].isin(SECTOR_BOOKS_GROUPS_EXCLUDED)]
            for who, coin in zip(d[col], d["coin"]):
                if coin:
                    self.holders.setdefault(coin, set()).add(f"{key}:{who}")
                    self.held_by.setdefault(f"{key}:{who}", set()).add(coin)
        self.universe: Set[str] = set(tape.coins) | set(self.holders)
        self.sectors: Dict[str, List[str]] = {}
        try:
            raw = json.loads(Path(P["sectors"]).read_text(encoding="utf-8"))
            self.sectors = {k: [str(s).upper() for s in v] for k, v in raw.items() if isinstance(v, list)}
        except (OSError, ValueError, AttributeError):
            pass
        self.known = {s for v in self.sectors.values() for s in v}
        self.by_base: Dict[str, List[str]] = {}
        for c in self.universe:
            self.by_base.setdefault(base_symbol(c, self.known), []).append(c)

    def of(self, coin: str) -> dict:
        b = base_symbol(coin, self.known)
        score: Counter = Counter()
        for syms in self.sectors.values():                             # same sector: more shared sectors first
            if b in syms:
                for s in syms:
                    for c in self.by_base.get(s, []) if self.universe else [s]:
                        if c != coin:
                            score[c] += 1
        sector = [c for c, _ in sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))][:LINK_CAP]
        co: Counter = Counter()                                        # held together
        for who in self.holders.get(coin, ()):
            for c in self.held_by.get(who, ()):
                if c != coin:
                    co[c] += 1
        books = [c for c, n in sorted(co.items(), key=lambda kv: (-kv[1], kv[0])) if n >= LINK_MIN_COHOLDERS][:LINK_CAP]
        dex = _dex(coin)                                               # shares a builder dex (one deployer, one oracle) or the same underlying on another dex
        same = {c for c in self.universe if c != coin and ((dex and _dex(c) == dex) or base_symbol(c, self.known) == b)}
        oracle = sorted(same)[:LINK_CAP]
        return {"sector": sector, "books": books, "oracle_dex": oracle}


# ------------------------------------------------------------------------------------------------ files
def _day_files(out: Path, since: pd.Timestamp, until: pd.Timestamp) -> List[Path]:
    days = pd.date_range(since.normalize(), until.normalize(), freq="D")
    return [Path(out) / f"{d.date()}.jsonl" for d in days if (Path(out) / f"{d.date()}.jsonl").exists()]


def _read_events(files: Iterable[Path]) -> List[dict]:
    rows = []
    for f in files:
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:                                         # a half-written last line
                continue
            if isinstance(r, dict) and "id" in r:
                rows.append(r)
    return rows


def recent(now: Optional[pd.Timestamp] = None, hours: int = RECENT_H, out: Path = OUT) -> List[dict]:
    """Events detected in the last `hours`, newest first (what /api/shocks serves)."""
    now = _now(now)
    lo = now - pd.Timedelta(hours=hours)
    rows = [r for r in _read_events(_day_files(out, lo, now)) if lo < pd.Timestamp(str(r["detected_at"]).rstrip(UTC_SUFFIX)) <= now]
    return sorted(rows, key=lambda r: (r["detected_at"], r["id"]), reverse=True)


def scan(now: Optional[pd.Timestamp] = None, out: Path = OUT, paths: Optional[Dict[str, Path]] = None) -> dict:
    """Reads the existing records, writes new shock events to <out>/<date>.jsonl. Each source fails alone. Returns counts per source."""
    now = _now(now)
    P = {**PATHS, **(paths or {})}
    P = {k: Path(v) for k, v in P.items()}
    tape = Tape(P["tape"], now)
    report: Dict[str, object] = {}
    found: List[dict] = []
    for name, fn in DETECTORS.items():
        try:
            ev = fn(P, now, tape)
            report[name] = len(ev)
            found += ev
        except Exception as e:                                         # a missing or half-written source is that source's problem only
            report[name] = f"failed: {type(e).__name__}"
    prior = _read_events(_day_files(out, now - pd.Timedelta(hours=72), now))
    seen = {r["id"] for r in prior}
    last_at: Dict[tuple, pd.Timestamp] = {}
    for r in prior:
        k = (r["type"], r["coin"])
        t = pd.Timestamp(str(r["detected_at"]).rstrip(UTC_SUFFIX))
        if k not in last_at or t > last_at[k]:
            last_at[k] = t
    links, fresh = None, []
    for e in sorted(found, key=lambda e: (e["event_time"], e["id"])):
        k = (e["type"], e["coin"])
        cool = pd.Timedelta(hours=COOLDOWN_H.get(e["type"], DEFAULT_COOLDOWN_H))
        if e["id"] in seen or (k in last_at and now - last_at[k] < cool):
            continue
        seen.add(e["id"])
        last_at[k] = now
        if links is None:
            links = Links(P, now, tape)
        e["links"] = links.of(e["coin"])
        e["linked"] = sorted({c for v in e["links"].values() for c in v})
        fresh.append(e)
    if fresh:
        f = Path(out) / f"{now.date()}.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in fresh))
    return {"new": len(fresh), "sources": report}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "recent":
        for e in recent():
            print(e["detected_at"], e["type"], e["coin"], e["size"], e["size_unit"], "->", len(e.get("linked", [])), "linked")
        return
    print(json.dumps(scan(), default=str))


if __name__ == "__main__":
    main()
