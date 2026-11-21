"""Cluster `futures_delist_unwind`: short a coin, BTC-hedged, between Binance's notice that it will delist the coin's USD-M perpetual and the
stated time of that delisting. Registration: docs/pending/triage_futures_delist_unwind.md, written 2026-11-21 from the idea triage
(docs/IDEA_TRIAGE.md, family `futures_delist_unwind`; source ideas `perp_delist_unwind`, `delist_squeeze`) before any event was counted or
any return around one read.

python -m apex.futures_delist fetch                 catalogs 161 and 49 (titles), the bodies of the futures delisting notices, and the
                                                    hourly archive klines and monthly fundingRate files the events and controls need
                                                    (network; cached, a rerun resumes)
python -m apex.futures_delist count                 eligible events by period, the share with no parsable time, the premise checks; reads
                                                    no return; writes reports/futures_delist_count.txt
python -m apex.futures_delist run                   the count, then development (events released 2022-03-01..2024-12-31);
                                                    reports/futures_delist.json
python -m apex.futures_delist run --open-holdout    events released 2025-01-01..2026-09-30, once, only after development passed; recorded
                                                    first in reports/futures_delist_holdout_opened.txt, kept in reports/futures_delist_holdout.json

Why. C204 (warned_short) and C207 (leverage_cut) shorted coins after Binance's warnings and failed on the same control: a hedged short on any
thin coin over the same floor on the same days earned as much. C204 left futures delisting notices out because their 2 to 3 days of warning
were too short for its 14-day daily book. A perpetual delisting is different: every open position on the contract must be closed by a stated
time or Binance settles it, so the holders of the coin's deepest derivatives market and the carry traders long spot and short the perp all
have to act within a few days. That is a forced counterparty. The sign is fixed as short; the opposite is not tried.

The rule (every number a constant below).
  events    catalog 161 titles "Binance Futures Will Delist USDⓈ-M XYZUSDT[, ...] Perpetual Contract(s)" released 2022-01-01 on, one or more
            tickers, 1000/1M prefixes as data.notices.to_perp maps them; COIN-margined, USDC, delivery, pre-market and TradFi contracts out.
            A title naming no ticker is left out and counted. The delisting time is read from the article body (data.notices.cached_detail):
            the time in a sentence about the settlement or closing all positions, else one about the delisting; per ticker the sentence
            naming it, else the article's single such time. None, or more than one, and the ticker is left out and counted.
            Amendment 2026-11-21 (after the PC count's refusal, before any return): both parsers fitted to the real catalog. Titles: the
            older "AKRO and DODO USDT-Margined Contracts" and "RAYUSDT ... Perpetual Futures Contracts" forms, "Will Delist and Update the
            Leverage & Margin Tiers of ...", bare names beside a ticker, and "Multiple" notices, whose tickers are read from the body's
            settlement list. Bodies: text joined within each paragraph (the JSON splits one into several nodes), AM/PM times, the list
            form, and a sentence giving two groups two times.
  eligible  hl_notice.floor_mask on the release day (60 daily bars and a 30-day median of $2M a day, both to the day before). One event per
            coin, its first eligible notice. A spot delisting or monitoring tag on the coin in the 14 days before is flagged, not excluded.
  trade     short the coin's perp at the open of the first full hour after the release (floor to the hour, plus one); out at the open of the
            hour 2 hours before the delisting time (floor of that time minus 2 h), or after 72 hours, whichever is first. A hold under one
            hour is left out and counted. Late: entry and exit one hour later, the same sizes.
  size      hl_more.spike_weights' rule: SPIKE_RISK over the coin's 30-day daily volatility, long BTC at the coin's 90-day daily beta (clipped
            to 0.1..3, 1 if unknown), both from daily bars through the last complete day before the entry. In the daily book a new position
            is scaled, once at its entry, so the open positions' risk stays within broad.RISK_UNIT; the per-event figures are at full risk.
  prices    Binance's 1-hour USD-M archive klines (listing_long's cache, data/listing_long/h1/perp), open-labelled: a position entered at the
            open of hour E earns from E.
  costs     each side: twice hl_multi._net's taker 5 bp plus 2/5/10 bp slippage by liquidity rank on the coin, _net's once on BTC. Double
            cost multiplies both by two (four times _net on the coin).
  funding   as paid on both legs (the short receives the coin's, the BTC long pays BTC's): the settlement record data/funding_raw where it
            covers, else data/universe's day sum pro-rated by hours held (shock_cross.hourly_funding). A leg with neither is charged nothing
            and counted; over 2 % such legs and the run refuses.
  per event -(coin return - beta x BTC return) x size, plus funding, less costs. Statistics pool the events released on the same UTC day
            into their mean, so a batch of coins is one observation.
Controls: (1) C204's: each event's short on another coin over the floor that day with no notice of any kind (tag, spot delisting, leverage
change, futures delisting) within 14 days either side, same hours, sized and costed by its own data; CONTROL_DRAWS draws, each coin fixed by
(SEED, draw, event). (2) the same coin earlier: PLACEBOS start hours drawn from 180 to 30 days before the notice, the same hold and costs.
Research only: no order, no live file.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import re
import zlib
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from . import trials
from .backtest.metrics import deflated_sharpe, probabilistic_sharpe, sharpe
from .broad import RISK_UNIT, TAKER_BP, eligible as broad_eligible
from .data import notices as dn
from .hl_edge import FIRM_VAR_SR
from .hl_more import BETA_DAYS, SPIKE_RISK
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START
from .hl_notice import COST_MULT as COIN_COST_MULT, FLOOR, MIN_AGE, floor_mask
from .portfolio import PORTFOLIO_GATES, block_bootstrap_mdd
from .shock_cross import hourly_funding

NAME = "futures_delist"
REGISTRATION = "docs/pending/triage_futures_delist_unwind.md"
BTC = "BTCUSDT"
CATALOG, NEWS = dn.DELISTING, dn.NEWS                 # 161 is the registered source; 49 is read only to check that premise
FIRST = dn.FIRST                                       # 2022-01-01
HOLD_MAX = pd.Timedelta(hours=72)
EXIT_BEFORE = pd.Timedelta(hours=2)
LATE = pd.Timedelta(hours=1)
BETA_MIN, BETA_CLIP = 60, (0.1, 3.0)                   # spike_weights' rolling(BETA_DAYS, min_periods=60), clip(0.1, 3), fillna(1)
VOL_DAYS, VOL_MIN = 30, 20
BTC_SLIP_FALLBACK = 2.0
MIN_EVENTS = 20
CONTROL_DRAWS = 100
PLACEBOS = 20
PLACEBO_FROM, PLACEBO_TO = pd.Timedelta(days=180), pd.Timedelta(days=30)
QUIET = pd.Timedelta(days=14)
SEED = 20261124
TARGET_VOL = 0.10
MDD_GATE = PORTFOLIO_GATES["mc_mdd_p95"]               # 0.25
REAL_MDD = 0.15
NO_TIME_MAX = 0.5                                      # premise: more than half the notices without a parsable time means the parser is wrong
NO_BARS_MAX = 0.5                                      # premise: more than half the events without archive bars means the archive lacks them
FUNDING_GAP_MAX = 0.02
SPILL = pd.Timedelta(days=1) + HOLD_MAX + 2 * LATE     # the last hour a period's events can read after its last release day
ROWS = dn.ROOT / "futures_delist_rows.json"
FUNDING_RAW = Path("data/funding_raw")
# 2026-11-21, after the PC run refused on 2 of 66 development legs without funding (no return read): `fetch` also reads Binance's monthly
# fundingRate archive (cap_switch's URL and parser, the source data/funding_raw is built from) for every symbol-month the bars need, so the
# settlement record covers the delisted symbols and months data/funding_raw lacks (it starts 2023-01 and holds only data/universe's names).
FUNDING_ARCHIVE = Path("data/futures_delist/funding")
# PROPOSED, NOT IN FORCE (docs/pending/triage_futures_delist_unwind.md, 2026-11-21): a bar with no record whose month the archive has a
# file for, listing settlements but none in that bar, is charged zero because no settlement occurred. A month with no file stays missing.
# Turned on only by the main agent, in a commit that records the amendment, before any return is read.
ZERO_WHEN_ARCHIVE_LISTS_NONE = False
HL_D1 = Path("data/hl/d1")
REPORTS = Path("reports")
OPENED = REPORTS / "futures_delist_holdout_opened.txt"
H = pd.Timedelta(hours=1)


# ------------------------------------------------------------------------------------------------ the title parser
# Fitted 2026-11-21 to the 447 catalog-161 titles the PC fetched (docs/pending/triage_futures_delist_unwind.md, amendment of that date),
# before any return was read. The first parser wanted "USDⓈ-M ... Perpetual" and missed the older and the batch forms.
_FUT_DELIST = re.compile(r"^\s*Binance Futures Will Delist\b(?:\s+and Update the Leverage\s*&\s*Margin Tiers of\b)?", re.I)
_USDSM = re.compile(r"USD(?:Ⓢ|S|T)\s*-?\s*M(?:argined)?\b", re.I)
_COINM = re.compile(r"\bCOIN\s*-?\s*M(?:argined)?\b", re.I)
_MULTIPLE = re.compile(r"\bMultiple\b", re.I)
_TAIL = re.compile(r"\s*\((?:\d{4}-\d{2}-\d{2}(?:\s*&\s*\d{4}-\d{2}-\d{2})*)\)\s*$")
_CONTRACTS = re.compile(r"\b(?:Perpetual\s+)?(?:Futures\s+)?Contracts?\b", re.I)
_SEP = re.compile(r"\s*,\s*(?:and\s+)?|\s*&\s*|\s+and\s+", re.I)
_TOKEN = re.compile(r"^[A-Z0-9]{2,20}$")
_OTHER_QUOTE = re.compile(r"(?:USDC|BUSD|USD)$")
_LOOKS_LIKE = re.compile(r"futures.*delist|delist.*(?:futures|perpetual|margined)", re.I)


def _strip_prefix(base: str) -> str:
    for p in ("1000000", "1000", "1M"):
        if base.startswith(p) and len(base) > len(p) + 1:
            return base[len(p):]
    return base


def parse_title(title: str) -> Tuple[str, List[str]]:
    """(status, USDT tickers as written, e.g. "1000XECUSDT"). status:
      event      a "Binance Futures Will Delist [and Update the Leverage & Margin Tiers of] ..." title naming USDⓈ-M contracts: tickers
                 written XYZUSDT, or bare names beside a USDⓈ-M / USDT-Margined marker ("AKRO and DODO USDT-Margined Contracts"); a
                 USDC, BUSD or COIN-M (XYZUSD) contract named beside them is dropped
      multiple   "... Multiple [USDⓈ-M] Perpetual Contracts": the tickers are read from the body's settlement list
      excluded   COIN-M only, BUSD or USDC only, delivery, quarterly, pre-market, TradFi or stock contracts
      other      any other title (`looks_like` says whether a human should look at it)"""
    m = _FUT_DELIST.search(title)
    if not m:
        return "other", []
    if dn._NOT_CRYPTO.search(title):
        return "excluded", []
    if _MULTIPLE.search(title):
        if _COINM.search(title) and not _USDSM.search(title) and not re.search(r"Multiple Perpetual", title, re.I):
            return "excluded", []
        return "multiple", []
    rest = _TAIL.sub("", title[m.end():])
    rest = _CONTRACTS.sub(" ", rest)
    out: List[str] = []
    coin_m = False
    for part in _SEP.split(rest):
        words = part.split()
        if any(_COINM.fullmatch(w) for w in words):
            coin_m = True                                  # "COIN-M CHZUSD": this and the names after it are coin-margined
        if coin_m and not any(_USDSM.fullmatch(w) for w in words):
            continue
        if any(_USDSM.fullmatch(w) for w in words):
            coin_m = False
        for w in words:
            if _USDSM.fullmatch(w) or _COINM.fullmatch(w) or not _TOKEN.match(w):
                continue
            if w.endswith("USDT"):
                t = w
            elif _OTHER_QUOTE.search(w):
                continue
            else:
                t = w + "USDT"
            if t not in out:
                out.append(t)
    bare_ok = bool(_USDSM.search(title))                   # a bare name counts only beside a USDⓈ-M / USDT-Margined marker
    out = [t for t in out if bare_ok or t in title]
    if out:
        return "event", out
    return ("excluded" if (_COINM.search(title) or re.search(r"BUSD|USDC", title)) else "other"), []


def looks_like(title: str) -> bool:
    return bool(_LOOKS_LIKE.search(title))


# ------------------------------------------------------------------------------------------------ the delisting time from the body
_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})(?:\s*\(?\s*at\s*|\s+|T)(\d{1,2}:\d{2})(?::\d{2})?\s*(AM|PM)?\s*\(?\s*UTC\s*\)?", re.I)
_LEAD_TIME = re.compile(r"^\s*" + _TIME.pattern + r"\s*:", re.I)
_SETTLE = re.compile(r"settle|close all (?:open )?positions", re.I)
_BELOW = re.compile(r"as below|the following|as follows", re.I)
_NOT_THE_CONTRACT = re.compile(r"\bbot\b|arbitrage|copy trading|grid|margin tier|leverage", re.I)
_DELIST_WORD = re.compile(r"delist", re.I)
_SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
_BLOCK_TAGS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "td", "th", "div", "tr"}


def _stamp(d: str, t: str, ampm: str) -> Optional[pd.Timestamp]:
    try:
        ts = pd.Timestamp(f"{d} {t}")
    except ValueError:
        return None
    if ampm:
        ts = ts.replace(hour=ts.hour % 12 + (12 if ampm.upper() == "PM" else 0))
    return ts


def times_in(text: str) -> List[pd.Timestamp]:
    return [t for t in (_stamp(*g) for g in _TIME.findall(text)) if t is not None]


def body_blocks(body: str) -> List[str]:
    """The article's paragraphs and list items, each one string. The JSON tree splits a paragraph into several text nodes (2026-11-21:
    "... delist this contract at " and "2022-05-13 04:00 AM (UTC)" were separate nodes, so the first parser never saw a time beside its
    sentence); text is joined within the innermost block element. An older HTML body is split at its block tags."""
    if not body:
        return []
    try:
        tree = json.loads(body)
    except (ValueError, TypeError):
        parts = re.split(r"(?i)</?(?:p|li|h\d|div|td|th|tr|br)\b[^>]*>", body)
        return [t for t in (re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", x))).strip() for x in parts) if t]

    def text(n) -> str:
        if isinstance(n, dict):
            if n.get("node") == "text":
                return str(n.get("text", ""))
            return "".join(text(c) for c in n.get("child", []) or [])
        if isinstance(n, list):
            return "".join(text(c) for c in n)
        return ""

    def has_block(n) -> bool:
        return isinstance(n, dict) and any(isinstance(c, dict) and (c.get("tag") in _BLOCK_TAGS or has_block(c)) for c in n.get("child", []) or [])

    out: List[str] = []

    def walk(n) -> None:
        if isinstance(n, list):
            for c in n:
                walk(c)
        elif isinstance(n, dict):
            if (n.get("tag") in _BLOCK_TAGS and not has_block(n)) or n.get("node") == "text":   # a stray text node is its own block
                t = re.sub(r"\s+", " ", html.unescape(text(n)).replace("\xa0", " ")).strip()
                if t:
                    out.append(t)
            else:
                walk(n.get("child", []) or [])

    walk(tree)
    return out


def body_sentences(body: str) -> List[str]:
    """Back-compatible name: the blocks, split into sentences."""
    return [x.strip() for b in body_blocks(body) for x in _SENT.split(b) if x.strip()]


def settlement_items(blocks: Sequence[str]) -> List[Tuple[str, pd.Timestamp]]:
    """(the text naming the contracts, their settlement time). Two forms in the real articles:
      prose  "... close all positions and conduct an automatic settlement on the USDⓈ-M A, B and C USDⓈ-M perpetual contracts at T1, and
             D and E ... at T2": each time goes with the text between it and the time before it;
      list   "... conduct an automatic settlement on the following perpetual contract(s) as below:" then lines "T: USDⓈ-M A and B
             Perpetual Contracts", until a line that does not start with a time.
    Sentences about trading bots, leverage and margin tiers, or new positions are not the contract's settlement."""
    out: List[Tuple[str, pd.Timestamp]] = []
    listing = False
    for b in blocks:
        lead = _LEAD_TIME.match(b)
        if listing and lead:
            t = _stamp(*lead.groups()[:3])
            if t is not None:
                out.append((b[lead.end():], t))
            continue
        listing = False
        for snt in _SENT.split(b):
            if not _SETTLE.search(snt) or _NOT_THE_CONTRACT.search(snt):
                continue
            ms = list(_TIME.finditer(snt))
            if not ms:
                listing = listing or bool(_BELOW.search(snt))
                continue
            prev = 0
            for m in ms:
                t = _stamp(*m.groups()[:3])
                if t is not None:
                    out.append((snt[prev:m.start()], t))
                prev = m.end()
    return out


