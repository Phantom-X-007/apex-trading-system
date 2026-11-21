"""Reconciliation: the book's own picture of the account against the venue's, before a pass trades and at every mainnet readiness.

Why
  Execution systems that run unattended (NautilusTrader's execution reconciliation is the model here; its code is not used) treat the
  venue's own reports as the truth and check the cached orders and positions against them at start-up and then on a schedule, because
  every way an order can go wrong leaves the two pictures apart: an answer lost to a timeout, a fill while the process was down, an
  order placed by hand or by another machine. APEX did this in pieces: the testnet start check refuses a position or open order it
  cannot explain (stack_testnet.check_owned), mainnet halts on a fill under an id it did not send (mainnet._foreign_fills) and refuses
  to arm unless flat. Each piece answers one question with yes or no, and a no either refuses the whole start or says nothing about
  which coin, why, or what else is off. The stuck testnet positions of 2026-11-18 sat on the account for hours that way.

What
  reconcile() is pure: the book's expected positions, the venue's positions, the venue's open orders, and the in-flight records of
  orders whose outcome was never established (inflight.py, already looked up on the venue), in; a Report of typed findings out, each
  with a severity and one plain-English line. The readers below fetch those inputs with public info reads only (no key, nothing signed)
  and write state/<book>/reconcile.json.

REPORT ONLY (2026-11-20). Nothing in APEX reads reconcile.json to decide anything: no order, hold, refusal or limit depends on it. The
  findings reach the owner as hl_status lines, and as one alert per episode through hl_status.alert. Whether a finding should ever hold
  a book or fix itself is the owner's decision: docs/pending/reconcile_next.md sets out the options. The one thing written besides the
  report is the testnet's in-flight file, where a record the venue has answered for is closed (never re-sent).
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

from . import inflight

FILE = "reconcile.json"

# Finding kinds. The first seven are the questions the report exists to answer; the rest say that a question could not be.
MATCHED = "matched"                      # a position or a resting order where the book and the venue agree
SIZE_MISMATCH = "size_mismatch"          # both hold the coin, at sizes further apart than rounding to the lot
UNKNOWN_POSITION = "unknown_position"    # the venue holds a position the book does not expect
MISSING_POSITION = "missing_position"    # the book expects a position the venue does not hold
ORPHAN_ORDER = "orphan_order"            # one of our orders rests on the venue with no record of an intent to place it
LOST_INTENT = "lost_intent"              # an order recorded as about to go, of which the venue has no order and no fill
FOREIGN_ORDER = "foreign_order"          # an open order whose client id is not this book's
INFLIGHT_RESOLVED = "inflight_resolved"  # an order with no recorded outcome, now answered by the venue (filled, resting, cancelled, rejected)
INFLIGHT_RECENT = "inflight_recent"      # an order with no recorded outcome, too recent to judge (it may still be on its way)
INFLIGHT_UNCHECKED = "inflight_unchecked"  # an order with no recorded outcome that could not be looked up
BOOK_UNKNOWN = "book_unknown"            # the book's expected positions could not be built, so positions were not compared
VENUE_UNREADABLE = "venue_unreadable"    # the venue's positions or orders could not be read

OK, INFO, WARN, ALERT = "ok", "info", "warn", "alert"
RANK = {OK: 0, INFO: 1, WARN: 2, ALERT: 3}
SEVERITY = {MATCHED: OK, SIZE_MISMATCH: ALERT, UNKNOWN_POSITION: ALERT, MISSING_POSITION: ALERT, ORPHAN_ORDER: WARN, LOST_INTENT: WARN,
            FOREIGN_ORDER: WARN, INFLIGHT_RESOLVED: INFO, INFLIGHT_RECENT: INFO, INFLIGHT_UNCHECKED: WARN, BOOK_UNKNOWN: WARN,
            VENUE_UNREADABLE: WARN}

# A record younger than this may still be on its way (or, on mainnet, belong to the pass running while the hourly tick reads): it is
# listed, not judged. Hyperliquid answers an order in well under a second; ccxt gives up after 10 s.
GRACE_S = 120.0
FILL_PAGE = 2000             # the most fills one userFillsByTime answer holds
FILL_PAGES = 5               # pages read before the fill history counts as incomplete (10,000 fills)
FILL_SLACK_MS = 5_000        # fills are read from this long before the oldest open record: the venue's clock and ours differ
LATE_FILL_LOOKBACK_MS = 10 * 60 * 1000  # look back this far behind at_ms so fills listed late or out of order are counted once (DST-3)
STALE_H = 3.0                # hl_status: a report older than this is shown as old and raises no alert
RESOLVED_KEEP_D = 7.0        # mainnet: outcomes found by reconcile are kept this long in reconcile.json (SENT is the loop's file alone)
SIDE = {1: "buy", -1: "sell"}


@dataclass(frozen=True)
class Finding:
    kind: str
    severity: str
    line: str
    coin: str = ""
    cloid: str = ""
    detail: dict = field(default_factory=dict)


@dataclass
class Report:
    book: str
    at: str
    findings: List[Finding]
    inputs: dict = field(default_factory=dict)

    @property
    def worst(self) -> str:
        return max((f.severity for f in self.findings), key=lambda s: RANK[s], default=OK)

    def open(self) -> List[Finding]:
        """Every finding that is not a match."""
        return [f for f in self.findings if f.kind != MATCHED]

    def to_dict(self) -> dict:
        counts: Dict[str, int] = {}
        for f in self.findings:
            counts[f.kind] = counts.get(f.kind, 0) + 1
        return {"book": self.book, "at": self.at, "report_only": True, "worst": self.worst, "ok": RANK[self.worst] < RANK[WARN],
                "counts": counts, "findings": [asdict(f) for f in self.findings], "inputs": self.inputs}


def _f(kind: str, line: str, coin: str = "", cloid: str = "", **detail) -> Finding:
    return Finding(kind, SEVERITY[kind], line, str(coin or ""), str(cloid or ""), {k: v for k, v in detail.items() if v is not None})


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def tolerance(lot: Optional[float], a: float, b: float) -> float:
    """How far apart two sizes may be and still be the same position: half a lot (no trade is smaller than one), or with no lot known
    the float noise stack_testnet._mismatch allows."""
    if lot is not None and lot > 0:
        return 0.5 * lot
    return 1e-9 + 1e-6 * max(abs(a), abs(b))


def _what(r: Mapping) -> str:
    side = SIDE.get(int(_num(r.get("side")) or 0), "?")
    q = _num(r.get("qty"))
    return f"{side} {q:g}" if q is not None else side


def reconcile(book: str, expected: Optional[Mapping[str, float]], venue_pos: Optional[Mapping[str, float]],
              open_orders: Optional[Sequence[Mapping]], records: Sequence[Mapping], *, ours: Callable[[str], bool],
              intents: Iterable[str] = (), lots: Optional[Mapping[str, float]] = None, now_ms: Optional[int] = None,
              grace_s: float = GRACE_S, why_unknown: str = "", at: Optional[str] = None) -> Report:
    """The report. Pure: no reads, no writes, no clock but now_ms.
    expected: {coin: size} the book expects the account to hold, in the venue's units; None when it could not be built (why_unknown).
    venue_pos: {coin: size} as the venue reports it; None when unread. open_orders: rows with cloid, coin, side (+1/-1), sz; None when
    unread. records: the in-flight records with no recorded outcome (inflight.pending), each with "venue" as resolve() looked it up.
    ours(cloid): an id this book makes. intents: ids of orders meant to rest (resting closes, protective stops) besides the records."""
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    lots = lots or {}
    out: List[Finding] = []
    # ---- positions
    if expected is None:
        out.append(_f(BOOK_UNKNOWN, f"the book's expected positions could not be built ({why_unknown or 'no reason recorded'}), so positions were not compared"))
    if venue_pos is None:
        out.append(_f(VENUE_UNREADABLE, "the venue's positions could not be read, so positions were not compared"))
    if expected is not None and venue_pos is not None:
        for c in sorted(set(expected) | set(venue_pos)):
            e, v = float(_num(expected.get(c)) or 0.0), float(_num(venue_pos.get(c)) or 0.0)
            tol = tolerance(_num(lots.get(c)), e, v)
            if abs(e) <= tol and abs(v) <= tol:
                continue
            if abs(v - e) <= tol:
                out.append(_f(MATCHED, f"{c}: {v:g} on the venue, as the book expects", c, expected=e, venue=v))
            elif abs(e) <= tol:
                out.append(_f(UNKNOWN_POSITION, f"{c}: the venue holds {v:g} that the book does not know of", c, expected=e, venue=v))
            elif abs(v) <= tol:
                out.append(_f(MISSING_POSITION, f"{c}: the book expects {e:g} but the venue holds none", c, expected=e, venue=v))
            else:
                out.append(_f(SIZE_MISMATCH, f"{c}: the venue holds {v:g} where the book expects {e:g} ({v - e:+g}, more than rounding to the lot)",
                              c, expected=e, venue=v, lot=_num(lots.get(c))))
    # ---- in-flight records: every one is listed by its id
    known = {str(c).lower() for c in intents if c}
    for r in records:
        cid = str(r.get("c") or "").lower()
        known.add(cid)
        coin, look = str(r.get("coin") or ""), dict(r.get("venue") or {})
        age_s = (now_ms - int(_num(r.get("t")) or now_ms)) / 1000.0
        what = f"order {cid} ({coin} {_what(r)}, pass {r.get('pass') or '?'})"
        state = look.get("state")
        if age_s < grace_s or state == "recent":
            out.append(_f(INFLIGHT_RECENT, f"{coin}: {what} went {age_s:.0f} s ago with no outcome yet; too recent to judge", coin, cid, age_s=round(age_s, 1)))
        elif state in inflight.OUTCOMES and state != inflight.ABSENT:
            got = f" ({look['filled']:g} filled)" if _num(look.get("filled")) else ""
            out.append(_f(INFLIGHT_RESOLVED, f"{coin}: {what} had no recorded outcome; the venue says {state}{got}. Not sent again",
                          coin, cid, outcome=state, filled=_num(look.get("filled")), status=look.get("status")))
        elif state == inflight.ABSENT:
            out.append(_f(LOST_INTENT, f"{coin}: {what} was recorded as about to go, but the venue has no order and no fill under its id. "
                                       "Not sent again", coin, cid, age_s=round(age_s, 1)))
        else:
            out.append(_f(INFLIGHT_UNCHECKED, f"{coin}: {what} has no recorded outcome and could not be looked up "
                                              f"({look.get('detail') or 'not asked'}); it is never sent again and is asked about at the next start",
                          coin, cid, why=look.get("detail")))
    # ---- open orders
    if open_orders is None:
        out.append(_f(VENUE_UNREADABLE, "the venue's open orders could not be read, so resting orders were not checked"))
    else:
        for o in open_orders:
            cid = str(o.get("cloid") or "").lower()
            coin = str(o.get("coin") or "")
            what = f"{SIDE.get(int(_num(o.get('side')) or 0), '?')} {(_num(o.get('sz')) or 0.0):g}"
            if not cid or not ours(cid):
                out.append(_f(FOREIGN_ORDER, f"{coin}: an open order this book did not place ({what}, id {cid or 'none: placed by hand'})", coin, cid))
            elif cid not in known:
                out.append(_f(ORPHAN_ORDER, f"{coin}: an order of ours rests on the venue ({what}, id {cid}) with no record of an intent to place it", coin, cid))
            else:
                out.append(_f(MATCHED, f"{coin}: order {cid} rests on the venue, as recorded", coin, cid))
    out.sort(key=lambda f: (-RANK[f.severity], f.kind, f.coin, f.cloid))
    return Report(book, at or pd.Timestamp(now_ms, unit="ms", tz="UTC").isoformat(timespec="seconds"), out)


# ------------------------------------------------------------------------------------------------ the book's expected positions
def _fill_mine(f: Mapping, ours_fill: Callable[[str], bool], address: str, book_coins: Set[str]) -> bool:
    """A fill that is this book's: under one of its ids, or the venue's liquidation of one of its legs (as check_owned counts it)."""
    c = str(f.get("cloid") or "").lower()
    if c and ours_fill(c):
        return True
    liq = f.get("liquidation")
    return isinstance(liq, dict) and str(liq.get("liquidatedUser") or "").lower() == str(address).lower() and f.get("coin") in book_coins


def _signed(f: Mapping) -> Optional[float]:
    sz = _num(f.get("sz"))
    if sz is None or sz <= 0 or f.get("side") not in ("A", "B"):
        return None
    return sz if f["side"] == "B" else -sz


def _spot(coin) -> bool:
    return str(coin).startswith("@") or "/" in str(coin)


def expected_from_owned(owned: Mapping, fills: Optional[Sequence[Mapping]], ours_fill: Callable[[str], bool],
                        address: str) -> Tuple[Optional[Dict[str, float]], str]:
    """The testnet copy's expected positions: what owned.json says the account held after its last pass, moved by this book's own fills
    since (the rule check_owned applies at each start: fills with an id already accounted are not counted twice; a snapshot without
    that list counts only fills after its time). Perps only: the HYPE hedge's spot is on the paper shadow. (None, why) when the fills
    could not be read in full."""
    base = {str(c): float(q) for c, q in (owned.get("perp") or {}).items() if _num(q) is not None}
    if not owned.get("cloids"):
        return base, ""                              # nothing sent since the snapshot was first written
    if fills is None:
        return None, "the account's fills since the last snapshot could not be read in full"
    seen = set(owned.get("accounted_fill_ids") or [])
    at_ms = int(_num(owned.get("at_ms")) or 0)
    strict = "accounted_fill_ids" not in owned
    out = dict(base)
    for f in fills:
        if not isinstance(f, Mapping) or _spot(f.get("coin")) or not _fill_mine(f, ours_fill, address, set(base)):
            continue
        t = int(_num(f.get("time")) or 0)
        ident = f"{f.get('coin')}:{f.get('tid')}"
        if t < at_ms or (strict and t <= at_ms) or ident in seen:
            continue
        q = _signed(f)
        if q is None:
            return None, f"a fill of this book ({ident}) has no readable size or side"
        seen.add(ident)
        out[str(f["coin"])] = out.get(str(f["coin"]), 0.0) + q
    return out, ""


def expected_from_fills(baseline: Mapping, fills: Optional[Sequence[Mapping]], ours_fill: Callable[[str], bool], address: str,
                        armed_at: str, armed_ms: int) -> Tuple[Optional[Dict[str, float]], Optional[dict], str]:
    """Mainnet's expected positions: flat when armed (readiness refuses to arm otherwise), moved by every fill of this machine's since.
    The running total is kept in reconcile.json ("ledger"), keyed by coin:tid over a rolling lookback window (LATE_FILL_LOOKBACK_MS) so
    fills Hyperliquid lists late or out of order are still counted once (DST-3). Returns (positions, the ledger to keep, why) with
    (None, None, why) when the fills could not be read in full."""
    led = dict(baseline or {})
    if led.get("armed_at") != armed_at:
        led = {"armed_at": armed_at, "at_ms": int(armed_ms), "floor_ms": int(armed_ms), "tids_at": [], "seen": {}, "pos": {}}
    if fills is None:
        return None, None, "this machine's fills since it was armed could not be read in full"
    pos = {str(c): float(q) for c, q in (led.get("pos") or {}).items()}
    at_ms, at_tids = int(led.get("at_ms") or 0), set(led.get("tids_at") or [])
    has_seen = isinstance(led.get("seen"), Mapping)
    # Legacy ledgers written before `seen` existed already counted fills < at_ms without listing their ids; keep floor_ms = at_ms so
    # upgrading cannot double-count them. New ledgers track every accounted coin:tid back to floor_ms.
    floor_ms = int(led.get("floor_ms")) if (has_seen and led.get("floor_ms") is not None) else (int(armed_ms) if has_seen else at_ms)
    seen: Dict[str, int] = {str(k): int(_num(v) or 0) for k, v in (led.get("seen") or {}).items()} if has_seen else {}
    for f in sorted((x for x in fills if isinstance(x, Mapping)), key=lambda x: int(_num(x.get("time")) or 0)):
        if _spot(f.get("coin")) or not _fill_mine(f, ours_fill, address, set(pos)):
            continue
        t, tid = int(_num(f.get("time")) or 0), str(f.get("tid"))
        ident = f"{f.get('coin')}:{tid}"
        if t < floor_ms or ident in seen or (not has_seen and t == at_ms and tid in at_tids):
            continue
        q = _signed(f)
        if q is None:
            return None, None, f"a fill of this machine ({ident}) has no readable size or side"
        pos[str(f["coin"])] = pos.get(str(f["coin"]), 0.0) + q
        seen[ident] = t
        if t > at_ms:
            at_ms, at_tids = t, set()
        if t == at_ms:
            at_tids.add(tid)
    new_floor = max(floor_ms, int(armed_ms), at_ms - LATE_FILL_LOOKBACK_MS)
    seen = {k: v for k, v in seen.items() if v >= new_floor}
    pos = {c: q for c, q in pos.items() if abs(q) > 1e-12}
    return pos, {"armed_at": armed_at, "at_ms": at_ms, "floor_ms": new_floor, "tids_at": sorted(at_tids), "seen": seen, "pos": pos}, ""


# ------------------------------------------------------------------------------------------------ thin readers (public info reads)
Info = Callable[[dict], object]


def venue_positions(info: Info, address: str, dexes: Sequence[str]) -> Dict[str, float]:
    """{coin: size} from the clearinghouse of each dex. Raises when one cannot be read: half a picture is not a picture."""
    out: Dict[str, float] = {}
    for dex in dexes:
        st = info({"type": "clearinghouseState", "user": address, **({"dex": dex} if dex else {})})
        if not isinstance(st, Mapping):
            raise ValueError("the clearinghouse answer is not an object")
        for a in st.get("assetPositions") or []:
            p = (a or {}).get("position") or {}
            q = _num(p.get("szi"))
            if q:
                out[str(p["coin"])] = out.get(str(p["coin"]), 0.0) + q
    return out


def open_orders(info: Info, address: str, dexes: Sequence[str]) -> List[dict]:
    """Every open order on each dex (frontendOpenOrders carries the client id and trigger orders): cloid, coin, side, sz, oid."""
    out, seen = [], set()
    for dex in dexes:
        rows = info({"type": "frontendOpenOrders", "user": address, **({"dex": dex} if dex else {})})
        if not isinstance(rows, list):
            raise ValueError("the open orders answer is not a list")
        for o in rows:
            if not isinstance(o, Mapping):
                continue
            key = (o.get("oid"), str(o.get("cloid") or "").lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({"cloid": str(o.get("cloid") or "").lower(), "coin": str(o.get("coin") or ""), "oid": o.get("oid"),
                        "side": {"A": -1, "B": 1}.get(o.get("side"), 0), "sz": _num(o.get("sz")), "trigger": bool(o.get("isTrigger"))})
    return out


def fills_since(info: Info, address: str, since_ms: int, pages: int = FILL_PAGES) -> Optional[List[dict]]:
    """The account's fills from since_ms, page by page (FILL_PAGE a page). None when they cannot all be read."""
    out: List[dict] = []
    start = int(since_ms)
    for _ in range(pages):
        rows = info({"type": "userFillsByTime", "user": address, "startTime": start})
        if not isinstance(rows, list):
            return None
        out += [r for r in rows if isinstance(r, Mapping)]
        if len(rows) < FILL_PAGE:
            seen, uniq = set(), []
            for r in out:                            # pages overlap on their boundary millisecond
                k = (r.get("coin"), r.get("tid"), r.get("time"))
                if k not in seen:
                    seen.add(k)
                    uniq.append(r)
            return uniq
        start = max(int(_num(r.get("time")) or start) for r in rows)
    return None


