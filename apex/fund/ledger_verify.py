"""Checks the forward ledger and recomputes every number in it: python apex/fund/ledger_verify.py state/ledger [--online]

Standard library only, and nothing else from APEX, so whoever is handed the ledger folder can read this one file and run it.
It checks, and the exit code is 1 if any check fails:
  1. the chain: each line names the hash of the line before it, so no line can be changed, dropped or inserted without breaking every later one
  2. the numbers: each book's positions, fills, funding, borrow and equity, recomputed from the prices, rates and books written beside them
  3. the inputs: every archived input a line names, in inputs/, decompressed and hashed
  4. the anchors: each line's hash, time-stamped by DigiCert's and Sectigo's public RFC 3161 services and by OpenTimestamps calendars, which later
     put it into a Bitcoin block. A time counts only once verified: an RFC 3161 signature by openssl against this machine's trusted roots, or a
     Bitcoin block by --online. A time read but not verified is reported apart and fails the check.
--online also fetches Hyperliquid's public funding history and hourly candles, and checks the rates, the settlement prices, each book's funding
payments and the prices it traded at against them.

Funding and borrow are modelled, not account cash flows: the venue's published rate on the units held, each settlement priced at the close of its
own hour's public candle (the oracle price it really uses has no public history), and the venue's USDC borrow rate on cash short of spot plus margin.

A position earns from the line that sets it to the next one. An interval is proven only when both its lines are covered in time by a verified
time-stamp; otherwise it could have been written after seeing part of what it earned. Return, Sharpe and the days counted use proven intervals
only, and any failed check rules out a CANDIDATE verdict. Since 2026-11-18 (HL_EDGE 95) an unproven interval's LOSS still counts in the drawdown
and the worst day (its gain does not), so leaving a bad stretch unstamped cannot hide it; and a book with more than 5 % of its intervals unproven
gets the verdict UNPROVEN instead of a pass. A new book joins a running ledger by a "registry" line (HL_EDGE ESTATE_LEDGER task 34): it can only
ADD a book that is not there yet, never change a registered one, it carries the code hashes of that moment, and the new book starts at that
line with the registered equity and no positions, so nothing before it is counted for it. The first line is pinned: genesis.json beside the ledger holds line 0's hash, written on the first
verify that finds none, and a ledger whose line 0 differs from it fails, so the chain cannot be rebuilt from a new start.

Fills lines (audit Y11, 2026-11-21): with state/ledger/fills.json present, the writer also appends, after each hour line, one "fills" line that
records what the books that trade did, in the same chain and under the same time-stamps. A file source (a runner's journal or fills file) starts
with a pin, the sha256 of its bytes so far, then each record copies the whole lines added since, so the chain holds the file byte for byte from
its start on. A venue source (the
testnet or mainnet account) holds the account's fills, funding and transfers as Hyperliquid lists them for (from_ms, to_ms], and the account's
state when it was read. Each source's records must follow on from the last one with nothing left out (a file from the byte, an account from the
millisecond, the last record ended at) and no fill may appear twice; --online fetches each account's history again and compares it row by row.
A file the runner itself changed after it was recorded starts again with a new pin and "changed" saying so: reported, not a failure, as the
ledger still holds what the file said before.

--held FILE (audit Y10): a head kept by someone else, as "seq hash" lines, the "Newest line" this prints, or an older copy of ledger.jsonl. Every
held line must be in this chain with the same hash, so a ledger cut back, started again or forked fails against what they kept.
"""
from __future__ import annotations

import argparse
import datetime as dt
import errno
import gzip
import hashlib
import json
import importlib.util
import math
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

FIRST_PREV = "0" * 64
GENESIS = "genesis.json"       # line 0's hash, pinned on the first verify (HL_EDGE 95)
UNPROVEN_MAX = 0.05            # more than this share of a book's intervals unproven: verdict UNPROVEN (HL_EDGE 95)
LATE_S = 15 * 60
EARLY_S = 2 * 60               # stamped before its own time: the line claims a later time than it was written, which could leave a settlement out
TOL = 1e-6                     # dollars on a 10,000 book: far under a cent, far over float noise
SPOT_PREFIX = "spot:"
INFO = "https://api.hyperliquid.xyz/info"
VENUE_INFO = {"mainnet": INFO, "testnet": "https://api.hyperliquid-testnet.xyz/info"}      # the accounts a fills line may record (audit Y11)
ACCOUNT_TYPES = {"fills": "userFillsByTime", "funding": "userFunding", "transfers": "userNonFundingLedgerUpdates"}
FILLS_SERVED = 10_000                                      # Hyperliquid serves an account's most recent fills only, this many
ACCOUNT_PAGES = 60                                         # pages of one history read; far past any hour's fills
OTS_MAGIC = b"\x00OpenTimestamps\x00\x00Proof\x00\xbf\x89\xe2\xe8\x84\xe8\x92\x94"
OTS_PENDING = bytes.fromhex("83dfe30d2ef90c8e")
OTS_BITCOIN = bytes.fromhex("0588960d73d71901")
BLOCK_APIS = ("https://blockstream.info/api", "https://mempool.space/api")
Z90 = 1.6449


def is_builder(coin: str) -> bool:
    """A builder market such as xyz:TSLA, which has its own fees and its own price list."""
    return ":" in coin and not coin.startswith(SPOT_PREFIX)


def line_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def dumps(obj: dict) -> bytes:
    """The one way a line is written, so the same content always has the same hash."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def ts(iso: str) -> float:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


# ------------------------------------------------------------------------------------------------ the accounting
def fractions(kind: str, body: Optional[dict], fade: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """A book's targets file, as fractions of equity per market. core: hl_core's file as written. stack: twice its carry and one whole hedge unit, with the
    weekend legs on top, as apex/live/stack_exec.stack_targets does."""
    if not body:
        return {}
    if kind == "band":                                     # a trend book's legs as fractions of equity: {"legs": {coin: fraction}} (task 34, bayes_band)
        return {c: float(w) for c, w in (body.get("legs") or {}).items() if float(w) != 0.0}
    hedge = body.get("hype_sleeve") or {}
    k = 2.0 if kind == "stack" else 1.0
    out = {c: k * float(w) for c, w in (body.get("binance_sleeve_perps") or {}).items()}
    for c, w in (fade or {}).items():
        out[c] = out.get(c, 0.0) + float(w)
    spot = float(hedge.get("spot_HYPE") or 0.0)
    if kind == "stack":
        spot, perp = (1.0, -1.0) if spot > 0 else (0.0, 0.0)
    else:
        perp = float(hedge.get("perp_HYPE") or 0.0)
    out["HYPE"] = out.get("HYPE", 0.0) + perp
    out[SPOT_PREFIX + "HYPE"] = spot
    return {c: w for c, w in out.items() if w != 0.0}


def to_trade(fracs: Dict[str, float], applied: Dict[str, float], band: float) -> List[str]:
    """A market is traded when its target enters, leaves, or moves by at least the band, as the paper runner does. Otherwise its units stay as they are."""
    out = []
    for c in sorted(set(fracs) | set(applied)):
        new, old = fracs.get(c, 0.0), applied.get(c, 0.0)
        if new != old and (new == 0.0 or old == 0.0 or abs(new - old) >= band):
            out.append(c)
    return out


def fee_bp(coin: str, reg: dict, growth: Dict[str, bool]) -> float:
    f = reg["fees_bp"]
    if coin.startswith(SPOT_PREFIX):
        return f["spot"]
    if is_builder(coin):
        return f["builder_growth"] if growth.get(coin) else f["builder"]
    return f["perp"]


def walk(levels: List[List[str]], qty: float) -> Tuple[float, bool]:
    """Average price for qty taken from the book's levels, best first. A book too thin for it prices the rest at its worst level, and says so."""
    left, paid = qty, 0.0
    for px, sz in levels:
        take = min(left, float(sz))
        paid += take * float(px)
        left -= take
        if left <= 0:
            return paid / qty, False
    if not levels:
        return float("nan"), True
    return (paid + left * float(levels[-1][0])) / qty, True


