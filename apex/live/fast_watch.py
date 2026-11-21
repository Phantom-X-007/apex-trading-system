"""A five-minute safety look at the stack runners between their hourly passes. Paper and the testnet copy only; there is no mainnet path.

Trading decisions stay on the hourly schedule. Each pass reads one set of live prices (allMids, plus the builder dex's only when a runner
holds a builder leg), marks each runner's held book without writing it, and compares it with that runner's own limits:
  drawdown from risk.json's peak >= MAX_DD, the day's loss from its day_start >= MAX_DAY_LOSS, held margin use > MARGIN_CAP,
  a held weekend leg paying funding at EMERGENCY_RATE or more against it, or any held coin MOVE_TRIGGER or more from the last hourly mark
  (the prices the paper venue saved at its last look; a limit pass this watch runs looks too, so one move fires once, not every 5 minutes),
  or a held perp leg funding-stopped (stack_exec.FUNDING_STOP_RATE against it for FUNDING_STOP_PRINTS hourly prints): each pass records
  the hour's mainnet funding print in <state>/funding_stop.json, so a new stop is cut within five minutes rather than at the next hour.
Only then does it run that runner's limits-only pass, stack_exec.run(limits_only=True) with runner_args(), which looks again at fresh prices
and acts through the same halt, cut and resize logic as the hourly limits pass. Nothing else here can send an order, and nothing rebuilds
targets unless a limit fires.

The hourly tick (fund_tick at HH:06:30) and this loop share stack_exec.LOCK, so they never write a runner's state at once, and the loop
stays out of minutes :05-:09. Heartbeat: state/hl_core_exec/fast_watch.json; per runner: <state>/last_fast.json. hl_status alerts when the
heartbeat of a running loop is older than 20 minutes.

The testnet copy is looked at too when APEX_STACK_TESTNET names a runner and HL_TESTNET_ADDRESS and HL_TESTNET_KEY are set in this process.
Its real legs are valued from the testnet's clearinghouse (one read, no signing); its paper shadow legs at mainnet prices.

    python -m apex.live.fast_watch --loop        one pass now, then one every five minutes
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple

import pandas as pd
import requests

from .. import http_keepalive
from . import hl_core_exec as hx
from . import stack_exec as se
from . import stack_testnet as tn

RUNNERS = tn.RUNNERS
EVERY_MIN = 5
SKIP_MINUTES = range(5, 10)        # the hourly tick runs its limit passes at HH:06:30
WAKE_OFFSET_S = 20                 # past the minute, so a pass never lands on the boundary
MOVE_TRIGGER = 0.08                # a held coin this far from its last hourly mark runs the limit pass, which re-fits margin at the new prices
HEARTBEAT = Path("state/hl_core_exec/fast_watch.json")
LAST = "last_fast.json"
STALE_MIN = 20                     # hl_status: a running loop's heartbeat older than this is an alert


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def fetch_mids(post: Callable = requests.post, builder: bool = False) -> Dict[str, float]:
    """One allMids read for the main venue; the builder dex only when a runner holds a builder leg."""
    return se.all_mids(post) if builder else hx.mainnet_mids(post)


def all_rates(post: Callable = requests.post) -> Dict[str, float]:
    """Mainnet funding an hour on both dexes, for the funding stop and the weekend legs' emergency rate."""
    return se.hourly_rates(post)


def builder_rates(post: Callable = requests.post) -> Dict[str, float]:
    """The builder dex's funding rates an hour. A market with no rate in the answer is left out (unknown), not read as 0."""
    from .. import ratelimit as rl
    body = {"type": "metaAndAssetCtxs", "dex": "xyz"}
    rl.acquire(rl.info_weight(body), "trade")
    r = post(hx.HL_MAINNET_INFO, json=body, timeout=15)
    r.raise_for_status()
    meta, ctx = r.json()
    return {u["name"]: v for u, c in zip(meta["universe"], ctx) if (v := se._rate(c)) is not None}


class _View:
    """A held book at given prices, shaped like a venue for held_margin_use. Nothing is saved."""

    def __init__(self, equity: float, pos: Dict[str, float], mids: Dict[str, float]):
        self.equity, self.pos, self._m = equity, pos, mids

    def mids(self) -> Dict[str, float]:
        return self._m

    def account(self) -> Tuple[float, Dict[str, float]]:
        return self.equity, dict(self.pos)


