"""The pre-trade order gate: every order a cycle has planned is checked here just before it goes, and each gets PASS or BLOCK with a reason.

Paper and testnet only, as the rest of the order path. The idea is taken from an outside pack (day-trader-skill's trader-risk, which runs a
checklist on every order, and trader-broker, which shows a plain-words ticket first) and fitted to a portfolio rebalancer. The gate can only
remove orders from a cycle. It never adds, enlarges or speeds one up, and the Risk Officer and the Executioner keep every limit they had.
docs/HL_EDGE.md has the section on it.

Reductions are never blocked, except a malformed order, as getting out must always be possible. A reduction is a reduce-only order, or a sell
of the hedge coin that brings spot plus perp nearer zero without crossing it (the short that backs spot already bought this cycle).

Any other order is blocked when:
  format     no coin, a side that is not +1 or -1, or a quantity or price that is not a finite positive number (reductions too)
  duplicate  a client order id already in this cycle (reductions too), or a second opening order on one coin
  target     the coin has no approved target, or the order's side is against the target's
  position   the position after the order would be past its target or past the coin cap (a part in a million is allowed for rounding)
  size       its notional is over MAX_ORDER_EQUITY of equity. The hedge coin is left to the Executioner's own clip, max_order_frac
  cycle      the cycle plans more than MAX_ORDERS_CYCLE orders. No normal cycle comes near it, so the whole cycle is reductions only
  day count  MAX_ORDERS_DAY orders already sent this UTC day, counted in <state>/order_gate.json
  day loss   equity is DAY_LOSS_SOFT of the runner's day-loss limit below the day's start (risk.json): no new risk until the UTC day ends.
             The hard limit, hl_core_exec.check_halt, still flattens the book at the full figure.

Missing data blocks: no day start for today, an unreadable count (the rest of that day is then reductions only), equity that is not a finite
positive number, no spot holding for the hedge (its sells are then not counted as reductions), a position that is not a finite number,
and a limit (coin cap, day-loss limit or share, order size cap) that is not a finite number.

Tickets: one plain-words line per order, PASS or BLOCK and why, appended to <state>/tickets.log before the first order goes. The orders
that pass are added to the day's count at the same moment. Should either write fail, the Executioner sends reductions only.

Venue skips: an order the venue cannot take (under its minimum order value, the testnet copy) is taken out before the gate and never
counted as sent. The Executioner sets venue_skipped just before check, and each is ticketed as a SKIP line. One skipped by the venue
only at submit, after the gate, is given back with release().
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
from datetime import date
from decimal import Context, Decimal, DecimalException, Inexact, localcontext
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from ..fsutil import read_json_safe, write_durable

GATE_FILE = "order_gate.json"
TICKETS = "tickets.log"
# Thresholds, set 2026-11-12 from every journal in state/hl_core_exec (docs/HL_EDGE.md has the replay). The largest seen, against each:
MAX_ORDERS_CYCLE = 200        # 72 orders in one cycle (stack_max paper), 50 on the testnet copy
MAX_ORDERS_MINUTE = 200       # OMS M4: rolling 60-second cap on opening submissions (stops runaway retry loops)
MINUTE_WINDOW_S = 60.0
MAX_ORDERS_DAY = 1200         # 392 orders in one UTC day (the stack_max testnet copy on 2026-11-11, its paper shadow legs counted)
MAX_ORDER_EQUITY = 0.40       # 0.148 of equity in one order on any coin but the hedge (stack_max paper); hl_core's coin cap is 0.40
DAY_LOSS_SOFT = 0.5           # of the runner's day-loss limit: 4 % for the stacks (limit 8 %), 1.5 % for hl_core (3 %). Worst day seen 0.9 %
TOL = 1e-6
TOL_DEC = Decimal("1e-6")
O4_MAX_ALERT_AGE_MS = 30_000
O4_MAX_FUTURE_SKEW_MS = 60_000
APEX_SELF_DEFENCE_NO_HOLD = "APEX_SELF_DEFENCE_NO_HOLD"
APEX_MANIPULATION_ALERT_INVALID = "APEX_MANIPULATION_ALERT_INVALID"


def _now_epoch_s(now) -> float:
    """UTC epoch seconds for `now` (naive timestamps are UTC per GROUND_TRUTH)."""
    ts = now.timestamp() if getattr(now, "tzinfo", None) is not None else now.replace(tzinfo=None).timestamp()
    # pandas Timestamp.timestamp() interprets naive as UTC; stdlib datetime.timestamp() uses local time.
    if type(now).__module__.startswith("datetime") and getattr(now, "tzinfo", None) is None:
        from datetime import timezone
        return float(now.replace(tzinfo=timezone.utc).timestamp())
    return float(ts)


def _finite_pos(x) -> bool:
    try:
        return math.isfinite(float(x)) and float(x) > 0
    except (TypeError, ValueError):
        return False


def _load(path: Path) -> dict:
    """{} when there is none; a damaged file falls back to its .bak, and raises only with neither readable (fsutil.read_json_safe)."""
    return read_json_safe(Path(path), {}, strict=True)


def _save(path: Path, d: dict) -> None:
    """Durable: flushed to disk before the rename, the last good version kept as .bak (fsutil.write_durable, lane E1)."""
    write_durable(Path(path), json.dumps(d, indent=1))


def _sides(q: float) -> str:
    return "long" if q > 0 else "short"


def _unique_object(pairs) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manipulation alert key")
        result[key] = value
    return result


def _validate_alert_numbers(value) -> None:
    if isinstance(value, Mapping):
        for child in value.values():
            _validate_alert_numbers(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _validate_alert_numbers(child)
    elif ((isinstance(value, Decimal) and not value.is_finite()) or
          (isinstance(value, float) and not math.isfinite(value))):
        raise ValueError("non-finite manipulation alert data")


def _verify_alert_seal(alert: Mapping) -> None:
    """W62 B16: a sealed O4 snapshot (apex.liq_desk.o4_alert_writer, `alert_sha256` over the canonical body) must match its
    seal, so a hand-edited or partly rewritten file cannot clear a veto. The bare {now_ms, o4_vetoed_tokens} form carries
    no seal and stays valid. The writer's body holds only str/int/bool/null (Decimals as strings), so a Decimal here means
    the body is not the writer's and json.dumps raises TypeError: the reader fails closed."""
    if "alert_sha256" not in alert:
        return
    seal = alert["alert_sha256"]
    if type(seal) is not str or len(seal) != 64:
        raise ValueError("invalid manipulation alert seal")
    body = {k: v for k, v in alert.items() if k != "alert_sha256"}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    if not hmac.compare_digest(hashlib.sha256(canon.encode("utf-8")).hexdigest(), seal):
        raise ValueError("manipulation alert seal mismatch")