def lot_sizes(info: Info, dexes: Sequence[str]) -> Dict[str, float]:
    """{coin: one lot} from each dex's meta (10 ** -szDecimals). A dex whose meta cannot be read gives none, and its coins are
    compared at float precision instead."""
    out: Dict[str, float] = {}
    for dex in dexes:
        try:
            meta = info({"type": "meta", **({"dex": dex} if dex else {})})
            for u in (meta or {}).get("universe") or []:
                d = _num(u.get("szDecimals"))
                if u.get("name") and d is not None:
                    out[str(u["name"])] = 10.0 ** -int(d)
        except Exception:                            # requests and JSON raise many types: a tighter comparison, never none
            continue
    return out


def resolve(info: Info, address: str, records: Sequence[Mapping], fills: Optional[Sequence[Mapping]], now_ms: int,
            grace_s: float = GRACE_S) -> List[dict]:
    """Each in-flight record with "venue": what the venue says of its client id. orderStatus by client id first, then the fills (read
    by the caller from before the oldest record) under that id. Records younger than grace_s are not asked about. Nothing is sent."""
    out = []
    for r in records:
        r = dict(r)
        cid = str(r.get("c") or "").lower()
        if (now_ms - int(_num(r.get("t")) or now_ms)) / 1000.0 < grace_s:
            r["venue"] = {"state": "recent"}
            out.append(r)
            continue
        try:
            ans = info({"type": "orderStatus", "user": address, "oid": cid})
            kind = ans.get("status") if isinstance(ans, Mapping) else None
            if kind not in ("order", "unknownOid"):
                raise ValueError(f"orderStatus answered {str(kind)[:40]!r}")
        except Exception as e:                       # this one stays open: never re-sent, asked again next time
            r["venue"] = {"state": None, "detail": f"orderStatus {type(e).__name__}"}
            out.append(r)
            continue
        inner = ans.get("order") if kind == "order" and isinstance(ans.get("order"), Mapping) else {}
        status = str(inner.get("status") or "")
        oid = (inner.get("order") or {}).get("oid") if isinstance(inner.get("order"), Mapping) else None
        got = [f for f in fills or [] if str(f.get("cloid") or "").lower() == cid or (oid is not None and str(f.get("oid")) == str(oid))]
        size = sum(_num(f.get("sz")) or 0.0 for f in got)
        look: dict = {"status": status or kind}
        if size > 0:
            look.update(state=inflight.FILL, filled=size)
        elif status in ("open", "triggered", "waitingForTrigger"):
            look.update(state=inflight.REST)
        elif status == "filled":
            look.update(state=inflight.FILL, detail="filled by its status; its fills were not seen")
        elif status == "rejected" or status.endswith("Rejected"):
            look.update(state=inflight.REJECT)
        elif status == "canceled" or status.endswith("Canceled"):
            asked = _num((inner.get("order") or {}).get("origSz")) if isinstance(inner.get("order"), Mapping) else None
            left = _num((inner.get("order") or {}).get("sz")) if isinstance(inner.get("order"), Mapping) else None
            if asked is not None and left is not None and left < asked:
                look.update(state=None, detail=f"cancelled with {asked - left:g} filled and no fill seen")
            else:
                look.update(state=inflight.CANCEL)
        elif kind == "unknownOid" and fills is not None:
            look.update(state=inflight.ABSENT)
        else:
            look.update(state=None, detail="no order under its id, and the fills could not be read" if kind == "unknownOid"
                        else f"order status {status or 'unknown'} with no fill seen")
        r["venue"] = look
        out.append(r)
    return out