class _Spot:
    def __init__(self, qty: float, cash: float):
        self.qty, self.cash = qty, cash

    def holding(self) -> float:
        return self.qty

    def net_value(self, px: float) -> float:
        return self.qty * px + self.cash


def mark_paper(state: Path, mids: Dict[str, float]) -> Tuple[float, Dict[str, float], Dict[str, float], Dict[str, float], _Spot]:
    """(perp equity marked at mids, positions, prices to value them at, the last hourly marks, spot) from the paper files, read only.
    PaperVenue.account() writes every mid into px at each hourly look, so px holds the last hourly cycle's mark for every coin."""
    v, sp = hx._load(Path(state) / "paper_venue.json"), hx._load(Path(state) / "paper_spot.json")
    pos = {c: float(q) for c, q in (v.get("qty") or {}).items() if float(q)}
    marks = {c: float(p) for c, p in (v.get("px") or {}).items()}
    eq = float(v.get("equity", 0.0)) + sum(q * (mids[c] - marks[c]) for c, q in pos.items() if c in mids and c in marks)
    return eq, pos, {**marks, **mids}, marks, _Spot(float(sp.get("qty", 0.0)), float(sp.get("cash", 0.0)))


def mark_testnet(state: Path, mids: Dict[str, float], address: str, post: Callable = requests.post, out: Optional[dict] = None):
    """The testnet copy as StackTestnetVenue sees it: real legs from the testnet's clearinghouse, valued at its own marks, plus the paper shadow.
    out: if given, out["real"] is set to the account's own value (the limits are checked on it too: hl_core_exec._account_halt)."""
    eq, pos, px, marks, spot = mark_paper(Path(state) / "shadow", mids)
    real = 0.0
    rec = hx._load(Path(state) / tn.OWNED)
    owned = rec.get("perp") or {}
    dexes = rec.get("dexes") or ([""] + (["xyz"] if any(c.startswith("xyz:") for c in owned) else []))     # as the last pass read them
    g = tn.gear()                                           # real legs in the runner's units, as StackTestnetVenue.account gives them
    mode = tn.account_mode(post, address)                  # unified: the account's dollars are in the spot wallet (stack_testnet.account_value)
    for dex in dexes:
        v, _, j = tn.account_value(post, address, dex, mode)
        eq += v
        real += v
        for a in j.get("assetPositions") or []:
            p = a.get("position") or {}
            q = float(p.get("szi") or 0.0)
            if q:
                pos[p["coin"]] = pos.get(p["coin"], 0.0) + q / g
                px[p["coin"]] = abs(float(p.get("positionValue") or 0.0) / q)
    if out is not None:
        out["real"] = real
    return eq, pos, px, marks, spot


def weekend_legs(state: Path, now: pd.Timestamp, pos: Dict[str, float]) -> List[str]:
    """Held builder legs that are this weekend's fade, inside its holding window."""
    s, _, hold = se.weekend_of(now)
    saved = hx._load(Path(state) / "fade_legs.json")
    legs = saved.get("targets", {}) if hold and saved.get("sunday") == str(s.date()) else {}
    return sorted(c for c in pos if c.startswith("xyz:") and c in legs)


def _act(runner: str, testnet: bool, now: pd.Timestamp, rates: Optional[Dict[str, float]], env: Mapping[str, str]) -> dict:
    """The runner's limits-only pass, as the hourly tick runs it. The caller holds the lock."""
    kw = {"state": se.STATE, **se.runner_args(runner), **({"rates": rates} if rates else {})}
    if testnet:                                             # its public reads on the kept-alive connection, as the testnet loop's own passes
        return tn.run_testnet(runner, kw, se.run, limits_only=True, now=now, env=env, post=http_keepalive.post)
    return se.run(limits_only=True, now=now, **kw)