def _alert_tokens(alert, now_s: float) -> frozenset[str]:
    if not isinstance(alert, Mapping):
        raise ValueError("manipulation alert must be an object")
    stamp = alert.get("now_ms")
    if (type(stamp) is not int or stamp <= 0 or
            not -O4_MAX_FUTURE_SKEW_MS <= Decimal(str(now_s)) * 1000 - stamp <= O4_MAX_ALERT_AGE_MS):
        raise ValueError("manipulation alert is stale or has an invalid timestamp")
    _validate_alert_numbers(alert)
    _verify_alert_seal(alert)
    clear = False
    if "o4_vetoed_tokens" in alert:
        tokens = alert["o4_vetoed_tokens"]
    else:
        defence = alert["self_defence"]
        verdict = defence["verdict"]
        if verdict not in (APEX_SELF_DEFENCE_NO_HOLD, "CLEAR"):
            raise ValueError("unrecognized O4 verdict")
        active = verdict == APEX_SELF_DEFENCE_NO_HOLD
        if defence.get("apex_self_defence_no_hold", active) is not active:
            raise ValueError("conflicting O4 verdict")
        clear = not active
        tokens = [alert["token"]]
    if not isinstance(tokens, list) or any(not isinstance(t, str) or not t or t != t.strip() for t in tokens):
        raise ValueError("invalid O4 token list")
    return frozenset() if clear else frozenset(t.upper() for t in tokens)