def step(prev: dict, t0: str, t1: str, inp: dict, fracs: Dict[str, float], reg: dict, borrow_apr0: float) -> dict:
    """One book over one interval. prev: equity, units, marks, applied. The units held over (t0, t1] earn their price change and pay the venue's
    hourly funding at each settlement inside it; then the book trades to its targets at t1, at prices walked through the books read at t1."""
    hours = (ts(t1) - ts(t0)) / 3600.0
    mids = {c: float(v) for c, v in inp["mids"].items()}
    units, marks = dict(prev["units"]), dict(prev["marks"])
    e0 = prev["equity"]
    lo, hi = ts(t0) * 1000, ts(t1) * 1000
    price = funding = 0.0
    stale, at_mid = [], 0
    spot_value = margin = 0.0
    for c in sorted(units):
        q, m0 = units[c], marks[c]
        if c.startswith(SPOT_PREFIX):
            spot_value += q * m0
        else:
            margin += abs(q * m0) / reg["perp_leverage"]
        m1 = mids.get(c)
        if m1 is None:
            stale.append(c)
            m1 = m0
        price += q * (m1 - m0)
        if not c.startswith(SPOT_PREFIX):                  # each settlement at its own hour's price; "mid" marks one priced at the line's mid, no candle
            for t, r, px, src in inp["funding"].get(c, []):
                if lo < t <= hi:
                    funding -= q * float(px) * float(r)
                    at_mid += src != "candle"
        marks[c] = m1
    borrowed = max(0.0, spot_value + margin - e0)
    borrow = borrowed * borrow_apr0 * hours / 8760.0
    e1 = e0 + price + funding - borrow
    applied = dict(prev["applied"])
    fills, cost = [], 0.0
    growth = inp.get("growth", {})
    for c in to_trade(fracs, applied, reg["band"]):
        m1 = mids.get(c)
        if m1 is None:                                       # no price, no trade: it is tried again next hour
            stale.append(c)
            continue
        want = fracs.get(c, 0.0) * e1 / m1
        dq = want - units.get(c, 0.0)
        if dq == 0.0:
            applied[c] = fracs.get(c, 0.0)
            continue
        book = inp.get("l2", {}).get(c) or [[], []]
        side = book[1] if dq > 0 else book[0]               # asks to buy, bids to sell
        if side and book[0] and book[1]:                    # the walk's distance from the book's own mid, put on the mark, as the two are read seconds apart
            vwap, thin = walk(side, abs(dq))
            px, src = m1 + vwap - (float(book[0][0][0]) + float(book[1][0][0])) / 2, "book"
        else:
            slip = reg["flat_slip_bp"]["spot" if c.startswith(SPOT_PREFIX) else "perp"]
            px, thin, src = m1 * (1 + math.copysign(slip, dq) * 1e-4), False, "flat"
        fb = fee_bp(c, reg, growth)
        c_cost = dq * (px - m1) + abs(dq) * px * fb * 1e-4
        cost += c_cost
        fills.append({"coin": c, "qty": dq, "mid": m1, "px": px, "fee_bp": fb, "cost": c_cost, "src": src, "thin": thin})
        units[c] = want
        marks[c] = m1
        applied[c] = fracs.get(c, 0.0)
        if units[c] == 0.0:
            units.pop(c)
        if applied[c] == 0.0:
            applied.pop(c)
    marks = {c: marks[c] for c in units}
    return {"hours": hours, "price": price, "funding": funding, "borrowed": borrowed, "borrow": borrow, "cost": cost, "equity": e1 - cost,
            "units": units, "marks": marks, "applied": applied, "fills": fills, "stale": sorted(set(stale)), "funding_at_mid": at_mid}


def start_book(reg: dict) -> dict:
    return {"equity": reg["equity"], "units": {}, "marks": {}, "applied": {}}


# ------------------------------------------------------------------------------------------------ reading and recomputing
def read(folder: Path) -> Tuple[List[bytes], List[str]]:
    p = Path(folder) / "ledger.jsonl"
    raw = p.read_bytes() if p.exists() else b""
    problems = []
    if raw and not raw.endswith(b"\n"):
        problems.append("the ledger ends in a part-written line")
    return [x for x in raw.split(b"\n") if x], problems


def close(a: float, b: float) -> bool:
    return abs(a - b) <= TOL + 1e-9 * abs(b)


def same(stored, mine) -> bool:
    if isinstance(mine, float) or isinstance(stored, float):
        return isinstance(stored, (int, float)) and isinstance(mine, (int, float)) and close(float(stored), float(mine))
    if isinstance(mine, dict):
        return isinstance(stored, dict) and set(stored) == set(mine) and all(same(stored[k], mine[k]) for k in mine)
    if isinstance(mine, list):
        return isinstance(stored, list) and len(stored) == len(mine) and all(same(s, m) for s, m in zip(stored, mine))
    return stored == mine


def _replace_retry(src: Path, dst: Path, tries: int = 40, wait_s: float = 0.05) -> None:
    try:
        from .. import fsutil as _fs
    except ImportError:
        _fs = None
    if _fs is not None:
        _fs.replace_retry(src, dst, tries=tries, wait_s=wait_s)
        return
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait_s * (1 + i // 10))


def _write_whole(path: Path, data: bytes) -> None:
    p = Path(path)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _replace_retry(tmp, p)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def pin_genesis(folder: Path, hashes: List[str], entries: List[dict], write: bool = True) -> List[str]:
    """The ledger must start from the line 0 pinned in <folder>/genesis.json. With no pin yet, the first verify of a ledger whose line 0 is the
    registration writes it (write=False only reads). Returns the problems."""
    p = Path(folder) / GENESIS
    if not hashes:
        return []
    try:
        present = p.exists() or p.is_symlink()
    except OSError:
        return [f"{GENESIS} is not readable, so the first line cannot be checked against its pin"]
    if present:
        try:
            pin = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(pin, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError):
            return [f"{GENESIS} is not readable, so the first line cannot be checked against its pin"]
        if pin.get("hash") != hashes[0]:
            return [f"line 0 is not the genesis pinned in {GENESIS} ({str(pin.get('hash'))[:16]}...): the chain was started again"]
        return []
    if write and entries and entries[0].get("kind") == "genesis":
        payload = json.dumps({"hash": hashes[0], "t": entries[0].get("t"),
                              "pinned": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}, indent=1).encode("utf-8")
        _write_whole(p, payload)
    return []


KINDS = ("core", "stack", "band")
BOOK_KEYS = ("kind", "targets", "registered", "band", "rule")


class Path_(list):
    """A book's equity path. seqs: the line number of each point, so proven() finds each point's own time-stamp even when a book joined later by a
    registry line, or another registry line sits between two of its points. A plain list stands for line i at point i."""

    def __init__(self, first: tuple, seq: int = 0):
        super().__init__([first])
        self.seqs = [seq]

    def add(self, point: tuple, seq: int) -> None:
        self.append(point)
        self.seqs.append(seq)


def hours_only(entries: List[dict]) -> List[dict]:
    """The registration and the hour lines, without registry lines, which hold no prices: the funding and price checks pair each hour with the next hour."""
    return [e for e in entries if e.get("kind") not in ("registry", "fills")]


def registry_problems(e: dict, reg: dict) -> List[str]:
    """What a registry line may do: add books that are not registered yet. Nothing else, so fees, bands, rules and old books cannot be changed by one."""
    out = []
    change = e.get("change")
    if not isinstance(change, dict) or set(change) != {"add_books"} or not isinstance(change["add_books"], dict) or not change["add_books"]:
        return [f"line {e['seq']}: a registry line may only add books"]
    if not isinstance(e.get("code"), dict) or not e["code"]:
        out.append(f"line {e['seq']}: a registry line must carry the code hashes of that moment")
    if not e.get("reason"):
        out.append(f"line {e['seq']}: a registry line must say why")
    if "inputs" in e or "books" in e:
        out.append(f"line {e['seq']}: a registry line holds no prices or positions")
    for name, spec in change["add_books"].items():
        if name in reg["books"]:
            out.append(f"line {e['seq']}: book {name} is already registered and cannot be changed")
        if not isinstance(spec, dict) or any(k not in spec for k in BOOK_KEYS) or spec.get("kind") not in KINDS:
            out.append(f"line {e['seq']}: book {name} is not a complete registration")
            continue
        try:
            ok = all(math.isfinite(float(spec["band"][k])) for k in ("annual", "vol")) and float(spec["band"]["vol"]) > 0 and float(spec["rule"]["max_dd"]) > 0
        except (TypeError, ValueError, KeyError):
            ok = False
        if not ok:
            out.append(f"line {e['seq']}: book {name} has no usable band or rule")
    return out


def replay(folder: Path, pin: bool = True) -> dict:
    """The chain and every number. Returns the lines, the recomputed equity path of each book, and every problem found. pin: check line 0
    against genesis.json (and write it when absent)."""
    lines, problems = read(folder)
    entries, hashes, prev_hash = [], [], FIRST_PREV
    for i, raw in enumerate(lines):
        try:
            e = json.loads(raw)
        except ValueError:
            problems.append(f"line {i}: not JSON")
            break
        if e.get("seq") != i:
            problems.append(f"line {i}: numbered {e.get('seq')}")
        if e.get("prev") != prev_hash:
            problems.append(f"line {i}: does not follow the line before it")
        if entries and ts(e["t"]) <= ts(entries[-1]["t"]):
            problems.append(f"line {i}: its time is not after the line before it")
        prev_hash = line_hash(raw)
        entries.append(e)
        hashes.append(prev_hash)
    if not entries:
        return {"entries": [], "hashes": [], "paths": {}, "problems": problems + ["the ledger is empty"], "registry": {}, "sources": {}}
    if entries[0].get("kind") != "genesis":
        problems.append("line 0 is not the registration")
    if pin:
        genesis_path = Path(folder) / GENESIS
        try:
            problems += pin_genesis(folder, hashes, entries)
        except OSError as exc:
            try:
                present = genesis_path.exists() or genesis_path.is_symlink()
            except OSError:
                present = True
            read_only = isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (errno.EROFS, errno.EACCES, errno.EPERM)
            if present or not read_only:
                problems.append(f"{GENESIS} could not be verified ({type(exc).__name__}): {exc}")
    reg = json.loads(json.dumps(entries[0].get("registry", {})))
    sources: Dict[str, dict] = {}
    books = {b: start_book(reg) for b in reg.get("books", {})}
    paths = {b: Path_((entries[0]["t"], reg["equity"], None)) for b in books}
    starts: Dict[str, str] = {}                               # a book added by a registry line steps from that line, not from the hour before it
    apr0, t0 = 0.0, entries[0]["t"]
    for e in entries[1:]:
        if e.get("kind") == "registry":
            bad = registry_problems(e, reg)
            problems += bad
            if not bad:
                for b, spec in e["change"]["add_books"].items():
                    reg["books"][b] = spec
                    books[b] = start_book(reg)
                    paths[b] = Path_((e["t"], reg["equity"], None), e["seq"])
                    starts[b] = e["t"]
            continue
        if e.get("kind") == "fills":                           # what the trading books did: checked for continuity, not part of any book's numbers
            problems += fills_problems(e, sources)
            continue
        inp = e.get("inputs", {})
        for b, spec in reg["books"].items():
            got = e.get("books", {}).get(b)
            tgt = inp.get("targets", {}).get(b, {})
            fr = fractions(spec["kind"], tgt.get("body"), tgt.get("fade")) if tgt.get("body") is not None else dict(books[b]["applied"])
            if got is None:
                problems.append(f"line {e['seq']}: no record for {b}")
                continue
            if not same(got.get("fracs"), fr):
                problems.append(f"line {e['seq']} {b}: its targets are not what its targets file says")
            mine = step(books[b], starts.pop(b, t0), e["t"], inp, fr, reg, apr0)
            for k in ("hours", "price", "funding", "borrowed", "borrow", "cost", "equity", "units", "applied", "fills", "stale", "funding_at_mid"):
                if not same(got.get(k), mine[k]):
                    problems.append(f"line {e['seq']} {b}: {k} does not recompute")
            books[b] = mine
            paths[b].add((e["t"], mine["equity"], mine), e["seq"])
        apr0, t0 = float(inp.get("borrow_apr", 0.0)), e["t"]
    return {"entries": entries, "hashes": hashes, "paths": paths, "problems": problems, "registry": reg, "sources": sources}


# ------------------------------------------------------------------------------------------------ fills lines (audit Y11)
def row_key(kind: str, r: dict) -> str:
    """What makes two reads of a history row the same row: the venue's own fields, so a field it adds later is not a change."""
    if kind == "fills":
        return json.dumps([r.get(k) for k in ("time", "coin", "px", "sz", "side", "dir", "oid", "tid", "fee", "closedPnl", "hash")])
    return json.dumps([r.get("time"), r.get("hash"), r.get("delta")], sort_keys=True)     # the whole delta: transfer types differ in their fields


def account_rows(fetch: Callable, venue: str, kind: str, address: str, t0: int, t1: int, pages: int = ACCOUNT_PAGES) -> List[dict]:
    """Every row of one kind of an account's history in (t0, t1], oldest first. fetch(venue, body) is one read of that venue's public info
    endpoint. Paged by time (the venue returns the oldest rows from startTime first); a page that brings nothing new ends it."""
    body = {"type": ACCOUNT_TYPES[kind], "user": address, "endTime": int(t1), **({"aggregateByTime": False} if kind == "fills" else {})}
    rows, seen, start = [], set(), int(t0) + 1
    for _ in range(pages):
        page = fetch(venue, {**body, "startTime": start})
        if not isinstance(page, list):
            raise ValueError(f"the {kind} answer is not a list")
        new = 0
        for r in page:
            k = row_key(kind, r)
            if k not in seen and t0 < int(r["time"]) <= t1:
                seen.add(k)
                rows.append(r)
                new += 1
        if not page or not new:
            return sorted(rows, key=lambda r: int(r["time"]))
        start = max(int(r["time"]) for r in page)          # inclusive: rows in that same millisecond come again and are dropped as repeats
    raise ValueError(f"the {kind} history needed more than {pages} pages")


def is_address(a) -> bool:
    """An account address as the venue knows them: 0x and 40 hex digits. Anything else would be read as an empty history."""
    return isinstance(a, str) and len(a) == 42 and a.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in a[2:])