def _names(tk: str) -> List[re.Pattern]:
    base = tk[:-4]
    return [re.compile(rf"\b{re.escape(x)}\b") for x in {tk, base, _strip_prefix(base)}]


def delist_times(blocks: Sequence[str], tickers: Sequence[str]) -> Dict[str, Optional[pd.Timestamp]]:
    """Each ticker's settlement time, or None. The settlement items naming the ticker (as XYZUSDT or its bare name) if they agree on one
    time; else, if the article's settlement items give a single time, that one; failing both, the same two steps on sentences about the
    delisting. More than one time, or none: None."""
    res: Dict[str, Optional[pd.Timestamp]] = {t: None for t in tickers}
    sentences = [x for b in blocks for x in _SENT.split(b)]
    tiers = [settlement_items(blocks),
             [(s, t) for s in sentences if _DELIST_WORD.search(s) and not _NOT_THE_CONTRACT.search(s) for t in times_in(s)]]
    for items in tiers:
        every = {t for _, t in items}
        for tk in tickers:
            if res[tk] is not None:
                continue
            pats = _names(tk)
            mine = {t for seg, t in items if any(p.search(seg) for p in pats)}
            if len(mine) == 1:
                res[tk] = next(iter(mine))
            elif not mine and len(every) == 1:
                res[tk] = next(iter(every))
        if all(v is not None for v in res.values()):
            break
    return res