class OrderGate:
    """One cycle's gate. state: the runner's folder. now: the cycle's naive UTC time. max_coin: the Risk Officer's coin cap.
    day_start: the equity the UTC day started at (risk.json), None when unknown. max_day: the runner's day-loss limit, as a share.
    spot_qty: the hedge coin's spot held when the orders go, None when it could not be read. The caller sets it just before execute.
    O4 is opt-in via an alert object or path (also APEX_MANIPULATION_ALERT_PATH). A configured file must contain
    a fresh O4 snapshot, with an empty o4_vetoed_tokens list for a clear snapshot. A sealed snapshot (alert_sha256) must
    match its seal. Any invalid snapshot blocks opening orders only; reductions always pass."""

    def __init__(self, state: Path, now, max_coin: float, day_start: Optional[float], max_day: float, hedge_coin: str = "HYPE",
                 spot_qty: Optional[float] = 0.0, label: str = "", venue: str = "",
                 max_orders_cycle: Optional[int] = None, max_orders_day: Optional[int] = None,
                 max_order_equity: Optional[float] = None, day_loss_soft: Optional[float] = None,
                 max_orders_minute: Optional[int] = None, *, manipulation_alert_path: str | Path | None = None,
                 manipulation_alert: Optional[Mapping] = None):
        self.state, self.now, self.max_coin, self.day_start, self.max_day = Path(state), now, float(max_coin), day_start, float(max_day)
        self.hedge_coin, self.spot_qty, self.label, self.venue = hedge_coin, spot_qty, label or str(state), venue
        self.max_orders_cycle = int(MAX_ORDERS_CYCLE if max_orders_cycle is None else max_orders_cycle)      # the module's figures, read now
        self.max_orders_minute = int(MAX_ORDERS_MINUTE if max_orders_minute is None else max_orders_minute)
        self.max_orders_day = int(MAX_ORDERS_DAY if max_orders_day is None else max_orders_day)
        self.max_order_equity = float(MAX_ORDER_EQUITY if max_order_equity is None else max_order_equity)
        self.day_loss_soft = float(DAY_LOSS_SOFT if day_loss_soft is None else day_loss_soft)
        self.day = str(now.date())
        self._now_s = _now_epoch_s(now)
        self.manipulation_alert_path = manipulation_alert_path
        if manipulation_alert_path is None:
            self.manipulation_alert_path = os.getenv("APEX_MANIPULATION_ALERT_PATH") or None
        self.manipulation_alert = manipulation_alert
        self._count: Optional[int] = None
        self._recent: Optional[List[List[float]]] = None
        self._note = ""
        self.venue_skipped: Dict[str, str] = {}             # {coin: why}, orders the venue cannot take, set by the Executioner before check
        self._reserved = 0
        self.net_spot = False                               # mainnet's spot leg (hl_core_exec.cycle): the hedge coin's cap is on perp plus spot

    # ------------------------------------------------------------------ the day's and minute's counts
    def _load_counts(self) -> None:
        if self._count is not None:
            return
        try:
            path = self.state / GATE_FILE
            if not path.exists():
                self._count = 0
                self._recent = []
            else:
                d = _load(path)
                stored_day, count = d["day"], d["orders"]
                if (type(count) is not int or count < 0 or not isinstance(stored_day, str)
                        or date.fromisoformat(stored_day).isoformat() != stored_day or stored_day > self.day):
                    raise ValueError("invalid counter or UTC day")
                self._count = count if stored_day == self.day else 0
                raw_recent = d.get("recent", [])
                if not isinstance(raw_recent, list):
                    raise ValueError("invalid recent counter")
                cutoff = self._now_s - MINUTE_WINDOW_S
                kept: List[List[float]] = []
                for item in raw_recent:
                    if not (isinstance(item, list) and len(item) == 2):
                        raise ValueError("invalid recent entry")
                    ts, cnt = item
                    if not (isinstance(ts, (int, float)) and math.isfinite(float(ts)) and type(cnt) is int and cnt >= 0):
                        raise ValueError("invalid recent entry values")
                    if float(ts) > cutoff and cnt > 0:
                        kept.append([float(ts), cnt])
                self._recent = kept
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as e:
            self._count = self.max_orders_day
            self._recent = [[self._now_s, self.max_orders_minute]]
            self._note = f"day count unreadable ({type(e).__name__}), so the rest of {self.day} is reductions only"

    def sent_today(self) -> int:
        """Orders sent this UTC day before this cycle. An unreadable count is taken as the cap, so the rest of the day is reductions only."""
        self._load_counts()
        return int(self._count or 0)

    def sent_minute(self) -> int:
        """Submissions reserved within the trailing MINUTE_WINDOW_S seconds (OMS M4)."""
        self._load_counts()
        return sum(int(cnt) for _, cnt in (self._recent or []))

    def record(self, sent: Iterable, submission_counts: Optional[Mapping[str, int]] = None) -> int:
        """Adds orders to the day's and minute's counts, before they go, so a crash part way overcounts rather than under. Returns the new day count."""
        added = sum(1 if submission_counts is None else submission_counts[o.cloid] for o in sent)
        n = self.sent_today() + added
        recent = list(self._recent or [])
        if added > 0:
            recent.append([round(self._now_s, 3), int(added)])
        self.state.mkdir(parents=True, exist_ok=True)
        _save(self.state / GATE_FILE, {"day": self.day, "orders": n, "at": self.now.isoformat(), "recent": recent})
        self._count = n
        self._recent = recent
        return n

    def release(self, n: int) -> int:
        """Takes back up to n of this cycle's reserved submissions that the venue skipped at submit (under its minimum), so they are not
        counted as sent. Never more than this cycle reserved. Returns the new day count."""
        k = min(max(int(n), 0), self._reserved)
        if not k:
            return self.sent_today()
        self._reserved -= k
        n2 = max(self.sent_today() - k, 0)
        recent = [list(x) for x in (self._recent or [])]
        rem = k
        while rem > 0 and recent:
            take = min(rem, int(recent[-1][1]))
            recent[-1][1] = int(recent[-1][1]) - take
            rem -= take
            if recent[-1][1] <= 0:
                recent.pop()
        _save(self.state / GATE_FILE, {"day": self.day, "orders": n2, "at": self.now.isoformat(), "recent": recent})
        self._count = n2
        self._recent = recent
        return n2

    # ------------------------------------------------------------------ the checks
    def _read_manipulation_alert(self) -> frozenset[str] | None:
        try:
            tokens = frozenset()
            if self.manipulation_alert_path is not None:
                # A previous valid .bak cannot clear a damaged or missing current snapshot.
                raw = Path(self.manipulation_alert_path).read_text(encoding="utf-8")
                alert = json.loads(raw, object_pairs_hook=_unique_object, parse_float=Decimal, parse_constant=Decimal)
                tokens = _alert_tokens(alert, self._now_s)
            if self.manipulation_alert is not None:
                tokens |= _alert_tokens(self.manipulation_alert, self._now_s)
            return tokens
        except (OSError, ValueError, TypeError, KeyError, DecimalException, RecursionError):
            return None

    def check_manipulation_veto(self, order, pos: Mapping[str, float], passed: List,
                                tokens: frozenset[str] | None) -> Optional[str]:
        if order.reduce_only or self._reduces(order, pos, passed):
            return None
        if tokens is not None and order.coin.upper() not in tokens:
            return None
        try:
            current = Decimal(str(pos.get(order.coin, 0)))
            qty = Decimal(str(order.qty))
            if current.is_finite() and qty.is_finite() and qty > 0:
                with localcontext(Context(prec=50)) as ctx:
                    ctx.traps[Inexact] = True
                    reducible = -order.side * current
                    if order.coin == self.hedge_coin and order.side == -1 and self.spot_qty is not None:
                        spot = Decimal(str(self.spot_qty))
                        if spot.is_finite() and spot > 0:
                            reducible = current + spot
                    if reducible > 0:
                        # A same-side order could already have filled, so count it against the exit capacity.
                        reserved = sum((Decimal(str(o.qty)) for o in passed if o.coin == order.coin and o.side == order.side), Decimal(0))
                        tol = TOL_DEC * max(reducible, Decimal("1"))
                        if reserved < reducible and reserved + qty <= reducible + tol:
                            return None
        except DecimalException:
            pass
        return APEX_MANIPULATION_ALERT_INVALID if tokens is None else APEX_SELF_DEFENCE_NO_HOLD

    def _reduces(self, o, pos: Mapping[str, float], passed: List = ()) -> bool:
        if o.reduce_only:
            return True
        if o.coin != self.hedge_coin or o.side != -1 or self.spot_qty is None:
            return False
        raw_cur = pos.get(o.coin, 0.0)
        if any(isinstance(v, bool) for v in (self.spot_qty, o.qty, raw_cur)):
            return False
        try:
            spot, qty, cur, already = float(self.spot_qty), float(o.qty), float(raw_cur), 0.0
            for p in passed:
                if p.coin == o.coin and p.side == o.side:
                    if isinstance(p.qty, bool):
                        return False
                    already += float(p.qty)
        except (TypeError, ValueError, OverflowError):
            return False
        if not (math.isfinite(spot) and spot >= 0 and math.isfinite(qty) and qty > 0 and math.isfinite(cur) and math.isfinite(already)):
            return False
        net = spot + cur - already
        return net > 0 and net - qty >= -TOL * max(net, 1.0)

    def day_loss(self, equity: float) -> Optional[float]:
        if not _finite_pos(self.day_start) or not _finite_pos(equity):
            return None
        return 1.0 - float(equity) / float(self.day_start)

    def check(self, orders: List, d, equity: float, pos: Mapping[str, float], *,
              submission_counts: Optional[Mapping[str, int]] = None) -> Tuple[List, Dict[str, str], dict]:
        """(orders that pass, {coin: why} for those blocked, a summary for the journal). Orders are taken in the plan's order, reductions first.
        Writes every parent ticket before returning. submission_counts reserves every child before any goes;
        absent this mapping, each parent is one submission. Size/target checks still apply to the whole parent."""
        counts = {o.cloid: 1 if submission_counts is None else submission_counts[o.cloid] for o in orders}
        if any(type(n) is not int or n < 1 for n in counts.values()):
            raise ValueError("submission counts must be positive integers")
        planned_submissions = sum(counts[o.cloid] for o in orders)
        targets = dict(getattr(d, "targets", {}) or {})
        cycle_id = getattr(d, "cycle_id", "")
        eq_ok = _finite_pos(equity)
        before = self.sent_today()
        before_min = self.sent_minute()
        loss = self.day_loss(equity)
        soft = self.day_loss_soft * self.max_day
        whole: List[str] = []                                  # reasons that hold every opening order in the cycle
        if not eq_ok:
            whole.append(f"equity: {equity!r} is not a finite positive number")
        # A NaN limit compares False against everything, so `x > nan` would silently turn its check off: fail closed instead.
        bad_limits = [f"{k} {v!r}" for k, v in (("coin cap", self.max_coin), ("day-loss limit", self.max_day),
                                                ("order size cap", self.max_order_equity), ("day-loss soft share", self.day_loss_soft))
                      if not math.isfinite(v)]
        if bad_limits:
            whole.append("limits: " + ", ".join(bad_limits) + " not a finite number")
        if planned_submissions > self.max_orders_cycle:
            whole.append(f"cycle: {planned_submissions} submissions planned, over the {self.max_orders_cycle} a cycle that no normal cycle comes near")
        if loss is None:
            whole.append(f"day loss: no start of day {self.day} to measure from")
        elif loss >= soft - 1e-12:
            whole.append(f"day loss: {loss:.2%} since the start of {self.day}, at or past {soft:.2%} ({self.day_loss_soft:.0%} of the {self.max_day:.0%} limit): "
                         "no new risk until the UTC day ends")
        if self._note:
            whole.append(self._note)
        passed, blocked, lines = [], {}, []
        blocked_codes = {}
        alert_pending = self.manipulation_alert_path is not None or self.manipulation_alert is not None
        alert_tokens = frozenset()
        reserved = 0
        cloids, opened = set(), set()
        for i, o in enumerate(orders, 1):
            why: List[str] = []
            fmt_ok = isinstance(o.coin, str) and o.coin and o.side in (1, -1) and _finite_pos(o.qty) and _finite_pos(o.mid)
            if not fmt_ok:
                why.append(f"format: coin {o.coin!r}, side {o.side!r}, qty {o.qty!r}, price {o.mid!r}")
            if o.cloid in cloids:
                why.append(f"duplicate: client id {o.cloid} already in this cycle")
            reduces = fmt_ok and self._reduces(o, pos, passed)
            if fmt_ok and not o.reduce_only:
                cur = float(pos.get(o.coin, 0.0))
                usd = o.qty * o.mid
                if not reduces:
                    if alert_pending:
                        alert_tokens = self._read_manipulation_alert()
                        alert_pending = False
                    if alert_tokens is None or alert_tokens:
                        code = self.check_manipulation_veto(o, pos, passed, alert_tokens)
                        if code is not None:
                            why.append(code)
                            blocked_codes[o.coin] = code
                    why.extend(whole)
                    if not math.isfinite(cur):          # NaN failed `cur * side >= 0`, so the position check measured from flat
                        why.append(f"position: {o.coin} held {cur!r}, not a finite number")
                    if before + reserved + counts[o.cloid] > self.max_orders_day:
                        why.append(f"day count: {before} submissions reserved on {self.day}, {reserved} passed in this cycle and "
                                   f"{counts[o.cloid]} needed for this order, the cap is {self.max_orders_day}")
                    if before_min + reserved + counts[o.cloid] > self.max_orders_minute:
                        why.append(f"minute count: {before_min} submissions in the last {int(MINUTE_WINDOW_S)}s, {reserved} passed in this cycle and "
                                   f"{counts[o.cloid]} needed for this order, the cap is {self.max_orders_minute}")
                    if o.coin in opened:
                        why.append(f"duplicate: a second opening order on {o.coin} in this cycle")
                    if o.coin != self.hedge_coin and eq_ok and usd > self.max_order_equity * equity * (1 + TOL):
                        why.append(f"size: ${usd:,.2f} is {usd / equity:.1%} of equity, over the {self.max_order_equity:.0%} an order")
                    w = targets.get(o.coin)
                    if w is None or isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(w) or w == 0:
                        why.append(f"target: {o.coin} has no approved target to open toward")
                    elif (w > 0) != (o.side > 0):
                        why.append(f"target: a {'buy' if o.side > 0 else 'sell'} against the target {w:+.4f}")
                    elif eq_ok:
                        base = cur if cur * o.side >= 0 else 0.0     # a flip's close goes first, as a reduce-only order of its own
                        after = abs(base + o.side * o.qty) * o.mid / equity
                        if after > abs(w) * (1 + TOL) + 1e-9:
                            why.append(f"position: {o.coin} would be {after:.4f} of equity, past its target {abs(w):.4f}")
                        if self.net_spot and o.coin == self.hedge_coin and _finite_pos(self.spot_qty):
                            after = abs(base + o.side * o.qty + float(self.spot_qty)) * o.mid / equity     # the pair's net exposure
                        if after > self.max_coin * (1 + TOL) + 1e-9:
                            why.append(f"position: {o.coin} would be {after:.4f} of equity, past the coin cap {self.max_coin:.2f}")
            ok = not why
            if ok:
                passed.append(o)
                reserved += counts[o.cloid]
                if not o.reduce_only:
                    opened.add(o.coin)
            else:
                blocked[o.coin] = "order gate: " + "; ".join(why)
            cloids.add(o.cloid)
            ticket = self._ticket(i, len(orders), o, ok, why, equity, pos, targets, reduces)
            lines.append(ticket + (f" [{counts[o.cloid]} child submissions]" if counts[o.cloid] > 1 else ""))
        head = (f"{self.now.isoformat()} {self.label} {cycle_id} {self.venue}: {len(orders)} order(s), equity "
                f"{'$%s' % format(equity, ',.2f') if eq_ok else repr(equity)}, day loss {'unknown' if loss is None else f'{loss:+.2%}'} "
                f"(new risk stops at {soft:.2%}), {before} sent today before this")
        skips = [f"  SKIP {c}: {why}, not sent and not counted" for c, why in sorted((self.venue_skipped or {}).items())]
        if skips:
            head += f", {len(skips)} skipped by the venue"
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.state / TICKETS, "a", encoding="utf-8") as f:
            f.write("\n".join([head] + lines + skips) + "\n")
        sent = self.record(passed, counts)    # reserve all children before submission; failed writes leave reductions only
        self._reserved = reserved
        summary = {"checked": len(orders), "passed": len(passed), "blocked": blocked, "sent_today_before": before, "sent_today": sent,
                   "sent_minute_before": before_min, "sent_minute": self.sent_minute(),
                   "submissions_planned": planned_submissions, "submissions_reserved": reserved,
                   "day_loss": None if loss is None else round(loss, 5), "day_loss_soft": round(soft, 5)}
        if blocked_codes:
            summary["blocked_codes"] = blocked_codes
        return passed, blocked, summary

    def _ticket(self, i: int, n: int, o, ok: bool, why: List[str], equity: float, pos: Mapping[str, float], targets: dict, reduces: bool) -> str:
        """  ORDER 3/50 PASS: SELL 54.7538 ASTER at about 0.639225, $35.00 (3.6% of equity), market IOC, adds to a short toward -0.0360"""
        try:
            usd = float(o.qty) * float(o.mid)
            share = f" ({usd / equity:.1%} of equity)" if _finite_pos(equity) else ""
            what = f"{'BUY' if o.side > 0 else 'SELL'} {float(o.qty):.6g} {o.coin} at about {float(o.mid):.6g}, ${usd:,.2f}{share}"
        except (TypeError, ValueError):
            what = f"{o!r}"
        cur = pos.get(o.coin, 0.0) if isinstance(pos, Mapping) else 0.0
        if o.reduce_only:
            kind = f"reduce-only, cuts a {_sides(cur)}" if cur else "reduce-only"
        elif reduces:
            kind = "hedge: brings spot plus perp nearer flat"
        else:
            w = targets.get(o.coin)
            kind = (f"{'adds to' if cur and (cur > 0) == (o.side > 0) else 'opens'} a {_sides(o.side)} toward {w:+.4f}"
                    if isinstance(w, (int, float)) and math.isfinite(w) else "no target")
        tail = "" if ok else " -- " + "; ".join(why)
        return f"  ORDER {i}/{n} {'PASS' if ok else 'BLOCK'}: {what}, market IOC, {kind}{tail}"