def _text(rec: dict) -> bytes:
    return str(rec.get("text", "")).encode("utf-8", "surrogateescape")


def fills_problems(e: dict, sources: Dict[str, dict]) -> List[str]:
    """One fills line against what the lines before it recorded. sources is updated in place: per file source the bytes recorded since its
    first byte; per account the window it reached and every row seen."""
    seq, out = e.get("seq"), []
    if not isinstance(e.get("sources"), dict) or not e["sources"] or "books" in e or "inputs" in e:
        return [f"line {seq}: a fills line holds sources and nothing else"]
    if not isinstance(e.get("code"), dict) or not e["code"]:
        out.append(f"line {seq}: a fills line must carry the code hashes of that moment")
    line_ms = ts(e["t"]) * 1000
    for name, rec in sorted(e["sources"].items()):
        old = sources.get(name)
        if not isinstance(rec, dict):
            out.append(f"line {seq} {name}: not a record")
            continue
        if "file" in rec:
            if not all(isinstance(rec.get(k), int) and not isinstance(rec.get(k), bool) for k in ("from", "to")) or not isinstance(rec.get("text"), str):
                out.append(f"line {seq} {name}: a file record needs from, to and text")
                continue
            if not (0 <= rec["from"] <= rec["to"]):
                out.append(f"line {seq} {name}: invalid byte range {rec['from']} to {rec['to']}")
                continue
            try:
                raw = _text(rec)
            except UnicodeEncodeError:
                out.append(f"line {seq} {name}: its text is not bytes the writer could have read")
                continue
            if rec["to"] - rec["from"] != len(raw) or (raw and not raw.endswith(b"\n")):
                out.append(f"line {seq} {name}: its text is not the whole lines from byte {rec['from']} to {rec['to']}")
            if old is not None and "file" not in old:
                out.append(f"line {seq} {name}: was an account, now a file")
                continue
            if "pin" in rec:                                   # a start: the file's bytes so far, held by their hash; what follows is recorded whole
                if raw or not isinstance(rec["pin"], str) or len(rec["pin"]) != 64:
                    out.append(f"line {seq} {name}: a start pins the file by its hash and holds no text")
                if old is not None and not rec.get("changed"):
                    out.append(f"line {seq} {name}: starts again without saying the file changed")
                sources[name] = {"file": rec["file"], "pin_to": rec["from"], "pin": rec["pin"], "text": bytearray(raw), "to": rec["to"],
                                 "records": (old or {}).get("records", 0) + 1, "lines": [seq],
                                 "changed": (old or {}).get("changed", []) + ([seq] if old is not None else [])}
                continue
            if old is None:
                out.append(f"line {seq} {name}: a file's first record must pin what came before it")
            elif rec["file"] != old["file"] or rec["from"] != old["to"]:
                out.append(f"line {seq} {name}: does not follow on from byte {old['to']} of {old['file']}: part of the file is left out")
            else:
                old["text"] += raw
                old["to"] = rec["to"]
                old["records"] += 1
                old["lines"].append(seq)
        elif "venue" in rec:
            if rec.get("venue") not in VENUE_INFO or not is_address(rec.get("address")) or not all(isinstance(rec.get(k), int) for k in ("from_ms", "to_ms")) \
                    or not all(isinstance(rec.get(k), list) for k in ACCOUNT_TYPES):
                out.append(f"line {seq} {name}: an account record needs venue, address, from_ms, to_ms and its {', '.join(ACCOUNT_TYPES)}")
                continue
            if not rec["from_ms"] < rec["to_ms"] <= line_ms:
                out.append(f"line {seq} {name}: its window does not end by the line's own time")
            if old is None:
                old = sources[name] = {"venue": rec["venue"], "address": rec["address"], "from_ms": rec["from_ms"], "to_ms": rec["from_ms"],
                                       "rows": {k: {} for k in ACCOUNT_TYPES}, "records": 0, "lines": []}
            if "venue" not in old or (old["venue"], old["address"].lower()) != (rec["venue"], rec["address"].lower()):
                out.append(f"line {seq} {name}: names another account than its earlier records")
                continue
            if rec["from_ms"] != old["to_ms"]:
                out.append(f"line {seq} {name}: does not follow on from {old['to_ms']}: the account's history in between is left out")
            for kind in ACCOUNT_TYPES:
                for r in rec[kind]:
                    try:
                        t, k = int(r["time"]), row_key(kind, r)
                    except (TypeError, ValueError, KeyError, AttributeError):
                        out.append(f"line {seq} {name}: a {kind} row with no time")
                        continue
                    if not rec["from_ms"] < t <= rec["to_ms"]:
                        out.append(f"line {seq} {name}: a {kind} row at {t} is outside its window")
                    if k in old["rows"][kind]:
                        out.append(f"line {seq} {name}: a {kind} row at {t} was recorded before")
                    old["rows"][kind][k] = r
            old["to_ms"] = max(old["to_ms"], rec["to_ms"])
            old["records"] += 1
            old["lines"].append(seq)
        else:
            out.append(f"line {seq} {name}: neither a file nor an account")
    return out


def file_matches(src: dict, raw: bytes) -> bool:
    """A file as it is now still starts with what the ledger holds of it: the bytes pinned by their hash at its start, then every byte recorded."""
    n = src["pin_to"]
    return len(raw) >= src["to"] and hashlib.sha256(raw[:n]).hexdigest() == src["pin"] and raw[n:src["to"]] == src["text"]