def check(runner: str, now: Optional[pd.Timestamp] = None, mids: Optional[Dict[str, float]] = None, testnet: bool = False,
          env: Optional[Mapping[str, str]] = None, act: Callable = _act, post: Callable = requests.post, state: Optional[Path] = None,
          rates_fn: Optional[Callable[[], Dict[str, float]]] = None, modes: Optional[Dict[str, dict]] = None) -> dict:
    """One runner's fast look. Runs its limits-only pass only when a limit is breached, a held leg is funding-stopped, or a held coin has
    moved MOVE_TRIGGER since the last hourly mark; never trades otherwise. It writes only last_fast.json and the funding stop's record. state: the runner's paper folder (the testnet copy is its testnet/ subfolder).
    The caller holds stack_exec.LOCK, as run_pass does."""
    env = os.environ if env is None else env
    now = now if now is not None else _now()
    base = Path(state or {"state": se.STATE, **se.runner_args(runner)}["state"])
    d = base / tn.SUB if testnet else base
    if not (d / "last_run.json").exists():
        return {"status": "not_running"}
    if testnet and (d / tn.REFUSED).exists():
        return {"status": "held", "reason": "the testnet copy is held after a refusal"}
    mids = mids if mids is not None else fetch_mids(post, builder=True)
    out = {"ran": now.isoformat(), "runner": runner, "testnet": testnet, "status": "ok", "reasons": [], "moves": []}
    acct: dict = {}
    try:
        if testnet:
            eq, pos, px, marks, spot = mark_testnet(d, mids, env.get("HL_TESTNET_ADDRESS", "").strip(), post, out=acct)
        else:
            eq, pos, px, marks, spot = mark_paper(d, mids)
    except Exception as e:                                  # requests, ccxt, an unreadable unified account (RuntimeError): many types
        out.update(status="error", reason=f"could not mark the book: {type(e).__name__}: {str(e)[:200]}")
        hx._save(d / LAST, out)
        return out
    hype = mids.get(hx.HEDGE_COIN)
    if not hype:
        out.update(status="no_price", reason="no HYPE price, so the book cannot be valued")
        hx._save(d / LAST, out)
        return out
    if not pos and spot.holding() <= 0:
        out["status"] = "flat"
        hx._save(d / LAST, out)
        return out
    total = eq + spot.net_value(hype)
    risk = hx._load(d / "risk.json")
    reasons = out["reasons"]
    floor = min(hx.MIN_NOTIONAL, tn.MIN_ORDER_USD / tn.gear()) if testnet else hx.MIN_NOTIONAL      # the planner's minimum, as the flatten's
    if risk.get("tripped") and spot.holding() * hype < floor and all(px.get(c) and abs(q) * float(px[c]) < floor for c, q in pos.items()):
        out.update(status="flat", reason=f"tripped ({risk['tripped']}); only dust under the ${floor:g} minimum is held, which no order can close")
        hx._save(d / LAST, out)                             # it fired the whole limit pass every five minutes (SPX, $0.37, 2026-11-18)
        return out
    if risk.get("tripped"):
        reasons.append(f"tripped ({risk['tripped']}) and still holding")
    if (d / "FLATTEN").exists():
        reasons.append("operator flatten")
    peak = max(float(risk.get("peak", total)), total)
    dd = 1 - total / peak if peak > 0 else 0.0
    day_loss = 1 - total / float(risk["day_start"]) if risk.get("day") == str(now.date()) and risk.get("day_start") else 0.0
    if dd >= se.MAX_DD:
        reasons.append(f"drawdown {dd:.1%}")
    if day_loss >= se.MAX_DAY_LOSS:
        reasons.append(f"day loss {day_loss:.1%}")
    real, rr = acct.get("real"), risk.get("real") or {}
    if real and real > 0:                                   # the testnet account's own value, as hl_core_exec._account_halt checks it
        rpeak = max(float(rr.get("peak", real)), real)
        rdd = 1 - real / rpeak
        rday = 1 - real / float(rr["day_start"]) if rr.get("day") == str(now.date()) and rr.get("day_start") else 0.0
        if rdd >= se.MAX_DD:
            reasons.append(f"real account drawdown {rdd:.1%}")
        if rday >= se.MAX_DAY_LOSS:
            reasons.append(f"real account day loss {rday:.1%}")
    use = se.held_margin_use(_View(eq, pos, px), spot, hype, modes if modes is not None else hx._load(se.MODES).get("markets", {}))
    if se.MARGIN_CAP < use < float("inf"):
        reasons.append(f"{se.MARGIN_PREFIX} {use:.2f} over the cap {se.MARGIN_CAP:.2f}")
    rates = None
    legs = weekend_legs(d, now, pos)
    if legs or any(c != hx.HEDGE_COIN for c in pos):
        try:
            rates = (rates_fn or (lambda: all_rates(post)))()
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            out["notes"] = [f"could not read funding for the funding stop and the weekend legs: {type(e).__name__}"]
        hot = [c for c in legs if rates and se.paying(pos[c], rates.get(c, 0.0))]
        if hot:
            reasons.append(f"funding at the emergency rate against {','.join(hot)}")
    stopped, new = se.funding_stop_update(d, now, pos, rates, skip=set(legs))
    held_stopped = [c for c in sorted(stopped) if c != hx.HEDGE_COIN and pos.get(c)]
    if held_stopped:
        out["funding_stopped"] = held_stopped
        reasons.append("; ".join(se.stop_note(c, stopped[c]) + ("" if c in new else ", still held") for c in held_stopped))
    for c in sorted(set(pos) | ({hx.HEDGE_COIN} if spot.holding() > 0 else set())):
        m, p = marks.get(c), mids.get(c)
        if m and p and abs(p / m - 1) >= MOVE_TRIGGER:
            out["moves"].append(f"{c} {p / m - 1:+.1%}")
    out.update(equity=round(total, 2), drawdown=round(dd, 4), day_loss=round(day_loss, 4), margin_use=round(use, 3) if use != float("inf") else None)
    if reasons or out["moves"]:
        out["fired"] = True
        try:
            r = act(runner, testnet, now, rates or None, env)
            out["result"] = {k: r.get(k) for k in ("status", "trigger", "failed", "equity", "reason") if r.get(k) is not None}
        except Exception as e:                              # ccxt and requests raise many types; the other runners still get their look
            out.update(status="error", reason=f"limit pass failed: {type(e).__name__}: {str(e)[:300]}")
    hx._save(d / LAST, out)
    return out