def body_tickers(blocks: Sequence[str]) -> List[str]:
    """A "Multiple" notice's USDT tickers: those its settlement items name (XYZUSDT; COIN-M XYZUSD and USDC contracts are not matched)."""
    out: List[str] = []
    for seg, _ in settlement_items(blocks):
        for b in dn._USDT.findall(seg):
            if b + "USDT" not in out:
                out.append(b + "USDT")
    return out


def notice_events(rows: Iterable[dict], body: Callable[[str], Optional[str]], columns: Sequence[str]) -> Tuple[pd.DataFrame, dict]:
    """One row per (article, ticker) of the registered title form, with its delisting time (NaT when none) and its perp in `columns`
    (None when not there). Also the tally of what was left out, and the titles a human should see."""
    cols = list(columns)
    tally = {"articles": 0, "event_articles": 0, "articles_no_time": 0, "tickers": 0, "tickers_no_time": 0, "no_ticker": 0, "excluded": 0,
             "bodies_missing": 0}
    review: Dict[str, List[str]] = {"no_ticker": [], "excluded": [], "other_futures_delist_like": [], "no_time": []}
    out = []
    for r in rows:
        released = pd.Timestamp(r["release_ms"], unit="ms")
        if released < FIRST:
            continue
        tally["articles"] += 1
        status, tickers = parse_title(r["title"])
        if status not in ("event", "multiple"):
            if status == "excluded":
                tally[status] += 1
                review[status].append(r["title"])
            elif looks_like(r["title"]):
                review["other_futures_delist_like"].append(r["title"])
            continue
        text = body(r.get("code", ""))
        if text is None:                                   # not on disk: `fetch` has not read it, which is not the parser's failure
            tally["bodies_missing"] += 1
            text = ""
        blocks = body_blocks(text)
        if status == "multiple":
            tickers = body_tickers(blocks)
            if not tickers:
                tally["no_ticker"] += 1
                review["no_ticker"].append(r["title"])
                continue
        tally["event_articles"] += 1
        t = delist_times(blocks, tickers)
        bad = [k for k, v in t.items() if v is None or v <= released]
        tally["tickers"] += len(tickers)
        tally["tickers_no_time"] += len(bad)
        if len(bad) == len(tickers):
            tally["articles_no_time"] += 1
            review["no_time"].append(r["title"])
        for tk in tickers:
            at = t[tk] if tk not in bad else pd.NaT
            out.append({"code": r.get("code", ""), "title": r["title"], "released": released, "ticker": tk,
                        "coin": _strip_prefix(tk[:-4]), "delist_at": at,
                        "sym": tk if tk in cols else dn.to_perp(_strip_prefix(tk[:-4]), cols)})   # 1000XUSDT is not XUSDT
    frame = pd.DataFrame(out, columns=["code", "title", "released", "ticker", "coin", "sym", "delist_at"])
    return frame.sort_values(["released", "ticker"]).reset_index(drop=True), {"tally": tally, "review": review}


def entry_exit(released: pd.Timestamp, delist_at: pd.Timestamp) -> Tuple[pd.Timestamp, pd.Timestamp]:
    """Entry at the open of the first full hour after the release; exit at the open of the hour 2 h before the delisting, at most 72 h on."""
    entry = released.floor("h") + H
    return entry, min((delist_at - EXIT_BEFORE).floor("h"), entry + HOLD_MAX)


def eligible_events(ev: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, notices: Optional[pd.DataFrame]) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """The registered events, in release order, with the reason each other row was left out."""
    elig = floor_mask(P, Q, FLOOR, MIN_AGE)
    left = {"not_in_universe": 0, "no_time": 0, "under_floor": 0, "too_little_warning": 0, "repeat": 0}
    rows, seen = [], set()
    for r in ev.sort_values(["released", "ticker"]).itertuples():
        day = r.released.normalize()
        if r.sym is None or r.sym == BTC or r.sym not in elig.columns:
            left["not_in_universe"] += 1
            continue
        if pd.isna(r.delist_at):
            left["no_time"] += 1
            continue
        if day not in elig.index or not bool(elig.at[day, r.sym]):
            left["under_floor"] += 1
            continue
        entry, exit_ = entry_exit(r.released, r.delist_at)
        if exit_ - entry < H:
            left["too_little_warning"] += 1
            continue
        if r.sym in seen:
            left["repeat"] += 1
            continue
        seen.add(r.sym)
        flag = False
        if notices is not None and len(notices):
            n = notices[(notices["coin"] == r.sym) & notices["kind"].isin(["tag", "delist"])]
            flag = bool(((n["released"] >= r.released - QUIET) & (n["released"] < r.released)).any())
        rows.append({"sym": r.sym, "coin": r.coin, "released": r.released, "day": day, "delist_at": r.delist_at, "entry": entry, "exit": exit_,
                     "hold_h": int((exit_ - entry) / H), "flagged": flag, "title": r.title})
    cols = ["sym", "coin", "released", "day", "delist_at", "entry", "exit", "hold_h", "flagged", "title"]
    return pd.DataFrame(rows, columns=cols), left


def in_period(e: pd.DataFrame, a: str, b: str) -> pd.DataFrame:
    lo, hi = pd.Timestamp(a), pd.Timestamp(b) + pd.Timedelta(days=1)
    return e[(e["released"] >= lo) & (e["released"] < hi)].reset_index(drop=True)