def check_files(sources: Dict[str, dict], root: Path) -> List[str]:
    """Each recorded file, read under root as it is now, against what the ledger holds: whoever is shown a runner's journal can see it is the one
    that was recorded, and where it was changed afterwards."""
    out = []
    for name, src in sorted(sources.items()):
        if "file" not in src:
            continue
        p = Path(root) / src["file"]
        if not p.exists():
            out.append(f"{name}: {src['file']} is not under {root}")
        elif not file_matches(src, p.read_bytes()):
            out.append(f"{name}: {src['file']} no longer starts with the {src['to']:,} bytes the ledger holds of it")
    return out


def account_info(venue: str, body: dict, pause: float = 0.7, tries: int = 6, sleep: Callable[[float], None] = time.sleep) -> object:
    """A read of a venue's public info endpoint for an account's history, a 429 or server error waited out as info() does. Reads only.
    Mainnet goes through info() itself, which meters the rate limit shared with the hourly tasks; the testnet has its own."""
    if venue == "mainnet":
        return info(body, pause=pause, tries=tries, sleep=sleep)
    for i in range(tries):
        sleep(pause)
        try:
            return json.loads(_http(VENUE_INFO[venue], body))
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and i < tries - 1:
                sleep(30 * (i + 1))
                continue
            raise


def check_accounts(sources: Dict[str, dict], fetch: Callable = None, unchecked: Optional[List[str]] = None) -> List[str]:
    """Each account's whole recorded span read again from the venue: a row the venue has that the ledger left out, or one the ledger has that
    the venue does not, fails. The venue serves only an account's most recent fills (10,000 at the time of writing): older ones cannot be
    checked here and are left out of the comparison. A history the venue does not answer for is not a failure of the ledger: it goes into
    unchecked (when given) and is printed apart, so a testnet outage cannot rule out a registered book's verdict."""
    fetch = fetch or account_info
    out = []
    for name, src in sorted(sources.items()):
        if "venue" not in src or src["to_ms"] <= src["from_ms"]:
            continue
        for kind in ACCOUNT_TYPES:
            try:
                got = {row_key(kind, r): r for r in account_rows(fetch, src["venue"], kind, src["address"], src["from_ms"], src["to_ms"], pages=100_000)}
            except urllib.error.HTTPError as e:                # the venue refused the question itself: not an outage, a problem
                if e.code == 429 or e.code >= 500:
                    if unchecked is not None:
                        unchecked.append(f"{name}: its {kind} could not be read from the venue (HTTP {e.code}), so it is not checked online")
                else:
                    out.append(f"{name}: the venue refused to list its {kind} (HTTP {e.code})")
                continue
            except (OSError, ValueError, KeyError, TypeError) as e:
                if unchecked is not None:
                    unchecked.append(f"{name}: its {kind} could not be read from the venue ({type(e).__name__}), so it is not checked online")
                continue
            mine = src["rows"][kind]
            oldest = min((int(r["time"]) for r in got.values()), default=None)
            capped = kind == "fills" and len(got) >= FILLS_SERVED                # the venue stopped serving older fills: those cannot be checked
            for k, r in mine.items():
                if k not in got and not (capped and int(r["time"]) < oldest):
                    out.append(f"{name}: a {kind} row at {r['time']} is in the ledger but not in the venue's history")
            for k, r in got.items():
                if k not in mine:
                    out.append(f"{name}: the venue lists a {kind} row at {r['time']} that the ledger left out")
    return out


def held_heads(path: Path) -> List[Tuple[int, str]]:
    """The heads someone else kept: an older ledger.jsonl (each of its lines), or text with "seq hash" pairs, such as the "Newest line" line."""
    raw = Path(path).read_bytes()
    if raw.lstrip().startswith(b"{"):
        raw = raw[:raw.rfind(b"\n") + 1]                       # a copy taken mid-write: its part-written last line is no head
        return [(i, line_hash(x)) for i, x in enumerate(y for y in raw.split(b"\n") if y)]
    return [(int(m.group(1)), m.group(2)) for m in re.finditer(r"(\d+)\D{1,12}?([0-9a-f]{64})", raw.decode("utf-8", "replace"))]


def held_problems(hashes: List[str], held: List[Tuple[int, str]]) -> List[str]:
    out = []
    for seq, h in held:
        if seq >= len(hashes):
            out.append(f"held line {seq} ({h[:16]}...) is not in this ledger, which ends at line {len(hashes) - 1}: it was cut back")
        elif hashes[seq] != h:
            out.append(f"held line {seq} ({h[:16]}...) differs from this ledger's line {seq}: it was rewritten, started again, or this is another fork")
    if not held:
        out.append("the held file names no line")
    return out


# ------------------------------------------------------------------------------------------------ RFC 3161 time-stamps
_OID_SIGNED_DATA = bytes.fromhex("2a864886f70d010702")          # 1.2.840.113549.1.7.2 (id-signedData)
_OID_TST_INFO = bytes.fromhex("2a864886f70d0109100104")         # 1.2.840.113549.1.9.16.1.4 (id-ct-TSTInfo)
_OID_SHA256 = bytes.fromhex("608648016503040201")               # 2.16.840.1.101.3.4.2.1 (sha256)