def _held_builder(names, testnet_name: Optional[str]) -> bool:
    for n in names:
        base = Path({"state": se.STATE, **se.runner_args(n)}["state"])
        for d in [base] + ([base / tn.SUB / "shadow"] if n == testnet_name else []):
            if any(c.startswith("xyz:") and q for c, q in (hx._load(d / "paper_venue.json").get("qty") or {}).items()):
                return True
    return False


def testnet_on(env: Mapping[str, str]) -> Optional[str]:
    """The runner whose testnet copy is looked at: named by APEX_STACK_TESTNET, with both keys in this process."""
    name = tn.runner(env)
    return name if name and env.get("HL_TESTNET_ADDRESS", "").strip() and env.get("HL_TESTNET_KEY", "").strip() else None


def run_pass(now: Optional[pd.Timestamp] = None, env: Optional[Mapping[str, str]] = None, post: Callable = requests.post, act: Callable = _act,
             runners=RUNNERS, mids_fn: Optional[Callable] = None, loop: bool = False, heartbeat: Optional[Path] = None) -> dict:
    """Every runner, and the testnet copy if on, with one price read. Skipped, not waited for, while the hourly pass holds the lock."""
    env = os.environ if env is None else env
    now = now if now is not None else _now()
    hb = Path(heartbeat or HEARTBEAT)
    beat = {"ran": now.isoformat(), "loop": loop, "every_min": EVERY_MIN, "pid": os.getpid(), "runners": {}}
    try:
        with se.state_lock(wait_s=0):
            tnet = testnet_on(env)
            folder = lambda n: Path({"state": se.STATE, **se.runner_args(n)}["state"])
            active = [n for n in runners if (folder(n) / "last_run.json").exists()]
            # The testnet copy is looked at on its own record: it used to be checked only beside its paper twin, so without the twin's
            # last_run.json the heartbeat said ok while nothing looked at the account (lane G, 2026-11-18).
            looks = [(n, False) for n in active] + ([(tnet, True)] if tnet in runners and (folder(tnet) / tn.SUB / "last_run.json").exists() else [])
            if looks:
                mids = mids_fn() if mids_fn else fetch_mids(post, builder=_held_builder(active or [tnet], tnet))
                cache: Dict[str, Dict[str, float]] = {}

                def rates_fn():
                    if "r" not in cache:
                        cache["r"] = all_rates(post)
                    return cache["r"]
                for n, t in looks:
                    try:                                    # one runner's fault must not stop the others' looks, nor the heartbeat
                        r = check(n, now, mids, testnet=t, env=env, act=act, post=post, rates_fn=rates_fn)
                    except Exception as e:
                        r = {"status": "error", "reason": f"look failed: {type(e).__name__}: {str(e)[:200]}"}
                    beat["runners"][n + ("/testnet" if t else "")] = {k: r.get(k) for k in ("status", "reasons", "moves", "fired", "result", "reason") if r.get(k)}
            beat["status"] = "ok"
    except se.Locked:
        beat["status"] = "skipped: the hourly pass holds the lock"
        try:                                                # how long: a hung holder is never taken over now, so hl_status must see it
            prev = hx._load(hb)
        except Exception:
            prev = {}
        since = prev.get("skipped_since") if str(prev.get("status", "")).startswith("skipped") else None
        beat["skipped_since"] = since or now.isoformat()
        try:
            beat["lock_token_age_min"] = round((time.time() - Path(se.LOCK).stat().st_mtime) / 60, 1)
        except OSError:
            pass
    except Exception as e:                                  # se.Locked is caught above; no prices, or anything else: said, and the heartbeat written
        beat.update(status="error", reason=f"no prices: {type(e).__name__}: {str(e)[:200]}")
    hb.parent.mkdir(parents=True, exist_ok=True)
    hx._save(hb, beat)
    return beat