# ------------------------------------------------------------------------------------------------ one trade
class Engine:
    """Daily sizing inputs, liquidity ranks, hourly opens and funding, each read once."""

    def __init__(self, data: dict) -> None:
        self.P, self.Q, self.F = data["P"], data["Q"], data["F"]
        self._opens_fn, self._raw_fn, self._months_fn = data["opens"], data.get("raw"), data.get("funding_months")
        r = np.log(self.P).diff()
        self.dvol = r.rolling(VOL_DAYS, min_periods=VOL_MIN).std()
        self.dvol = self.dvol.where(self.dvol > 0)
        b = r[BTC] if BTC in r else pd.Series(np.nan, index=r.index)
        self.beta = r.rolling(BETA_DAYS, min_periods=BETA_MIN).cov(b).div(b.rolling(BETA_DAYS, min_periods=BETA_MIN).var(), axis=0)
        self.beta = self.beta.clip(*BETA_CLIP)
        self.rank = broad_eligible(self.P, self.Q, 10_000)[1]
        self.elig = floor_mask(self.P, self.Q, FLOOR, MIN_AGE)
        self._o: Dict[str, pd.Series] = {}
        self._f: Dict[str, Tuple[Optional[pd.Series], Optional[pd.Series]]] = {}

    def opens(self, sym: str) -> pd.Series:
        if sym not in self._o:
            s = self._opens_fn(sym)
            s = s if s is not None else pd.Series(dtype=float)
            self._o[sym] = s[~s.index.duplicated(keep="last")].sort_index()
        return self._o[sym]

    def funding(self, sym: str, labels: pd.DatetimeIndex) -> pd.Series:
        if sym not in self._f:
            raw = self._raw_fn(sym) if self._raw_fn is not None else None
            self._f[sym] = (raw, self.F[sym] if sym in self.F else None)
        raw, daily = self._f[sym]
        f = hourly_funding(raw, daily, labels)
        if ZERO_WHEN_ARCHIVE_LISTS_NONE and f.isna().any():
            f = f.where(f.notna() | ~self.archive_lists(sym, labels), 0.0)
        return f

    def archive_lists(self, sym: str, labels: pd.DatetimeIndex) -> pd.Series:
        """True for bars in a month the fundingRate archive has a file for, with at least one settlement (fetched by `fetch`)."""
        have = self._months_fn(sym) if self._months_fn is not None else {}
        return pd.Series([have.get(str(t.to_period("M")), 0) > 0 for t in labels], index=labels)

    def priced(self, sym: str, entry: pd.Timestamp, exit_: pd.Timestamp) -> bool:
        o, b = self.opens(sym), self.opens(BTC)
        return all(t in o.index and np.isfinite(o[t]) and t in b.index and np.isfinite(b[t]) for t in (entry, exit_))

    def sizing(self, sym: str, entry: pd.Timestamp) -> Optional[Tuple[float, float, float, float]]:
        """(size, beta, coin slippage bp, BTC slippage bp) from the daily bar that closed last before the entry."""
        day = entry.floor("D") - pd.Timedelta(days=1)
        if day not in self.dvol.index or sym not in self.dvol.columns:
            return None
        v = self.dvol.at[day, sym]
        if not np.isfinite(v):
            return None
        beta = self.beta.at[day, sym] if sym in self.beta.columns else np.nan
        beta = float(beta) if np.isfinite(beta) else 1.0
        return SPIKE_RISK / float(v), beta, self.slip(sym, entry), self.slip(BTC, entry, BTC_SLIP_FALLBACK)

    def slip(self, sym: str, entry: pd.Timestamp, fallback: float = 10.0) -> float:
        day = entry.floor("D")
        rk = self.rank.at[day, sym] if day in self.rank.index and sym in self.rank.columns else np.nan
        if not np.isfinite(rk):
            return fallback
        return 2.0 if rk <= 20 else 5.0 if rk <= 50 else 10.0

    def trade(self, sym: str, entry: pd.Timestamp, exit_: pd.Timestamp, size: Optional[Tuple[float, float, float, float]] = None,
              cost_mult: float = 1.0) -> Optional[dict]:
        """A BTC-hedged short from the open of `entry` to the open of `exit_`. None without both ends' bars or a volatility. Bars after
        the exit are never read."""
        size = size if size is not None else self.sizing(sym, entry)
        if size is None or exit_ <= entry or not self.priced(sym, entry, exit_):
            return None
        w, beta, slip_c, slip_b = size
        hours = pd.date_range(entry, exit_, freq="h")
        c, b = self.opens(sym).reindex(hours).ffill(), self.opens(BTC).reindex(hours).ffill()
        mark = -w * ((c / c.iloc[0] - 1.0) - beta * (b / b.iloc[0] - 1.0))
        labels = hours[:-1]                                                   # bars held: entry .. exit - 1 h
        fc, fb = self.funding(sym, labels), self.funding(BTC, labels)
        missing = int(fc.isna().any()) + int(fb.isna().any())
        fund = w * fc.fillna(0.0).to_numpy() - w * beta * fb.fillna(0.0).to_numpy()   # the short receives, the BTC long pays
        side = (COIN_COST_MULT * (TAKER_BP + slip_c) * w + (TAKER_BP + slip_b) * w * beta) * 1e-4 * cost_mult
        path = pd.Series(mark.diff().iloc[1:].to_numpy() + fund, index=labels.floor("D")).groupby(level=0).sum()
        for t in (entry.floor("D"), labels[-1].floor("D")):
            path[t] = path.get(t, 0.0) - side
        gross = float(mark.iloc[-1])
        return {"sym": sym, "entry": entry, "exit": exit_, "gross": gross, "funding": float(fund.sum()), "cost": 2 * side,
                "net": gross + float(fund.sum()) - 2 * side, "missing_funding_legs": missing, "path": path.sort_index()}


# ------------------------------------------------------------------------------------------------ statistics
def pooled(nets: Sequence[float], days: Sequence[pd.Timestamp]) -> np.ndarray:
    """Events released on the same UTC day pooled into their mean."""
    if not len(nets):
        return np.zeros(0)
    return pd.Series(list(nets), index=pd.DatetimeIndex(list(days))).groupby(level=0).mean().to_numpy(float)


def _t(x: np.ndarray) -> float:
    return float(x.mean() / (x.std(ddof=1) / math.sqrt(len(x)))) if len(x) > 2 and x.std(ddof=1) > 0 else 0.0


def capped_book(results: List[dict], a: str, b: str) -> Tuple[pd.Series, List[float]]:
    """Daily record of the book: each position scaled once, at its entry, so the open positions' risk stays within RISK_UNIT (every
    position carries SPIKE_RISK at full size; those entering in one hour share what is left equally)."""
    days = pd.date_range(pd.Timestamp(a), pd.Timestamp(b), freq="D")
    open_: List[Tuple[pd.Timestamp, float]] = []
    parts, scales = [], []
    order = sorted(range(len(results)), key=lambda i: results[i]["entry"])
    k = 0
    while k < len(order):
        entry = results[order[k]]["entry"]
        group = [order[j] for j in range(k, len(order)) if results[order[j]]["entry"] == entry]
        k += len(group)
        open_ = [(x, r) for x, r in open_ if x > entry]
        room = RISK_UNIT - sum(r for _, r in open_)
        s = float(np.clip(room / (len(group) * SPIKE_RISK), 0.0, 1.0))
        for i in group:
            parts.append(results[i]["path"] * s)
            open_.append((results[i]["exit"], SPIKE_RISK * s))
            scales.append(s)
    if not parts:
        return pd.Series(0.0, index=days), scales
    rec = pd.concat(parts).groupby(level=0).sum()
    return rec.reindex(days.union(rec.index), fill_value=0.0), scales


def vol_scale(r: pd.Series) -> float:
    sd = float(r.std(ddof=1))
    return TARGET_VOL / (sd * math.sqrt(365)) if sd > 0 else 1.0