def _tlv(b: bytes, i: int, limit: Optional[int] = None) -> Tuple[int, int, int]:
    """(tag, start of content, end of content) of the DER element at i."""
    end_lim = len(b) if limit is None else limit
    if i + 2 > end_lim:
        raise ValueError("truncated DER header")
    tag, n = b[i], b[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        if k == 0 or i + k > end_lim:
            raise ValueError("invalid DER length")
        n = int.from_bytes(b[i:i + k], "big")
        i += k
    if i + n > end_lim:
        raise ValueError("truncated DER value")
    return tag, i, i + n


def tsa_time(token: bytes, digest: bytes) -> Optional[float]:
    """The time a token gives for this sha256 digest, or None if it is not for this digest or was not granted. Parses CMS
    SignedData.encapContentInfo.eContent (id-ct-TSTInfo) structurally instead of scanning raw bytes. Its signature is openssl's to check."""
    tag, s, e = _tlv(token, 0)
    if tag != 0x30:
        return None
    pki_tag, pki_s, pki_e = _tlv(token, s, e)                   # PKIStatusInfo
    if pki_tag != 0x30:
        return None
    st_tag, st_s, st_e = _tlv(token, pki_s, pki_e)
    if st_tag != 0x02 or st_s >= st_e or int.from_bytes(token[st_s:st_e], "big") not in (0, 1) or pki_e >= e:
        return None
    ci_tag, ci_s, ci_e = _tlv(token, pki_e, e)                  # ContentInfo
    if ci_tag != 0x30:
        return None
    ct_tag, ct_s, ct_e = _tlv(token, ci_s, ci_e)
    if ct_tag != 0x06 or token[ct_s:ct_e] != _OID_SIGNED_DATA or ct_e >= ci_e:
        return None
    ex_tag, ex_s, ex_e = _tlv(token, ct_e, ci_e)                # [0] EXPLICIT SignedData
    if ex_tag != 0xA0:
        return None
    sd_tag, sd_s, sd_e = _tlv(token, ex_s, ex_e)                # SignedData
    if sd_tag != 0x30:
        return None
    ver_tag, _, pos = _tlv(token, sd_s, sd_e)                   # version
    if ver_tag != 0x02:
        return None
    da_tag, _, pos = _tlv(token, pos, sd_e)                     # digestAlgorithms SET
    if da_tag != 0x31:
        return None
    ec_tag, ec_s, ec_e = _tlv(token, pos, sd_e)                 # encapContentInfo
    if ec_tag != 0x30:
        return None
    ect_tag, ect_s, ect_e = _tlv(token, ec_s, ec_e)             # eContentType = id-ct-TSTInfo
    if ect_tag != 0x06 or token[ect_s:ect_e] != _OID_TST_INFO or ect_e >= ec_e:
        return None
    ec0_tag, ec0_s, ec0_e = _tlv(token, ect_e, ec_e)            # [0] EXPLICIT eContent
    if ec0_tag != 0xA0 or ec0_e != ec_e:
        return None
    oct_tag, oct_s, oct_e = _tlv(token, ec0_s, ec0_e)           # OCTET STRING (DER TSTInfo)
    if oct_tag != 0x04 or oct_e != ec0_e:
        return None
    tst_tag, pos, tst_e = _tlv(token, oct_s, oct_e)             # TSTInfo
    if tst_tag != 0x30 or tst_e != oct_e:
        return None
    v_tag, _, pos = _tlv(token, pos, tst_e)                     # version
    pol_tag, _, pos = _tlv(token, pos, tst_e)                   # policy OID
    mi_tag, mi_s, mi_e = _tlv(token, pos, tst_e)                # messageImprint
    if v_tag != 0x02 or pol_tag != 0x06 or mi_tag != 0x30:
        return None
    alg_tag, alg_s, alg_e = _tlv(token, mi_s, mi_e)             # hashAlgorithm
    if alg_tag != 0x30:
        return None
    oid_tag, oid_s, oid_e = _tlv(token, alg_s, alg_e)
    if oid_tag != 0x06 or token[oid_s:oid_e] != _OID_SHA256:
        return None
    if oid_e < alg_e:
        par_tag, par_s, par_e = _tlv(token, oid_e, alg_e)
        if par_tag != 0x05 or par_s != par_e or par_e != alg_e:
            return None
    hm_tag, hm_s, hm_e = _tlv(token, alg_e, mi_e)               # hashedMessage
    if hm_tag != 0x04 or token[hm_s:hm_e] != digest or hm_e != mi_e:
        return None
    ser_tag, _, pos = _tlv(token, mi_e, tst_e)                  # serialNumber
    gt_tag, gt_s, gt_e = _tlv(token, pos, tst_e)                # genTime
    if ser_tag != 0x02 or gt_tag != 0x18:
        return None
    g = token[gt_s:gt_e].decode("ascii")
    if not g.endswith("Z"):
        return None
    whole, dot, frac = g[:-1].partition(".")
    if len(whole) != 14 or not whole.isdigit() or (dot and not frac.isdigit()):
        return None
    t = dt.datetime.strptime(whole, "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc).timestamp()
    return t + (float("0." + frac) if frac else 0.0)


def ca_bundles() -> List[str]:
    """This machine's trusted roots. Systems differ in which roots they carry, so a token counts as signed if any of them verifies it."""
    paths = ssl.get_default_verify_paths()
    out = []
    # Windows keeps its roots in the registry, not a file, so Python names none there. Mozilla's list, which `requests` installs as certifi,
    # is found without importing it, so this file still needs only the standard library.
    spec = importlib.util.find_spec("certifi")
    certifi = str(Path(spec.origin).parent / "cacert.pem") if spec and spec.origin else None
    for p in (paths.cafile, paths.openssl_cafile, "/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", certifi):
        if p and Path(p).is_file() and Path(p).resolve() not in [Path(x).resolve() for x in out]:
            out.append(p)
    return out


def openssl_env() -> Dict[str, str]:
    """openssl stops before checking anything when OPENSSL_CONF names a file that is not there, as another program's installer can leave it.
    Such a setting is dropped for this call only, so openssl uses its own default."""
    env = dict(os.environ)
    conf = env.get("OPENSSL_CONF")
    if conf is not None and not Path(conf).is_file():
        env.pop("OPENSSL_CONF")
    return env


def openssl_path() -> Optional[str]:
    """openssl on the path, or the copy Git for Windows installs. A scheduled task or a plain PowerShell window has no Git folder on its path, and
    without this every time-stamp there read as unverified and the whole ledger as failing (seen 2026-11-11)."""
    found = shutil.which("openssl")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
        for sub in ("Git/mingw64/bin/openssl.exe", "Git/usr/bin/openssl.exe", "Programs/Git/mingw64/bin/openssl.exe", "Programs/Git/usr/bin/openssl.exe"):
            if base and (Path(base) / sub).is_file():
                return str(Path(base) / sub)
    return None


def tsa_signed(path: Path, digest_hex: str, bundles: List[str]) -> Optional[bool]:
    """True or False from openssl ts -verify, None where openssl or a CA bundle is missing here."""
    exe = openssl_path()
    if not bundles or not exe:
        return None
    env = openssl_env()
    for b in bundles:
        r = subprocess.run([exe, "ts", "-verify", "-digest", digest_hex, "-in", str(path), "-CAfile", b], capture_output=True, text=True, env=env)
        if r.returncode == 0 and "Verification: OK" in r.stdout:
            return True
    return False


# ------------------------------------------------------------------------------------------------ OpenTimestamps
def _varuint(b: bytes, i: int) -> Tuple[int, int]:
    n, shift = 0, 0
    while True:
        x = b[i]
        i += 1
        n |= (x & 0x7F) << shift
        if not x & 0x80:
            return n, i
        shift += 7


def ots_varuint(n: int) -> bytes:
    out = bytearray()
    while True:
        x = n & 0x7F
        n >>= 7
        out.append(x | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _ots_item(b: bytes, i: int, msg: bytes, out: list) -> int:
    start, tag = i, b[i]
    i += 1
    if tag == 0x00:
        kind = b[i:i + 8]
        n, i = _varuint(b, i + 8)
        out.append({"kind": kind, "payload": b[i:i + n], "msg": msg, "start": start, "end": i + n})
        return i + n
    if tag in (0xF0, 0xF1):
        n, i = _varuint(b, i)
        arg = b[i:i + n]
        i += n
        msg = msg + arg if tag == 0xF0 else arg + msg
    elif tag == 0x08:
        msg = hashlib.sha256(msg).digest()
    elif tag == 0x02:
        msg = hashlib.sha1(msg).digest()
    elif tag == 0x03:
        msg = hashlib.new("ripemd160", msg).digest()
    elif tag == 0xF2:
        msg = msg[::-1]
    elif tag == 0xF3:
        msg = msg.hex().encode()
    else:
        raise ValueError(f"unknown OpenTimestamps operation {tag:#x}")
    return _ots_node(b, i, msg, out)


def _ots_node(b: bytes, i: int, msg: bytes, out: list) -> int:
    while b[i] == 0xFF:
        i = _ots_item(b, i + 1, msg, out)
    return _ots_item(b, i, msg, out)


def ots_attestations(proof: bytes, digest: bytes) -> List[dict]:
    """Every attestation in a proof of this sha256 digest, with the message it attests. Raises if the proof is for another digest."""
    if not proof.startswith(OTS_MAGIC):
        raise ValueError("not an OpenTimestamps proof")
    i = len(OTS_MAGIC)
    _, i = _varuint(proof, i)
    if proof[i] != 0x08 or proof[i + 1:i + 33] != digest:
        raise ValueError("the proof is for another digest")
    out: list = []
    _ots_node(proof, i + 33, digest, out)
    return out


def ots_proof(digest: bytes, calendar_reply: bytes) -> bytes:
    return OTS_MAGIC + b"\x01\x08" + digest + calendar_reply


def block_check(height: int, msg: bytes, get: Callable) -> Optional[float]:
    """The block's time if its merkle root is the attested message, else None. Two public explorers, so one being down is not a failure."""
    for api in BLOCK_APIS:
        try:
            h = get(f"{api}/block-height/{height}").decode().strip()
            blk = json.loads(get(f"{api}/block/{h}"))
            return float(blk["timestamp"]) if blk["merkle_root"] == msg[::-1].hex() else None
        except (OSError, ValueError, KeyError):
            continue
    raise OSError("no block explorer answered")


# ------------------------------------------------------------------------------------------------ outside data
def _http(url: str, body: Optional[dict] = None, timeout: float = 30) -> bytes:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": "apex-ledger-verify"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def info(body: dict, pause: float = 0.7, tries: int = 6, sleep: Callable[[float], None] = time.sleep) -> object:
    """A read of the public info endpoint. Its rate limit is shared with the hourly tasks on this machine, so it meters through
    apex.ratelimit when run inside APEX (remaining standalone when copied elsewhere; audit E08), and a 429 or a server error is
    waited out and retried (30 s, 60 s, ...) instead of ending the whole online check (it did on 2026-11-12, 12 minutes in). Reads only."""
    try:
        from .. import ratelimit as _rl
    except ImportError:
        _rl = None
    for i in range(tries):
        sleep(pause)
        if _rl is not None:
            _rl.acquire(_rl.info_weight(body), "research")
        try:
            ans = json.loads(_http(INFO, body))
        except urllib.error.HTTPError as e:
            if (e.code == 429 or e.code >= 500) and i < tries - 1:
                sleep(30 * (i + 1))
                continue
            raise
        if _rl is not None and isinstance(ans, list):
            extra = _rl.items_weight(body, len(ans))
            if extra:
                _rl.charge(extra)
        return ans


def check_funding(entries: List[dict], post: Callable = info) -> List[str]:
    """Each rate and settlement price against Hyperliquid's public history, no settlement inside a held interval left out, and each book's
    funding payment recomputed from the public rates and prices on the units it held."""
    problems, want = [], {}
    entries = hours_only(entries)
    for e in entries[1:]:
        for c, rows in e.get("inputs", {}).get("funding", {}).items():
            want.setdefault(c, {}).update({int(r[0]): r for r in rows})
    held = {}
    for a, b in zip(entries[1:], entries[2:]):
        for c in {c for bk in a.get("books", {}).values() for c in bk.get("units", {}) if not c.startswith(SPOT_PREFIX)}:
            held.setdefault(c, []).append((ts(a["t"]) * 1000, ts(b["t"]) * 1000))
    rates, closes = {}, {}
    for c in sorted(set(want) | set(held)):
        spans = held.get(c, [])
        times = list(want.get(c, {})) + [s for s, _ in spans] + [e for _, e in spans]
        lo, hi = int(min(times)) - 1, int(max(times))
        got, t = {}, lo
        while t <= hi:
            rows = post({"type": "fundingHistory", "coin": c, "startTime": t, "endTime": hi})
            if not rows:
                break
            got.update({int(r["time"]): str(r["fundingRate"]) for r in rows})
            if len(rows) < 500:
                break
            t = int(rows[-1]["time"]) + 1
        bars = post({"type": "candleSnapshot", "req": {"coin": c, "interval": "1h", "startTime": lo - 3600_000, "endTime": hi}}) or []
        close = {int(x["t"]) + 3600_000: str(x["c"]) for x in bars}       # the close of the hour that ends at each settlement
        rates[c], closes[c] = got, close
        for t, (_, r, px, src) in want.get(c, {}).items():
            if t not in got or float(got[t]) != float(r):
                problems.append(f"funding {c} at {t}: rate written {r}, Hyperliquid says {got.get(t)}")
            at = close.get(t // 3600_000 * 3600_000)                     # settlements land a few ms past the hour
            if src == "candle" and (at is None or float(at) != float(px)):
                problems.append(f"funding {c} at {t}: price written {px}, the public candle closed at {at}")
        for s, e in spans:
            for t in got:
                if s < t <= e and t not in want.get(c, {}):
                    problems.append(f"funding {c} at {t}: a settlement while held is missing from the ledger")
    for a, b in zip(entries[1:], entries[2:]):
        lo, hi = ts(a["t"]) * 1000, ts(b["t"]) * 1000
        for name, bk in b.get("books", {}).items():
            mine = 0.0
            for c, q in a.get("books", {}).get(name, {}).get("units", {}).items():
                if c.startswith(SPOT_PREFIX):
                    continue
                written = {int(r[0]): r for r in b.get("inputs", {}).get("funding", {}).get(c, [])}
                for t, r in rates.get(c, {}).items():
                    if lo < t <= hi:
                        px = closes[c].get(t // 3600_000 * 3600_000, written.get(t, [None, None, "nan"])[2])
                        mine -= q * float(px) * float(r)
            if not close_enough(bk.get("funding", 0.0), mine):
                problems.append(f"line {b['seq']} {name}: funding paid does not match Hyperliquid's public rates and prices ({bk.get('funding'):.6f} written, {mine:.6f} from the public data)")
    return problems


def close_enough(a: float, b: float) -> bool:
    return not math.isnan(b) and close(float(a), b)


def check_prices(entries: List[dict], reg: dict, post: Callable = info, tol: float = 0.005) -> List[str]:
    """Each price a book traded or was valued at lies inside that hour's public candle, within tol."""
    problems, seen = [], {}
    entries = hours_only(entries)
    for e in entries[1:]:
        for c in {c for bk in e.get("books", {}).values() for c in list(bk.get("units", {})) + [f["coin"] for f in bk.get("fills", [])]}:
            if c in e["inputs"]["mids"]:
                seen.setdefault(c, []).append((ts(e["t"]), float(e["inputs"]["mids"][c])))
    for c, rows in sorted(seen.items()):
        name = reg.get("spot_pairs", {}).get(c, c)
        lo, hi = int(min(t for t, _ in rows) * 1000) - 3600_000, int(max(t for t, _ in rows) * 1000) + 3600_000
        bars = {int(b["t"]) // 1000: (float(b["l"]), float(b["h"])) for b in (post({"type": "candleSnapshot", "req": {"coin": name, "interval": "1h", "startTime": lo, "endTime": hi}}) or [])}
        for t, px in rows:
            bar = bars.get(int(t // 3600 * 3600))
            if bar is None:
                problems.append(f"price {c} at {dt.datetime.fromtimestamp(t, dt.timezone.utc):%Y-%m-%d %H:%M}: no public candle to check it against")
            elif not bar[0] * (1 - tol) <= px <= bar[1] * (1 + tol):
                problems.append(f"price {c} at {dt.datetime.fromtimestamp(t, dt.timezone.utc):%Y-%m-%d %H:%M}: {px} is outside that hour's {bar[0]} to {bar[1]}")
    return problems


# ------------------------------------------------------------------------------------------------ the anchors
def anchors(folder: Path, hashes: List[str], online: bool = False, get: Callable = _http) -> dict:
    """For each line, the earliest verified outside time that proves it existed (covered, which a later line's covers through the chain), the
    earliest time read but not verified (parsed, never counted as proof), and which proofs failed."""
    root = Path(folder) / "anchors"
    bundle = ca_bundles()
    times: List[Optional[float]] = []
    parsed: List[Optional[float]] = []
    problems, unchecked, bitcoin, pending = [], 0, {}, 0
    for seq, h in enumerate(hashes):
        digest, best, seen = bytes.fromhex(h), None, None
        for f in sorted(root.glob(f"{seq:06d}.*.tsr")):
            try:
                t = tsa_time(f.read_bytes(), digest)
            except (IndexError, ValueError):
                t = None
            ok = tsa_signed(f, h, bundle) if t is not None else False
            if t is None or ok is False:
                problems.append(f"{f.name}: not a valid time-stamp of line {seq}")
                continue
            if ok is None:                                     # no openssl or no trusted roots here: read, not verified
                unchecked += 1
                seen = t if seen is None else min(seen, t)
                continue
            best = t if best is None else min(best, t)
        for f in sorted(root.glob(f"{seq:06d}.*.ots")):
            try:
                atts = ots_attestations(f.read_bytes(), digest)
            except (ValueError, IndexError) as e:
                problems.append(f"{f.name}: {e}")
                continue
            for a in atts:
                if a["kind"] == OTS_PENDING:
                    pending += 1
                elif a["kind"] == OTS_BITCOIN and online:
                    height = _varuint(a["payload"], 0)[0]
                    try:
                        bt = block_check(height, a["msg"], get)
                    except OSError:
                        problems.append(f"{f.name}: no block explorer answered for block {height}")
                        continue
                    if bt is None:
                        problems.append(f"{f.name}: block {height} does not hold this proof")
                    else:
                        bitcoin[seq] = min(bitcoin.get(seq, bt), bt)
                        best = bt if best is None else min(best, bt)
                elif a["kind"] == OTS_BITCOIN:
                    bitcoin.setdefault(seq, None)
        times.append(best)
        parsed.append(seen)
    concurrent_anchors_left_out = 0
    extension = None
    for f in root.glob("*.*") if root.exists() else []:
        seq = f.name.split(".")[0]
        if seq.isdigit() and int(seq) >= len(hashes):
            # Online checks can outlive an hourly append. Accept only a fully
            # verified extension of exactly the prefix being checked; never
            # count its anchors as proof for this older snapshot.
            if extension is None:
                extension = replay(folder)
            if (not extension["problems"] and extension["hashes"][:len(hashes)] == hashes
                    and int(seq) < len(extension["hashes"])):
                concurrent_anchors_left_out += 1
                continue
            problems.append(f"{f.name}: line {int(seq)} was time-stamped but is not in the ledger")
    covered: List[Optional[float]] = [None] * len(times)
    run = None
    for i in range(len(times) - 1, -1, -1):                  # a later line's stamp covers every line before it, through the chain
        if times[i] is not None:
            run = times[i] if run is None else min(run, times[i])
        covered[i] = run
    return {"covered": covered, "parsed": parsed, "problems": problems, "signatures_unchecked": unchecked,
            "bitcoin": bitcoin, "pending": pending, "concurrent_anchors_left_out": concurrent_anchors_left_out}


def coverage_problems(a: dict) -> List[str]:
    """Time-stamps that could not be verified are not proof, so the check cannot pass on them."""
    n = a.get("signatures_unchecked", 0)
    return [f"{n} time-stamp signatures could not be checked here (no openssl or trusted roots), so their times are not verified and count as unproven"] if n else []


# ------------------------------------------------------------------------------------------------ the archived inputs
def check_inputs(folder: Path, entries: List[dict]) -> List[str]:
    """Every archive a line names: the folder's list and each file in it, present, decompressing, and with the hash the line recorded."""
    root, problems, good = Path(folder) / "inputs", [], set()

    def blob(name: str, h: str, where: str) -> Optional[bytes]:
        p = root / name
        if not p.exists():
            problems.append(f"input {where}: {name} is missing")
            return None
        try:
            raw = gzip.decompress(p.read_bytes())
        except (OSError, EOFError, ValueError):
            problems.append(f"input {where}: {name} is altered: it does not decompress")
            return None
        if hashlib.sha256(raw).hexdigest() != h:
            problems.append(f"input {where}: {name} is altered: its hash is not the one recorded")
            return None
        return raw

    for e in entries[1:]:
        for d, h in e.get("inputs", {}).get("inputs", {}).items():
            if h in good:
                continue
            where = f"{d} at line {e['seq']}"
            raw = blob(f"{h}.json.gz", h, where)
            if raw is None:
                continue
            ok = True
            for name, fh in json.loads(raw).items():
                ok &= blob(f"{fh}.gz", fh, f"{d}/{name} at line {e['seq']}") is not None
            if ok:
                good.add(h)
    return problems


# ------------------------------------------------------------------------------------------------ the scoreboard
def band(spec: dict, days: float) -> Tuple[float, float]:
    """The middle 90 % of returns over this many days if the backtest's own return and volatility were the truth, in log terms."""
    mu, sd = math.log(1 + spec["annual"]) * days / 365, spec["vol"] * math.sqrt(days / 365)
    return math.exp(mu - Z90 * sd) - 1, math.exp(mu + Z90 * sd) - 1


def daily(path: List[tuple]) -> List[Tuple[str, float]]:
    """Each UTC day's return from the last equity of the day before."""
    last: Dict[str, float] = {}
    for t, eq, _ in path:
        last[t[:10]] = eq
    days, out, prev = sorted(last), [], path[0][1]
    for d in days:
        out.append((d, last[d] / prev - 1))
        prev = last[d]
    return out


def proven(path: List[tuple], covered: List[Optional[float]]) -> List[Tuple[str, float, float, float, bool]]:
    """Each interval between two lines: (its end, its return, its dollars, its days, proven). Proven only when both its lines are covered in time
    by a verified time-stamp: the positions were fixed before it, and its closing prices and trades were not written later."""
    out = []
    seqs = getattr(path, "seqs", None) or list(range(len(path)))
    for i in range(1, len(path)):
        a = covered[seqs[i - 1]] if seqs[i - 1] < len(covered) else None
        b = covered[seqs[i]] if seqs[i] < len(covered) else None
        ok = in_time(a, path[i - 1][0]) and in_time(b, path[i][0])
        out.append((path[i][0], path[i][1] / path[i - 1][1] - 1, path[i][1] - path[i - 1][1], (ts(path[i][0]) - ts(path[i - 1][0])) / 86400, ok))
    return out


def stats(intervals: List[tuple]) -> dict:
    """Return, annual return, Sharpe and days from proven intervals only, chained; unproven stretches neither help them nor count toward the weeks.
    Drawdown and worst day (HL_EDGE 95): an unproven interval given here counts with its loss and without its gain, in time order with the proven
    ones, so a loss cannot drop out of the record by not being stamped. Given proven intervals only, every figure is as before."""
    eq, peak, dd, days, by_day = 1.0, 1.0, 0.0, 0.0, {}
    weq, wpeak, wdd, worst_by_day = 1.0, 1.0, 0.0, {}
    n_bad = 0
    for t, r, _, d, ok in intervals:
        rw = r if ok else min(r, 0.0)
        weq *= 1 + rw
        wpeak = max(wpeak, weq)
        wdd = max(wdd, 1 - weq / wpeak)
        worst_by_day[t[:10]] = (1 + worst_by_day.get(t[:10], 0.0)) * (1 + rw) - 1
        if not ok:
            n_bad += 1
            continue
        eq *= 1 + r
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
        days += d
        by_day[t[:10]] = (1 + by_day.get(t[:10], 0.0)) * (1 + r) - 1
    r = list(by_day.values())
    total = eq - 1
    sd = (sum((x - sum(r) / len(r)) ** 2 for x in r) / (len(r) - 1)) ** 0.5 if len(r) > 1 else 0.0
    worst = list(worst_by_day.values()) if n_bad else r
    return {"days": days, "total": total, "ann": (1 + total) ** (365 / days) - 1 if days >= 1 else float("nan"), "max_dd": max(dd, wdd),
            "worst_day": min(worst) if worst else 0.0, "sharpe": (sum(r) / len(r)) / sd * math.sqrt(365) if sd > 0 else 0.0,
            "unproven_share": n_bad / len(intervals) if intervals else 0.0, "proven_max_dd": dd, "proven_worst_day": min(r) if r else 0.0}


def verdict(rule: dict, s: dict, verifies: bool = True) -> str:
    """FAILED on the drawdown or worst day (unproven losses included); UNPROVEN while more than 5 % of the intervals are unproven (HL_EDGE 95);
    then COLLECTING until the registered weeks of proven time; then the rule."""
    if s["max_dd"] >= rule["max_dd"] or ("worst_day" in rule and s["worst_day"] < rule["worst_day"]):
        return "FAILED"
    if s.get("unproven_share", 0.0) > UNPROVEN_MAX:
        return "UNPROVEN"
    if s["days"] < 7 * rule["weeks"]:
        return "COLLECTING"
    ok = s["total"] > 0 and s["ann"] >= rule.get("min_ann", -1.0) and s["sharpe"] > rule.get("min_sharpe", -1e9)
    if not ok:
        return "FAILED"
    return "CANDIDATE" if verifies else "BLOCKED: the ledger does not verify"


def in_time(covered: Optional[float], t: str) -> bool:
    return covered is not None and -EARLY_S <= covered - ts(t) <= LATE_S


def unproven(path: List[tuple], covered: List[Optional[float]]) -> Tuple[int, float]:
    """Intervals that are not proven, and what the book made in them."""
    bad = [x for x in proven(path, covered) if not x[4]]
    return len(bad), sum(x[2] for x in bad)


MODELLED = ("  funding and borrow are modelled: the venue's published rates on the units held, each settlement at the close of its hour's public candle "
            "(the oracle price has no public history); borrow at the venue's USDC rate on modelled margin")


def board(r: dict, a: dict) -> List[str]:
    reg = r["registry"]
    fails = list(r.get("problems", [])) + list(a.get("problems", [])) + coverage_problems(a)
    lines = [f"  the ledger does not verify, so no book can pass its forward rule: {fails[0]}"] if fails else []
    for b, spec in reg.get("books", {}).items():
        path = r["paths"].get(b) or []
        if len(path) < 2:
            lines.append(f"{b}: no intervals yet")
            continue
        iv = proven(path, a["covered"])
        good, bad = [x for x in iv if x[4]], [x for x in iv if not x[4]]
        s = stats(iv)
        lo, hi = band(spec["band"], s["days"])
        where = "below" if s["total"] < lo else ("above" if s["total"] > hi else "inside")
        al, ah = spec.get("audit_range", (None, None))
        at_mid = sum(x[2].get("funding_at_mid", 0) for x in path[1:] if x[2])
        lines += [f"{b}  registered {spec['registered']}, in this ledger since {path[0][0][:16]}Z, {sum(x[3] for x in iv):.1f} days, {s['days']:.1f} of them proven",
                  f"  proven: {len(good)} intervals, {sum(x[2] for x in good):+,.2f}: {s['total']:+.2%}, max drawdown {s['proven_max_dd']:.2%}, worst day {s['proven_worst_day']:+.2%}, Sharpe {s['sharpe']:.2f}",
                  f"  with unproven losses (what the rule is judged on): max drawdown {s['max_dd']:.2%}, worst day {s['worst_day']:+.2%}",
                  f"  unproven: {len(bad)} intervals ({s['unproven_share']:.1%}, {sum(x[3] for x in bad) * 24:.0f} hours) not covered in time by a verified time-stamp, "
                  f"{sum(x[2] for x in bad):+,.2f}: their losses count in the drawdown and worst day below, their gains in nothing; more than {UNPROVEN_MAX:.0%} unproven gives UNPROVEN",
                  f"  equity over all intervals, proven or not: {path[-1][1]:,.2f} from {path[0][1]:,.0f}",
                  f"  its backtest ({spec['band']['annual']:.1%} a year at {spec['band']['vol']:.1%} vol) puts {s['days']:.0f} proven days at {lo:+.2%} to {hi:+.2%} (90 %): {where}",
                  f"  rule: {spec['rule']['text']}. Verdict now (return and Sharpe on proven intervals, drawdown and worst day with unproven losses): {verdict(spec['rule'], s, not fails)}"]
        if al is not None:
            lines.append(f"  outside audit's planning range: {al:.0%} to {ah:.0%} a year")
        lines.append(MODELLED + (f"; {at_mid} settlements had no candle and were priced at the line's mid" if at_mid else ""))
    return lines


# ------------------------------------------------------------------------------------------------ the profit waterfall (Wave 49 S1-1)
# A second chain beside ledger.jsonl, in the same folder and the same line format (dumps, line_hash, FIRST_PREV), so the hour lines, their
# time-stamps and every check above are unchanged. Each line is one event of the zero-cap bots' money: bot_mev_realized (a bot's realized
# P&L and the gas it spent), gas_refill_alert (a gas wallet under its floor: it moves nothing) and treasury_sweep (pool to treasury). Every
# amount is a decimal string, never a JSON number, and each line carries the balances after it, which must recompute exactly and conserve
# pool + treasury == realized - gas. A record only: nothing here moves funds.
WATERFALL = "waterfall.jsonl"
WATERFALL_KEYS = {"bot_mev_realized": ("bot", "realized_usd", "gas_usd", "net_usd"), "gas_refill_alert": ("bot", "asset", "balance", "threshold"),
                  "treasury_sweep": ("amount_usd", "to")}
WATERFALL_BALANCES = ("realized", "gas", "pool", "treasury")
_WF_NUM = re.compile(r"-?(0|[1-9]\d{0,14})(\.\d{1,18})?")


def wf_dec(v, field: str, low: Optional[Decimal] = None, strict: bool = False) -> Decimal:
    """A waterfall amount: a plain decimal string under 1e15 with at most 18 places; never a float, int, bool, NaN or Inf. low: its floor
    (strict: it must be above it)."""
    if not isinstance(v, str) or not _WF_NUM.fullmatch(v):
        raise ValueError(f"{field} {v!r} is not a decimal string")
    d = Decimal(v)
    if low is not None and (d <= low if strict else d < low):
        raise ValueError(f"{field} {v} is not {'above' if strict else 'at least'} {low}")
    return d


def wf_str(d: Decimal) -> str:
    """The one way an amount is written: fixed point, no exponent."""
    return format(d, "f")


def _wf_number(s: str):
    raise ValueError(f"the JSON number {s} in a waterfall line: amounts are decimal strings")


def waterfall_apply(bal: Dict[str, Decimal], e: dict) -> Dict[str, Decimal]:
    """The balances after one event, exactly (60 digits, any rounding raises). Raises ValueError on an event that is not one of
    WATERFALL_KEYS with exactly its fields, a bad amount, a net that is not realized - gas, an alert not under its threshold, or a sweep
    larger than the pool."""
    kind = e.get("kind")
    if kind not in WATERFALL_KEYS:
        raise ValueError(f"kind {kind!r} is not a waterfall event")
    if set(e) - {"seq", "t", "prev", "kind", "id", "balances"} != set(WATERFALL_KEYS[kind]):
        raise ValueError(f"a {kind} line holds exactly {', '.join(WATERFALL_KEYS[kind])}")
    for k in ("bot", "asset", "to"):
        if k in e and (not isinstance(e[k], str) or not e[k].strip() or e[k] != e[k].strip() or len(e[k]) > 64):
            raise ValueError(f"{k} {e[k]!r} is not a name")
    out = dict(bal)
    with localcontext() as ctx:
        ctx.prec, ctx.traps[Inexact] = 60, True
        if kind == "bot_mev_realized":
            realized, gas, net = wf_dec(e["realized_usd"], "realized_usd"), wf_dec(e["gas_usd"], "gas_usd", Decimal(0)), wf_dec(e["net_usd"], "net_usd")
            if net != realized - gas:
                raise ValueError(f"net_usd {net} is not realized_usd - gas_usd ({realized - gas})")
            out.update(realized=out["realized"] + realized, gas=out["gas"] + gas, pool=out["pool"] + net)
        elif kind == "gas_refill_alert":
            if wf_dec(e["balance"], "balance", Decimal(0)) >= wf_dec(e["threshold"], "threshold", Decimal(0), strict=True):
                raise ValueError("a gas refill alert's balance is not under its threshold")
        else:
            amount = wf_dec(e["amount_usd"], "amount_usd", Decimal(0), strict=True)
            if amount > out["pool"]:
                raise ValueError(f"sweep {amount} is more than the pool {out['pool']}")
            out.update(pool=out["pool"] - amount, treasury=out["treasury"] + amount)
        if out["pool"] + out["treasury"] != out["realized"] - out["gas"]:
            raise ValueError("the balances do not conserve: pool + treasury != realized - gas")
    for k, v in out.items():
        wf_dec(wf_str(v), f"balance {k}")                  # still writable as an amount
    return out


def verify_waterfall_reconciliation(folder: Path, head: Optional[str] = None) -> dict:
    """Checks <folder>/waterfall.jsonl: the chain (seq, prev, canonical bytes, UTC times never going back), each event id once, no JSON number
    but seq anywhere, and every line's balances recomputed exactly from the lines before it. head: a newest-line hash kept by someone else,
    which must be in the chain (it covers the newest line, which no later line names). Returns {"problems", "balances", "hashes", "ids",
    "entries"}; no file is an empty waterfall that passes."""
    p = Path(folder) / WATERFALL
    raw_all = p.read_bytes() if p.exists() else b""
    problems = ["the waterfall ends in a part-written line"] if raw_all and not raw_all.endswith(b"\n") else []
    bal = {k: Decimal(0) for k in WATERFALL_BALANCES}
    hashes: List[str] = []
    ids: Dict[str, int] = {}
    entries: List[dict] = []
    prev, last_t = FIRST_PREV, None
    lines = (raw_all[:-1] if raw_all.endswith(b"\n") else raw_all).split(b"\n") if raw_all else []
    for i, raw in enumerate(lines):
        try:
            e = json.loads(raw, parse_float=_wf_number, parse_constant=_wf_number)
            if not isinstance(e, dict) or dumps(e) != raw:
                raise ValueError("not one canonical JSON object")
        except ValueError as ex:                              # UnicodeDecodeError included: a flipped byte
            problems.append(f"waterfall line {i}: {str(ex)[:120]}")
            break
        if e.get("seq") != i or isinstance(e.get("seq"), bool):
            problems.append(f"waterfall line {i}: numbered {e.get('seq')!r}")
        if e.get("prev") != prev:
            problems.append(f"waterfall line {i}: does not follow the line before it")
        try:
            t = ts(e["t"]) if isinstance(e.get("t"), str) and e["t"].endswith("Z") else None
        except ValueError:
            t = None
        if t is None or (last_t is not None and t < last_t):
            problems.append(f"waterfall line {i}: its time {e.get('t')!r} is not a UTC time at or after the line before it")
        last_t = t if t is not None else last_t
        eid = e.get("id")
        if not isinstance(eid, str) or not eid.strip() or len(eid) > 128:
            problems.append(f"waterfall line {i}: no event id")
        elif eid in ids:
            problems.append(f"waterfall line {i}: event id {eid!r} is line {ids[eid]}'s")
        else:
            ids[eid] = i
        try:
            new = waterfall_apply(bal, e)
            stored = e.get("balances")
            if not isinstance(stored, dict) or set(stored) != set(WATERFALL_BALANCES):
                raise ValueError(f"balances are not {', '.join(WATERFALL_BALANCES)}")
            if {k: wf_dec(stored[k], f"balances.{k}") for k in WATERFALL_BALANCES} != new:
                raise ValueError("its balances do not recompute")
            bal = new
        except (ValueError, ArithmeticError) as ex:
            problems.append(f"waterfall line {i} ({e.get('kind')}): {str(ex)[:160]}")
        prev = line_hash(raw)
        hashes.append(prev)
        entries.append(e)
    if head is not None and head not in hashes:
        problems.append(f"the held head {str(head)[:16]}... is not in the waterfall: it was cut back or rewritten")
    return {"problems": problems, "balances": bal, "hashes": hashes, "ids": ids, "entries": entries}


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", nargs="?", default="state/ledger")
    p.add_argument("--online", action="store_true", help="check Bitcoin blocks, and funding and prices against Hyperliquid's public data")
    p.add_argument("--held", action="append", default=[], metavar="FILE", help="heads kept by someone else (seq hash lines, or an older ledger.jsonl): each must be in this chain")
    p.add_argument("--files", metavar="ROOT", help="also check each recorded file, as it is now under ROOT, still starts with what the ledger holds")
    x = p.parse_args(argv)
    r = replay(Path(x.folder))
    a = anchors(Path(x.folder), r["hashes"], x.online)
    bad = r["problems"] + a["problems"] + coverage_problems(a) + check_inputs(Path(x.folder), r["entries"])
    if (Path(x.folder) / WATERFALL).exists():                 # the profit waterfall, where one is kept: its own chain and balances
        w = verify_waterfall_reconciliation(Path(x.folder))
        bad += w["problems"]
        print(f"Profit waterfall: {len(w['entries'])} lines, " + ", ".join(f"{k} {wf_str(v)}" for k, v in w["balances"].items()))
    for f in x.held:
        bad += held_problems(r["hashes"], held_heads(Path(f)))
    if x.files:
        bad += check_files(r["sources"], Path(x.files))
    unchecked: List[str] = []
    if x.online and r["entries"]:
        bad += check_funding(r["entries"]) + check_prices(r["entries"], r["registry"]) + check_accounts(r["sources"], unchecked=unchecked)
    stamped = sum(c is not None for c in a["covered"])
    unverified = sum(c is None and p is not None for c, p in zip(a["covered"], a["parsed"]))
    late = sum(1 for c, e in zip(a["covered"], r["entries"]) if not in_time(c, e["t"]))
    print(f"Ledger {x.folder}: {len(r['entries'])} lines, last {r['entries'][-1]['t'] if r['entries'] else '-'}")
    print("Chain and numbers: " + ("OK" if not r["problems"] else f"{len(r['problems'])} problems"))
    print(f"Outside time-stamps: {stamped} lines covered by a verified time-stamp, {late} not in time, {unverified} with a time read but not verified, "
          f"{a['pending']} OpenTimestamps proofs still waiting for Bitcoin, {len(a['bitcoin'])} lines with a Bitcoin proof" + ("" if x.online else " (not checked offline)"))
    changed = [e["seq"] for p_, e in zip(r["entries"], r["entries"][1:]) if e.get("code") != p_.get("code")]
    if changed:
        print(f"The code that sets the targets changed at lines {', '.join(map(str, changed))}: compare each line's code hashes to see which files")
    if not x.online:
        print("Run with --online to check the Bitcoin blocks, and the funding and prices against Hyperliquid's public data.")
    for name, src in sorted(r["sources"].items()):
        if "file" in src:
            n = src["text"].count(b"\n")
            what = f"{src['file']}, its first {src['pin_to']:,} bytes pinned by hash, then {len(src['text']):,} bytes, {n:,} lines"
        else:
            what = f"{src['venue']} account {src['address'][:6]}...{src['address'][-4:]}, {len(src['rows']['fills'])} fills, {len(src['rows']['funding'])} funding, " \
                   f"{len(src['rows']['transfers'])} transfers to {dt.datetime.fromtimestamp(src['to_ms'] / 1000, dt.timezone.utc):%Y-%m-%d %H:%M}Z"
        print(f"Recorded {name}: {what}, in {src['records']} lines" + (f"; the file was changed after being recorded, and recorded again whole, at lines {', '.join(map(str, src['changed']))}" if src.get("changed") else ""))
    for line in board({**r, "problems": bad}, a):           # any failed check, online ones too, rules out a CANDIDATE
        print(line)
    for u in unchecked:
        print("UNCHECKED", u)
    for b in bad[:50]:
        print("PROBLEM", b)
    if len(bad) > 50:
        print(f"... and {len(bad) - 50} more")
    if r["hashes"]:
        print(f"Newest line: {len(r['hashes']) - 1}, hash {r['hashes'][-1]}. Whoever judges the record keeps this; any ledger shown later must contain it")
    print(("PASS" + (f" ({len(unchecked)} account histories UNCHECKED)" if unchecked else "")) if not bad else "FAIL")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