def next_wake(now: pd.Timestamp) -> pd.Timestamp:
    """The next five-minute mark outside :05-:09, plus a few seconds."""
    t = now.floor(f"{EVERY_MIN}min") + pd.Timedelta(minutes=EVERY_MIN)
    while t.minute in SKIP_MINUTES:
        t += pd.Timedelta(minutes=EVERY_MIN)
    return t + pd.Timedelta(seconds=WAKE_OFFSET_S)


def main(argv=None) -> int:
    a = argparse.ArgumentParser(description="Five-minute limit watch for the stack runners. Paper and testnet only; it trades only through a limit pass.")
    a.add_argument("--loop", action="store_true", help="one pass now, then one every five minutes, outside minutes :05-:09")
    loop = a.parse_args(argv).loop
    os.chdir(Path(__file__).resolve().parents[2])           # the state paths are relative to the repo root
    from .. import runtime_release, singleton
    from ..desk import execution, risk
    from . import order_gate, testnet_check
    import sys
    if loop:
        lock = singleton.hold_or_exit("fast_watch")                # one copy, whichever session started it  # noqa: F841
    runtime_release.record("watch",[sys.modules[__name__], hx, se, tn, execution, risk, order_gate, testnet_check])
    try:
        while True:
            now = _now()
            if now.minute in SKIP_MINUTES and loop:
                r = {"status": "skipped: the hourly tick's minutes"}
            else:
                try:                                        # every read of the watch on one kept-alive connection: 126 ms a read from this PC
                    r = run_pass(now, loop=loop, post=http_keepalive.post)      # against 222 ms on a new one each time (measured 2026-11-17)
                except Exception as e:                      # one bad pass must not end the loop; hl_status reports a stale heartbeat
                    r = {"status": "error", "reason": f"{type(e).__name__}: {str(e)[:300]}"}
            fired = {k: v for k, v in (r.get("runners") or {}).items() if v.get("fired")}
            print(now.isoformat(), r.get("status"), json.dumps(fired, default=str) if fired else "", flush=True)
            if not loop:
                return 0 if r.get("status") in ("ok",) else 1
            time.sleep(max((next_wake(_now()) - _now()).total_seconds(), 1.0))
    except KeyboardInterrupt:
        b = hx._load(HEARTBEAT)
        hx._save(HEARTBEAT, {**b, "loop": False, "stopped": _now().isoformat()})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