def _ev_key(e) -> List[int]:
    return [int(pd.Timestamp(e.released).value // 1_000_000_000), zlib.crc32(str(e.sym).encode())]


def noticed_syms(e, notices: Optional[pd.DataFrame], leverage: Optional[pd.DataFrame], futures: pd.DataFrame) -> set:
    """Coins with a notice of any kind released within QUIET either side of the event's release."""
    out = set()
    lo, hi = e.released - QUIET, e.released + QUIET
    for f in (notices, leverage, futures):
        if f is not None and len(f):
            out |= set(f.loc[(f["released"] >= lo) & (f["released"] <= hi), "sym" if "sym" in f.columns else "coin"].dropna())
    return out


def control_pool(eng: Engine, e, exclude: set) -> List[str]:
    if e.day not in eng.elig.index:
        return []
    row = eng.elig.loc[e.day]
    return sorted(s for s in row.index[row.fillna(False).to_numpy(bool)] if s != e.sym and s != BTC and s not in exclude)


def control_pick(pool: Sequence[str], e, draw: int) -> Optional[str]:
    """Control 1's coin for one event in one draw, from (SEED, draw, the event's release and coin) alone: the same whatever else is run."""
    if not pool:
        return None
    return pool[int(np.random.default_rng([SEED, draw, *_ev_key(e)]).integers(len(pool)))]


def placebo_starts(e) -> List[pd.Timestamp]:
    lo, hi = (e.released - PLACEBO_FROM).ceil("h"), (e.released - PLACEBO_TO).floor("h")
    n = int((hi - lo) / H) + 1
    rng = np.random.default_rng([SEED, 2, *_ev_key(e)])
    return [lo + int(k) * H for k in rng.choice(n, size=min(PLACEBOS, n), replace=False)]


def measure(eng: Engine, ev: pd.DataFrame, a: str, b: str, notices, leverage, futures: pd.DataFrame, scale: Optional[float] = None,
            draws: int = CONTROL_DRAWS) -> dict:
    """Every statistic the bar reads, on the events released in [a, b]."""
    ev = in_period(ev, a, b)
    base, late, double, kept = [], [], [], []
    for e in ev.itertuples():
        size = eng.sizing(e.sym, e.entry)
        r = eng.trade(e.sym, e.entry, e.exit, size)
        if r is None:
            continue
        r["day"], r["flagged"] = e.day, e.flagged
        base.append(r)
        kept.append(e)
        lt = eng.trade(e.sym, e.entry + LATE, e.exit + LATE, size)
        late.append(lt["net"] if lt is not None else np.nan)
        double.append(eng.trade(e.sym, e.entry, e.exit, size, cost_mult=2.0)["net"])
    days = [r["day"] for r in base]
    x = pooled([r["net"] for r in base], days)
    lt_ok = [i for i, v in enumerate(late) if np.isfinite(v)]
    xl = pooled([late[i] for i in lt_ok], [days[i] for i in lt_ok])
    xd = pooled(double, days)
    c1 = []
    excl = [noticed_syms(e, notices, leverage, futures) for e in kept]
    pools = [control_pool(eng, e, ex) for e, ex in zip(kept, excl)]
    for d in range(draws):
        nets, ds = [], []
        for e, pool in zip(kept, pools):
            sym = control_pick(pool, e, d)
            if sym is None:
                continue
            r = eng.trade(sym, e.entry, e.exit)
            if r is not None:
                nets.append(r["net"])
                ds.append(e.day)
        if nets:
            c1.append(float(pooled(nets, ds).mean()))
    c2_vals, c2_days, c2_n = [], [], 0
    for e in kept:
        vals = [r["net"] for r in (eng.trade(e.sym, t, t + (e.exit - e.entry)) for t in placebo_starts(e)) if r is not None]
        c2_n += len(vals)
        if vals:
            c2_vals.append(float(np.mean(vals)))
            c2_days.append(e.day)
    c2 = pooled(c2_vals, c2_days)
    rec, scales = capped_book(base, a, b)
    scale = vol_scale(rec) if scale is None else scale
    s = rec * scale
    eq = (1 + s).cumprod()
    c1a = np.array(c1)
    legs = 2 * len(base)
    miss = sum(r["missing_funding_legs"] for r in base)
    rd = lambda v: None if v is None or not np.isfinite(v) else round(float(v), 6)
    return {"period": [a, b], "events": int(len(ev)), "priced": len(base), "unpriced": int(len(ev) - len(base)), "release_days": int(len(x)),
            "flagged": int(sum(bool(r["flagged"]) for r in base)), "mean_hold_h": rd(np.mean([(r["exit"] - r["entry"]) / H for r in base])) if base else None,
            "mean_net": rd(x.mean()) if len(x) else None, "t": round(_t(x), 3),
            "mean_net_unpooled": rd(np.mean([r["net"] for r in base])) if base else None,
            "mean_gross": rd(np.mean([r["gross"] for r in base])) if base else None,
            "mean_funding": rd(np.mean([r["funding"] for r in base])) if base else None,
            "mean_cost": rd(np.mean([r["cost"] for r in base])) if base else None,
            "late_mean_net": rd(xl.mean()) if len(xl) else None, "double_cost_mean_net": rd(xd.mean()) if len(xd) else None,
            "control_other_coins": {"draws": int(len(c1a)), "seed": SEED, "mean": rd(c1a.mean()) if len(c1a) else None,
                                    "sd": rd(c1a.std(ddof=1)) if len(c1a) > 1 else None},
            "control_same_coin_earlier": {"events": int(len(c2_vals)), "placebos": c2_n, "mean": rd(c2.mean()) if len(c2) else None},
            "book": {"days": int(len(rec)), "scale_to_10pct_vol": round(scale, 6), "sharpe": round(sharpe(rec, 365), 3),
                     "max_dd_at_10pct_vol": round(float((1 - eq / eq.cummax()).max()), 4) if len(eq) else 0.0,
                     "mc95_dd_at_10pct_vol": round(float(block_bootstrap_mdd(s, block=20).get("mdd_p95", 1.0)), 4),
                     "positions_cut_by_the_cap": int(sum(v < 1 for v in scales)),
                     "psr": round(probabilistic_sharpe(rec), 3), "dsr": round(deflated_sharpe(rec, trials.REGISTRY_TRIALS, FIRM_VAR_SR), 3),
                     "trials": int(trials.REGISTRY_TRIALS)},
            "funding": {"legs": legs, "legs_without_funding": miss},
            "events_list": [{"sym": r["sym"], "entry": str(r["entry"]), "exit": str(r["exit"]), "net": round(r["net"], 6)} for r in base]}


def passes(m: dict, development: bool) -> dict:
    mu, c1, c2 = m["mean_net"], m["control_other_coins"], m["control_same_coin_earlier"]
    cond = {"mean_net_above_0_t_at_least_2": mu is not None and mu > 0 and m["t"] >= 2.0,
            "above_other_coins_mean_plus_2sd": mu is not None and c1["mean"] is not None and c1["sd"] is not None and mu > c1["mean"] + 2 * c1["sd"],
            "above_same_coin_earlier_mean": mu is not None and c2["mean"] is not None and mu > c2["mean"],
            "late_above_0": m["late_mean_net"] is not None and m["late_mean_net"] > 0,
            "double_cost_above_0": m["double_cost_mean_net"] is not None and m["double_cost_mean_net"] > 0,
            f"mc95_dd_under_{MDD_GATE}": m["book"]["mc95_dd_at_10pct_vol"] < MDD_GATE,
            f"max_dd_under_{REAL_MDD}": m["book"]["max_dd_at_10pct_vol"] < REAL_MDD}
    if development:
        cond = {f"at_least_{MIN_EVENTS}_events": m["priced"] >= MIN_EVENTS, **cond}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": m["book"]["dsr"], "dsr_trials": m["book"]["trials"],
            "firm_dsr_gate_met": bool(m["book"]["dsr"] > PORTFOLIO_GATES["dsr"])}


# ------------------------------------------------------------------------------------------------ the count and the premises (no return)
def prepare(data: dict) -> dict:
    """Parse, check the premises, pick the events. Reads titles, bodies, daily bars and the presence of hourly bars; no return."""
    rows = [r for r in data["rows"] if pd.Timestamp(r["release_ms"], unit="ms") >= FIRST]
    main = [r for r in rows if r.get("catalog") == CATALOG]
    other = [r for r in rows if r.get("catalog") == NEWS]
    P = data["P"]
    ev, info = notice_events(main, data["body"], P.columns)
    premise: Dict[str, object] = {}
    refuse: List[str] = []
    if info["tally"]["event_articles"] == 0:
        refuse.append(f"catalog {CATALOG} holds no title of the form 'Binance Futures Will Delist USDⓈ-M ... Perpetual' since {FIRST.date()}: "
                      "the registered source is wrong or empty (was `fetch` run?)")
    main_keys = {(r["title"], r["release_ms"]) for r in main}
    elsewhere = [r["title"] for r in other if parse_title(r["title"])[0] in ("event", "multiple") and (r["title"], r["release_ms"]) not in main_keys]
    premise["futures_delist_titles_only_in_catalog_49"] = len(elsewhere)
    if elsewhere:
        refuse.append(f"{len(elsewhere)} futures delisting notices are in catalog {NEWS} and not in {CATALOG} (first: {elsewhere[0]!r}): the "
                      "registration names 161 only, so it must be amended before any return is read")
    if info["tally"]["bodies_missing"]:
        refuse.append(f"{info['tally']['bodies_missing']} notice bodies are not in data/notices/bodies: run `python -m apex.futures_delist fetch`")
    n_art = info["tally"]["event_articles"]
    share = info["tally"]["articles_no_time"] / n_art if n_art else 0.0
    premise["share_of_notices_without_a_parsable_time"] = round(share, 4)
    if n_art and share > NO_TIME_MAX:
        refuse.append(f"{share:.0%} of the notices give no parsable delisting time: the body parser does not fit these articles")
    elig, left = eligible_events(ev, P, data["Q"], data.get("notices"))
    eng = Engine(data)
    has = [eng.priced(e.sym, e.entry, e.exit) and eng.priced(e.sym, e.entry + LATE, e.exit + LATE) for e in elig.itertuples()]
    elig = elig.assign(bars=has)
    no_bars = float(1 - np.mean(has)) if len(has) else 0.0
    premise["share_of_events_without_archive_bars"] = round(no_bars, 4)
    if len(has) and no_bars > NO_BARS_MAX:
        refuse.append(f"{no_bars:.0%} of eligible events have no Binance 1-hour archive bar at entry or exit: the archive does not keep these "
                      "delisted symbols here (or `fetch` was not run)")
    elig, dropped = drop_unfunded(elig, eng, data.get("funding_months"))
    left["no_funding_anywhere"] = len(dropped)
    hl = data.get("hl_coins")
    hl_share = None
    if hl is not None and len(elig):
        hl_share = round(float(np.mean([(("k" + e.coin) if e.sym.startswith("1000") else e.coin) in hl for e in elig.itertuples()])), 4)
    return {"events": ev, "eligible": elig, "left_out": left, "parse": info, "premise": premise, "refuse": refuse, "engine": eng,
            "hyperliquid_listed_share": hl_share, "funding_months": data.get("funding_months"), "dropped_no_funding": dropped}


def drop_unfunded(elig: pd.DataFrame, eng: "Engine", months_fn: Optional[Callable[[str], Dict[str, int]]]) -> Tuple[pd.DataFrame, List[dict]]:
    """Amendment 2026-11-21 (the main agent's decision, before any return was read): an event one of whose legs has no funding record from
    any source for its whole hold, with the fundingRate archive fetched for every month of the hold and having no file for any of them, is
    dropped from the event book and so from both controls, which are drawn per event. It is listed by name. A leg with a partial gap, or a
    month not yet fetched, is not dropped: it counts toward the 2 % refusal as before. Nothing is charged zero."""
    if months_fn is None or not len(elig):
        return elig, []
    keep, dropped = [], []
    for e in elig.itertuples():
        gone = None
        if e.bars:
            labels = pd.date_range(e.entry, e.exit - H, freq="h")
            months = sorted({str(t.to_period("M")) for t in labels})
            for sym in (e.sym, BTC):
                fetched = months_fn(sym)
                if eng.funding(sym, labels).isna().all() and all(fetched.get(m) == 0 for m in months):
                    raw = eng._f[sym][0]
                    gone = {"sym": e.sym, "leg": sym, "released": str(e.released), "entry": str(e.entry), "exit": str(e.exit),
                            "bars": int(len(labels)), "archive_months": {m: 0 for m in months},
                            "settlement_record_starts": None if raw is None or not len(raw) else str(raw.index.min())}
                    break
        keep.append(gone is None)
        if gone is not None:
            dropped.append(gone)
    return elig[keep].reset_index(drop=True), dropped


def count_of(prep: dict, a: str, b: str) -> dict:
    e = in_period(prep["eligible"], a, b)
    ready = e[e["bars"]] if len(e) else e
    by_year = {str(k): int(v) for k, v in ready.groupby(ready["released"].dt.year).size().items()} if len(ready) else {}
    return {"period": [a, b], "eligible": int(len(e)), "with_bars": int(len(ready)), "release_days": int(ready["day"].nunique()) if len(ready) else 0,
            "flagged": int(ready["flagged"].sum()) if len(ready) else 0, "by_year": by_year,
            "median_hold_h": float(ready["hold_h"].median()) if len(ready) else None}


def write_count(reports: Path, prep: dict, counts: Dict[str, dict], now: pd.Timestamp) -> Path:
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / "futures_delist_count.txt"
    info = prep["parse"]
    lines = [f"{NAME} count {now.isoformat(timespec='seconds')} (titles, bodies, daily bars and the presence of hourly bars; no return read)",
             "parse: " + json.dumps(info["tally"]), "left out: " + json.dumps(prep["left_out"]), "premises: " + json.dumps(prep["premise"]),
             f"hyperliquid-listed share of eligible events (reported, not gated): {prep['hyperliquid_listed_share']}"]
    for k, c in counts.items():
        lines.append(f"{k}: " + json.dumps(c))
    for d in prep.get("dropped_no_funding", []):
        lines.append(f"dropped, no funding record anywhere for its whole hold (amendment 2026-11-21): {json.dumps(d)}")
    for per, (a, b) in (("development", (DEV_START, DEV_END)), ("holdout", (HOLD_START, HOLD_END))):
        legs, miss, which = funding_gaps(prep, a, b)
        lines.append(f"funding, {per}: {miss} of {legs} legs lack a record for some bar of their hold")
        lines += [f"  {json.dumps(w)}" for w in which]
    if prep["refuse"]:
        lines += ["REFUSED:"] + [f"  {x}" for x in prep["refuse"]]
    lines.append("parsed sample (release, ticker, delisting time, symbol):")
    for r in prep["events"].head(25).itertuples():
        lines.append(f"  {r.released}  {r.ticker:14s} {r.delist_at}  {r.sym}  | {r.title}")
    for k, v in info["review"].items():
        if v:
            lines.append(f"{k} ({len(v)}):")
            lines += [f"  {t}" for t in v[:40]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ------------------------------------------------------------------------------------------------ data
def fetch_funding_month(sym: str, month: str, get: Optional[Callable[[str], bytes]] = None, root: Path = FUNDING_ARCHIVE) -> str:
    """One month of Binance's fundingRate archive for one symbol, parsed by cap_switch.parse_csv (the parser data/funding_raw is built
    with), stored as root/<SYM>/<YYYY-MM>.parquet with the same columns (t, rate). A 404 (the archive has no file for that month) is
    stored as an empty month so a rerun does not ask again, and so the count can say "the archive has none" rather than "not fetched"."""
    import io
    import urllib.error
    import zipfile
    from . import cap_switch
    from .data.cross import _get
    path = root / sym / f"{month}.parquet"
    if path.exists():
        return "kept"
    try:
        raw = (get or _get)(cap_switch.URL.format(s=sym, m=month))
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            d = cap_switch.parse_csv(z.read(z.namelist()[0]))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        d = pd.DataFrame({"t": pd.Series(dtype="datetime64[ns]"), "rate": pd.Series(dtype=float)})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    d.to_parquet(tmp, index=False)
    tmp.replace(path)
    return "done" if len(d) else "none"


def archive_months(sym: str, root: Path = FUNDING_ARCHIVE) -> Dict[str, int]:
    """Months fetched from the fundingRate archive for the symbol: settlements in each (0: the archive has no file for that month)."""
    folder = root / sym
    return {f.stem: len(pd.read_parquet(f)) for f in sorted(folder.glob("*.parquet"))} if folder.exists() else {}


def _frame_series(d: pd.DataFrame) -> pd.Series:
    return pd.Series(d["rate"].to_numpy(float), index=pd.to_datetime(d["t"]))


def _raw_reader(root: Path = FUNDING_RAW, archive: Path = FUNDING_ARCHIVE) -> Callable[[str], Optional[pd.Series]]:
    """The settlement record: data/funding_raw and the fetched archive months together, one row per settlement (both come from the same
    archive files and parser, so a settlement in both is the same row; it is kept once)."""
    def read(sym: str) -> Optional[pd.Series]:
        parts = []
        f = root / f"{sym}.parquet"
        if f.exists():
            parts.append(_frame_series(pd.read_parquet(f)))
        folder = archive / sym
        if folder.exists():
            parts += [_frame_series(pd.read_parquet(m)) for m in sorted(folder.glob("*.parquet"))]
        parts = [x for x in parts if len(x)]
        if not parts:
            return None
        s = pd.concat(parts).sort_index()
        return s[~s.index.floor("s").duplicated(keep="last")]
    return read


def load_data() -> dict:
    """Everything from disk. Nothing here reaches the network: bodies come from data/notices/bodies (`fetch` fills it)."""
    from . import listing_long as ll
    from .broad import load_universe
    missing = [str(p) for p in (ROWS, dn.ROOT / "notices.parquet", Path("data/universe")) if not p.exists()]
    if missing:
        raise FileNotFoundError("missing: " + ", ".join(missing) + " (run `python -m apex.data.notices`, `python -m apex.futures_delist fetch`)")
    rows = json.loads(ROWS.read_text(encoding="utf-8"))
    bodies = dn.ROOT / "bodies"

    def body(code: str) -> Optional[str]:
        p = bodies / f"{code}.json"
        return p.read_text(encoding="utf-8") if p.exists() else None

    P, Q, F = load_universe(start="2021-01-01")
    notices = pd.read_parquet(dn.ROOT / "notices.parquet")
    lev_p = dn.ROOT / "leverage.parquet"
    leverage = pd.read_parquet(lev_p) if lev_p.exists() else None
    bars = ll.Bars()
    hl = {p.stem for p in HL_D1.glob("*.parquet")} if HL_D1.exists() else None
    return {"rows": rows, "body": body, "P": P, "Q": Q, "F": F, "notices": notices, "leverage": leverage,
            "opens": lambda s: bars.opens("perp", s), "raw": _raw_reader(), "funding_months": archive_months, "hl_coins": hl}


def cut(data: dict, last_release: str) -> dict:
    """A period's inputs: releases to `last_release`, daily bars to that day, hourly bars and funding to SPILL after it, notices to QUIET
    after it (the control's exclusion looks 14 days ahead). Nothing later is read."""
    day = pd.Timestamp(last_release)
    hour = day + SPILL
    d = dict(data)
    d["rows"] = [r for r in data["rows"] if pd.Timestamp(r["release_ms"], unit="ms") < day + pd.Timedelta(days=1)]
    for k in ("P", "Q", "F"):
        d[k] = data[k][data[k].index <= day]
    for k in ("notices", "leverage"):
        if data.get(k) is not None:
            d[k] = data[k][data[k]["released"] <= day + pd.Timedelta(days=1) + QUIET]
    opens, raw = data["opens"], data.get("raw")
    d["opens"] = lambda s: (lambda x: x[x.index <= hour] if x is not None else None)(opens(s))
    d["raw"] = (lambda s: (lambda x: None if x is None else x[x.index <= hour])(raw(s))) if raw is not None else None
    return d


def fetch(get_page: Callable[[int, int], dict] = dn._page, detail: Callable[[str], str] = dn.cached_detail, kline_get: Optional[Callable] = None,
          threads: int = 8, funding_get: Optional[Callable[[str], bytes]] = None) -> dict:
    """Network. Titles of catalogs 161 and 49; bodies of the 161 notices of the registered form; then every hourly archive month the
    events, their late versions and both controls need (listing_long's month cache). Reads no return."""
    from concurrent.futures import ThreadPoolExecutor
    from . import listing_long as ll
    rows = [dict(r, catalog=CATALOG) for r in dn.fetch(CATALOG, get_page)] + [dict(r, catalog=NEWS) for r in dn.fetch(NEWS, get_page)]
    ROWS.parent.mkdir(parents=True, exist_ok=True)
    ROWS.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    for r in rows:
        if r["catalog"] == CATALOG and parse_title(r["title"])[0] in ("event", "multiple") and pd.Timestamp(r["release_ms"], unit="ms") >= FIRST:
            detail(r["code"])
    data = load_data()
    prep = prepare({**data, "opens": lambda s: pd.Series(dtype=float)})
    eng, elig = prep["engine"], prep["eligible"]
    futures = prep["events"]
    need = set()

    def span(sym: str, a: pd.Timestamp, b: pd.Timestamp) -> None:
        for m in ll.months_for(a, b):
            need.add((sym, m))
            need.add((BTC, m))

    for e in elig.itertuples():
        span(e.sym, e.entry, e.exit + LATE)
        span(e.sym, e.released - PLACEBO_FROM, e.released - PLACEBO_TO + (e.exit - e.entry))
        pool = control_pool(eng, e, noticed_syms(e, data.get("notices"), data.get("leverage"), futures))
        for d in range(CONTROL_DRAWS):
            if pool:
                span(control_pick(pool, e, d), e.entry, e.exit)
    kw = {"get": kline_get} if kline_get is not None else {}
    with ThreadPoolExecutor(threads) as ex:
        done = list(ex.map(lambda k: ll.fetch_month("perp", k[0], k[1], **kw), sorted(need)))
        fund = list(ex.map(lambda k: fetch_funding_month(k[0], k[1], funding_get), sorted(need)))
    tally = {x: done.count(x) for x in set(done)}
    ftally = {x: fund.count(x) for x in set(fund)}
    print(f"{NAME} fetch: {len(rows)} titles, {len(elig)} eligible events, {len(need)} symbol-months; bars {tally}; funding {ftally}", flush=True)
    return {"titles": len(rows), "eligible": int(len(elig)), "months": len(need), "tally": tally, "funding": ftally}


# ------------------------------------------------------------------------------------------------ the run
def _opened_before(opened: Path) -> bool:
    return opened.exists() and NAME in opened.read_text(encoding="utf-8").split()


def _note_opened(opened: Path, now: pd.Timestamp) -> None:
    opened.parent.mkdir(parents=True, exist_ok=True)
    with open(opened, "a", encoding="utf-8") as f:
        f.write(f"{NAME} {now.isoformat(timespec='seconds')}\n")


def _write(res: dict, reports: Path) -> None:
    reports.mkdir(parents=True, exist_ok=True)
    p = reports / f"{NAME}.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    if "holdout" in res:
        (reports / f"{NAME}_holdout.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written {p}", flush=True)


def funding_gaps(prep: dict, a: str, b: str) -> Tuple[int, int, List[dict]]:
    """(legs, legs without a funding record for some bar of their hold, what each such leg lacks) for the period's events with bars:
    presence only, no return. A missing leg says which bars lack a record, the settlement record's span, whether data/universe has the
    days, and what the fundingRate archive gave for each month of the hold (settlements, 0 for no file, absent if not fetched)."""
    eng, e = prep["engine"], in_period(prep["eligible"], a, b)
    months_fn = prep.get("funding_months")
    legs, out = 0, []
    for r in (e[e["bars"]] if len(e) else e).itertuples():
        labels = pd.date_range(r.entry, r.exit - H, freq="h")
        for sym in (r.sym, BTC):
            legs += 1
            f = eng.funding(sym, labels)
            if not f.isna().any():
                continue
            raw, daily = eng._f[sym]
            gap = labels[f.isna().to_numpy()]
            months = sorted({str(t.to_period("M")) for t in labels})
            fetched = months_fn(sym) if months_fn is not None else {}
            out.append({"sym": sym, "event": r.sym, "entry": str(r.entry), "exit": str(r.exit), "bars": int(len(labels)), "bars_missing": int(len(gap)),
                        "first_missing": str(gap[0]), "last_missing": str(gap[-1]),
                        "settlement_record": None if raw is None or not len(raw) else [str(raw.index.min()), str(raw.index.max())],
                        "universe_days_missing": sorted({str(t.date()) for t in gap if daily is None or not np.isfinite(daily.get(t.normalize(), np.nan))}),
                        "archive_months": {m: fetched.get(m, "not fetched") for m in months},
                        "closed_by_the_proposed_zero_rule": bool(eng.archive_lists(sym, gap).all())})
    return legs, len(out), out


def _gap_refusal(prep: dict, a: str, b: str) -> Optional[str]:
    legs, miss, which = funding_gaps(prep, a, b)
    for w in which:
        print(f"{NAME}: leg without funding: {json.dumps(w)}", flush=True)
    if legs and miss / legs > FUNDING_GAP_MAX:
        names = ", ".join(f"{w['sym']} ({w['event']} {w['entry'][:10]}, {w['bars_missing']} of {w['bars']} bars, archive {w['archive_months']})" for w in which)
        return (f"refused: {miss} of {legs} legs have no funding record in data/funding_raw, the fetched fundingRate archive or data/universe "
                f"(over {FUNDING_GAP_MAX:.0%}): {names}. If the archive shows no file for those months, it has no funding for them; "
                "run `fetch` if a month says 'not fetched'. No return was read")
    return None


def run(open_holdout: bool = False, load: Callable[[], dict] = load_data, reports: Path = REPORTS, opened: Optional[Path] = None,
        now: Optional[pd.Timestamp] = None, draws: int = CONTROL_DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    opened = opened if opened is not None else OPENED
    res: dict = {"study": NAME, "ran": now.isoformat(timespec="seconds"), "registration": REGISTRATION,
                 "periods": {"development": [DEV_START, DEV_END], "holdout": [HOLD_START, HOLD_END]},
                 "rule": {"floor": FLOOR, "max_hold_h": 72, "exit_before_h": 2, "spike_risk": SPIKE_RISK, "draws": draws},
                 "trials_now": trials.REGISTRY_TRIALS, "holdout_status": "locked"}
    try:
        full = load()
    except FileNotFoundError as e:
        res["status"] = f"refused: {e}"
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    data = cut(full, DEV_END)
    prep = prepare(data)
    cnt = count_of(prep, DEV_START, DEV_END)
    res["count"], res["premise"], res["left_out"], res["parse"] = {"development": cnt}, prep["premise"], prep["left_out"], prep["parse"]["tally"]
    res["dropped_no_funding"] = prep["dropped_no_funding"]
    for d in prep["dropped_no_funding"]:
        print(f"{NAME}: dropped, no funding record anywhere for its whole hold: {d['sym']} (leg {d['leg']}, released {d['released']})", flush=True)
    write_count(reports, prep, {"development": cnt}, now)
    print(f"{NAME} count, development: {json.dumps(cnt)}", flush=True)
    if prep["refuse"]:
        res["status"] = "refused: " + " | ".join(prep["refuse"])
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    if cnt["with_bars"] < MIN_EVENTS:
        res["status"] = f"too few: {cnt['with_bars']} development events, under {MIN_EVENTS}; no trial result"
        print(f"{NAME}: {res['status']}", flush=True)
        _write(res, reports)
        return res
    gap = _gap_refusal(prep, DEV_START, DEV_END)
    if gap:
        res["status"] = gap
        print(f"{NAME}: {gap}", flush=True)
        _write(res, reports)
        return res
    dev = measure(prep["engine"], prep["eligible"], DEV_START, DEV_END, data.get("notices"), data.get("leverage"), prep["events"], draws=draws)
    dv = passes(dev, development=True)
    res["development"], res["development_bar"], res["status"] = dev, dv, "development run"
    print(f"{NAME} development: {dev['priced']} events on {dev['release_days']} days, mean net {dev['mean_net']} t {dev['t']}, late "
          f"{dev['late_mean_net']}, double {dev['double_cost_mean_net']}, controls {dev['control_other_coins']['mean']} "
          f"(sd {dev['control_other_coins']['sd']}) / {dev['control_same_coin_earlier']['mean']}", flush=True)
    print(f"{NAME} development {'PASSES' if dv['pass'] else 'FAILS'}: {json.dumps(dv['conditions'])}", flush=True)
    if open_holdout:
        if _opened_before(opened):
            res["holdout_status"] = f"refused: opened before ({opened})"
        elif not dv["pass"]:
            res["holdout_status"] = "refused: development did not pass, so the holdout stays locked and is not recorded as opened"
        else:
            hdata = cut(full, HOLD_END)
            hprep = prepare(hdata)
            res["holdout_dropped_no_funding"] = [d for d in hprep["dropped_no_funding"] if pd.Timestamp(d["released"]) >= pd.Timestamp(HOLD_START)]
            gap = _gap_refusal(hprep, HOLD_START, HOLD_END)
            if hprep["refuse"] or gap:
                res["holdout_status"] = "refused before opening, not recorded as opened: " + " | ".join(hprep["refuse"] + ([gap] if gap else []))
            else:
                _note_opened(opened, now)
                hold = measure(hprep["engine"], hprep["eligible"], HOLD_START, HOLD_END, hdata.get("notices"), hdata.get("leverage"),
                               hprep["events"], scale=dev["book"]["scale_to_10pct_vol"], draws=draws)
                hv = passes(hold, development=False)
                res["holdout"], res["holdout_bar"], res["holdout_status"] = hold, hv, "opened"
                print(f"{NAME} HOLDOUT {HOLD_START}..{HOLD_END} (opened once): {'SURVIVES' if hv['pass'] else 'FAILS'} {json.dumps(hv['conditions'])}. "
                      "A pass earns a forward paper record on Hyperliquid at most; any live change needs the owner's go.", flush=True)
        print(f"{NAME}: holdout {res['holdout_status']}", flush=True)
    _write(res, reports)
    return res


def run_count(load: Callable[[], dict] = load_data, reports: Path = REPORTS, now: Optional[pd.Timestamp] = None) -> dict:
    """Both periods' event counts and the premise checks; reads no return."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    prep = prepare(cut(load(), HOLD_END))
    counts = {"development": count_of(prep, DEV_START, DEV_END), "holdout": count_of(prep, HOLD_START, HOLD_END)}
    path = write_count(reports, prep, counts, now)
    print(path.read_text(encoding="utf-8"), flush=True)
    return {"counts": counts, "refuse": prep["refuse"], "premise": prep["premise"]}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["fetch", "count", "run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", NAME],
                    help="the research queue passes its reading name after it: 'futures_delist holdout futures_delist'")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        fetch()
    elif a.cmd == "count":
        run_count()
    else:
        run(open_holdout=bool(a.open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