def write(state: Path, report: Report, extra: Optional[dict] = None) -> dict:
    """state/<book>/reconcile.json, durable. Returns what was written."""
    from ..fsutil import write_durable
    d = {**report.to_dict(), **(extra or {})}
    write_durable(Path(state) / FILE, d, indent=1, default=str)
    return d


def to_ms(now: Optional[pd.Timestamp]) -> int:
    """A pass's time in epoch ms; a time without a zone is UTC, as every pass's `now` is."""
    if now is None:
        return int(time.time() * 1000)
    t = pd.Timestamp(now)
    return int((t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")).timestamp() * 1000)


def _error_report(book: str, now_ms: int, e: BaseException) -> Report:
    return Report(book, pd.Timestamp(now_ms, unit="ms", tz="UTC").isoformat(timespec="seconds"),
                  [_f(VENUE_UNREADABLE, f"reconcile could not run: {type(e).__name__}: {str(e)[:160]}")])


# ------------------------------------------------------------------------------------------------ testnet: the start of each pass
def testnet_pass(state: Path, address: str, post: Callable, now: Optional[pd.Timestamp] = None, runner: str = "") -> Optional[dict]:
    """Called by stack_testnet.run_testnet before anything else in a pass, refused or not. Report only: the pass goes on whatever this
    finds or raises (the caller catches everything). Closes, in the copy's in-flight file, the records the venue has answered for.
    None when no testnet account is set."""
    if not address:
        return None
    from . import exch_stops as xs
    from . import hl_core_exec as hx
    from . import stack_testnet as tn
    state = Path(state)
    now_ms = to_ms(now)
    book = f"testnet:{runner or state.parent.name}"
    info = lambda body: tn._info(post, body)         # noqa: E731
    path = state / inflight.INFLIGHT
    try:
        try:
            owned = hx._load(state / tn.OWNED)
        except Exception:                            # damaged with no readable backup: nothing to expect from
            owned = None
        dexes = list(dict.fromkeys(((owned or {}).get("dexes") or [""]) + (["xyz"] if any(str(c).startswith("xyz:") for c in ((owned or {}).get("perp") or {})) else [])))
        ids = {str(c).lower() for c in ((owned or {}).get("cloids") or [])}
        ours = lambda c: c in ids or tn.is_resting_cloid(c) or xs.is_stop_cloid(c)      # noqa: E731
        intents = set(((hx._load(state / tn.RESTING) or {}).get("resting") or {}).keys())
        intents |= {str((r or {}).get("cloid") or "").lower() for r in (xs.status(state).get("resting") or {}).values() if isinstance(r, Mapping)}
        pend = inflight.pending(path)
        try:
            venue_pos: Optional[Dict[str, float]] = venue_positions(info, address, dexes)
        except Exception:
            venue_pos = None
        try:
            orders: Optional[List[dict]] = open_orders(info, address, dexes)
        except Exception:
            orders = None
        owned_at = _num((owned or {}).get("at_ms"))
        # DST-2: when owned.json already recorded sent cloids but has no at_ms snapshot yet (e.g. an unsnapshotted first pass),
        # read fills from 0 (matching expected_from_owned's at_ms = 0 rule) instead of now_ms.
        base_since = int(owned_at) if (owned_at is not None and owned_at > 0) else (0 if (owned is not None and ids) else now_ms)
        since = min([base_since] + [max(0, int(_num(r.get("t")) or now_ms) - FILL_SLACK_MS) for r in pend])
        try:
            fills = fills_since(info, address, since)
        except Exception:
            fills = None
        if owned is None:
            expected, why = None, f"{tn.OWNED} could not be read"
        else:
            expected, why = expected_from_owned(owned, fills, lambda c: c in ids or xs.is_stop_cloid(c), address)
        looked = resolve(info, address, pend, fills, now_ms)
        rep = reconcile(book, expected, venue_pos, orders, looked, ours=ours, intents=intents, lots=lot_sizes(info, dexes),
                        now_ms=now_ms, why_unknown=why)
        closed = []
        for r in looked:
            st = (r.get("venue") or {}).get("state")
            if st in inflight.OUTCOMES and inflight.record_close(path, r["c"], st, via="reconcile", detail=str((r.get("venue") or {}).get("status") or "")):
                closed.append(r["c"])
        try:
            inflight.compact(path, now_ms)
        except Exception:                            # a record only
            pass
        rep.inputs = {"dexes": dexes, "expected": expected, "venue": venue_pos, "open_orders": None if orders is None else len(orders),
                      "inflight_open": [r["c"] for r in pend], "closed_now": closed, "fills_read": None if fills is None else len(fills)}
    except Exception as e:                           # the report says so; the pass goes on
        rep = _error_report(book, now_ms, e)
    return write(state, rep)


# ------------------------------------------------------------------------------------------------ mainnet: at readiness
def sent_ids(path: Path) -> Set[str]:
    """Every id in mainnet's SENT, read only (mainnet.sent_record rewrites the file; only the armed loop may)."""
    out: Set[str] = set()
    try:
        for ln in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            if isinstance(j, dict) and j.get("c"):
                out.add(str(j["c"]).lower())
    except OSError:
        pass
    return out


def _under(state: Path, p: Path, home: Path) -> Path:
    """mainnet's file p, in the folder state when that is not mainnet's own (tests): its place relative to home kept."""
    try:
        return Path(state) / Path(p).relative_to(home)
    except ValueError:
        return Path(state) / Path(p).name


def mainnet_readiness(address: str, post: Callable, positions: Optional[Mapping[str, float]], state: Optional[Path] = None,
                      now_ms: Optional[int] = None) -> dict:
    """Called by mainnet.readiness with the positions it has just read. Report only: readiness's items, and whether it is ready, do
    not change. Never writes to mainnet's SENT (the loop's file): outcomes it finds for records with none are kept in reconcile.json
    and count as closed from then on."""
    from . import exch_stops as xs
    from . import mainnet as M
    state = Path(state) if state is not None else M.STATE
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    info = lambda body: M.info(body, post)           # noqa: E731
    try:
        prev = json.loads((state / FILE).read_text(encoding="utf-8"))
        prev = prev if isinstance(prev, dict) else {}
    except (OSError, ValueError):
        prev = {}
    dexes = list(xs.DEXES)
    try:
        sent = _under(state, M.SENT, M.STATE)
        ids = sent_ids(sent)
        legacy = set(M._load(_under(state, M.LEGACY_SEEN, M.STATE)).get("cloids") or [])
        legacy |= {str((r or {}).get("cloid") or "").lower() for r in (xs.status(state).get("resting") or {}).values() if isinstance(r, Mapping)}

        def ours(c: str) -> bool:
            return c in ids or (xs.is_own_stop(c) and not xs.is_legacy_stop(c)) or (xs.is_legacy_stop(c) and c in legacy) \
                or c.startswith(M.ORDER_PREFIX + xs.host_tag())
        floor = now_ms - int(RESOLVED_KEEP_D * 86400 * 1000)
        resolved = {c: v for c, v in (prev.get("resolved") or {}).items() if isinstance(v, dict) and int(_num(v.get("t")) or 0) >= floor}
        pend = [r for r in inflight.pending(sent) if r["c"] not in resolved]
        intents = {str((r or {}).get("cloid") or "").lower() for r in (xs.status(state).get("resting") or {}).values() if isinstance(r, Mapping)}
        intents |= set(resolved)
        rec = M.armed(_under(state, M.ARMED, M.STATE))
        armed_at = str((rec or {}).get("at") or "")
        try:
            orders: Optional[List[dict]] = open_orders(info, address, dexes)
        except Exception:
            orders = None
        ledger = None
        if rec is None:                              # not armed: the copy owns nothing, so it expects to hold nothing
            expected, why, fills = {}, "", None
            if pend:
                try:
                    fills = fills_since(info, address, min(int(_num(r.get("t")) or now_ms) for r in pend) - FILL_SLACK_MS)
                except Exception:
                    fills = None
        else:
            try:
                t = pd.Timestamp(armed_at)
                armed_ms = int((t.tz_convert("UTC") if t.tzinfo else t.tz_localize("UTC")).timestamp() * 1000)
            except (ValueError, TypeError):
                armed_ms = now_ms
            led = prev.get("ledger") if isinstance(prev.get("ledger"), dict) else {}
            if led.get("armed_at") == armed_at:
                led_at = int(led.get("at_ms") or armed_ms)
                has_seen = isinstance(led.get("seen"), Mapping)
                led_floor = int(led.get("floor_ms")) if (has_seen and led.get("floor_ms") is not None) else (armed_ms if has_seen else led_at)
                start = max(armed_ms, led_floor, led_at - LATE_FILL_LOOKBACK_MS) if has_seen else max(armed_ms, led_at)
            else:
                start = armed_ms
            start = min([start] + [max(0, int(_num(r.get("t")) or now_ms) - FILL_SLACK_MS) for r in pend])
            try:
                fills = fills_since(info, address, start)
            except Exception:
                fills = None
            expected, ledger, why = expected_from_fills(led, fills, ours, address, armed_at, armed_ms)
            if ledger is None:
                ledger = led or None                 # kept as it was: the next reading tries again from there
        looked = resolve(info, address, pend, fills, now_ms)
        for r in looked:
            st = (r.get("venue") or {}).get("state")
            if st in inflight.OUTCOMES:
                resolved[r["c"]] = {"outcome": st, "t": now_ms, "status": (r.get("venue") or {}).get("status")}
        rep = reconcile("mainnet", expected, None if positions is None else dict(positions), orders, looked, ours=ours, intents=intents,
                        lots=lot_sizes(info, dexes), now_ms=now_ms, why_unknown=why)
        rep.inputs = {"armed": rec is not None, "expected": expected, "venue": None if positions is None else dict(positions),
                      "open_orders": None if orders is None else len(orders), "inflight_open": [r["c"] for r in pend],
                      "fills_read": None if fills is None else len(fills)}
        extra = {"resolved": resolved, **({"ledger": ledger} if ledger else {})}
    except Exception as e:                           # the report says so; readiness goes on
        rep, extra = _error_report("mainnet", now_ms, e), {k: prev[k] for k in ("resolved", "ledger") if k in prev}
    return write(state, rep, extra)


# ------------------------------------------------------------------------------------------------ hl_status
def status_lines(path: Path, label: str, now: pd.Timestamp, alert: bool = True) -> Tuple[List[str], List[str]]:
    """(lines, problems) for hl_status from one reconcile.json: a line for every finding that is not a match, and one problem naming
    the kinds and coins (no sizes, so a size that moves does not make a new episode: hl_status.alert tells it once until it clears).
    A report older than STALE_H is shown as old and raises nothing. alert False: lines only (mainnet while disarmed)."""
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], []
    if not isinstance(d, dict):
        return [], []
    try:
        at = pd.Timestamp(str(d.get("at")))
        at = at.tz_convert(None) if at.tzinfo else at
        n = now.tz_convert(None) if now.tzinfo else now
        age_h = (n - at) / pd.Timedelta(hours=1)
    except (ValueError, TypeError):
        age_h = None
    found = [f for f in d.get("findings") or [] if isinstance(f, dict) and f.get("kind") != MATCHED]
    if not found:
        return [], []
    old = age_h is None or age_h > STALE_H
    head = f"{label} reconcile ({'age unknown' if age_h is None else f'{age_h:.1f} h ago'}, report only): {len(found)} finding(s)"
    lines = [head] + ["  " + str(f.get("line"))[:240] for f in found[:8]] + ([f"  and {len(found) - 8} more in {path}"] if len(found) > 8 else [])
    serious = [f for f in found if RANK.get(str(f.get("severity")), 0) >= RANK[WARN]]
    if old or not alert or not serious:
        return lines, []
    kinds: Dict[str, Set[str]] = {}
    for f in serious:
        kinds.setdefault(str(f.get("kind")).replace("_", " "), set()).add(str(f.get("coin") or "-"))
    named = "; ".join(f"{k} {','.join(sorted(c))[:80]}" for k, c in sorted(kinds.items()))
    return lines, [f"{label}: the venue and the book disagree ({named}). Report only, nothing was changed: read {path}"]
