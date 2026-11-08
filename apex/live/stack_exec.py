"""full_stack on paper: the three best books at full size at once, as orders. Rules are in docs/HL_EDGE.md section 11, cluster 69.

There is no mainnet path and no testnet path here. This is a paper venue with real prices and real funding rates, to show the whole book can be run: the daily carry, the hedge, and the weekend trade going on and off at its hours.
The evidence for the book stays its scored record in state/fund/hl_shadow/full_stack_daily.parquet. These fills are simulated at a flat cost.

python -m apex.live.stack_exec
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import pandas as pd
import requests

from .. import hl_xyz as x
from ..desk.execution import PaperVenue
from ..desk.risk import RiskLimits
from . import hl_core_exec as hx

STATE = Path("state/hl_core_exec/stack")
STATE_C = Path("state/hl_core_exec/stack_c")     # full_stack_c: carry on 100 coins with no coin past 5 % of capital
TARGETS_C = Path("state/fund/hl_shadow/stack_c_targets.json")
STATE_N = Path("state/hl_core_exec/stack_n")     # full_stack_n: carry and unlocks as one netted book, 5 % a coin
TARGETS_N = Path("state/fund/hl_shadow/stack_n_targets.json")
LIMITS = RiskLimits(max_gross=4.0, max_coin=1.25, max_turnover=4.5, max_data_age_h=48.0)
MAX_DD = 0.25
MAX_DAY_LOSS = 0.08            # the worst backtest day was about half of this
MAX_ORDER_FRAC = 1.5           # the hedge alone is one times equity
HYPE_UNITS = 1.0
PERP_LEV, HYPE_LEV, HYPE_LTV = 5.0, 10.0, 0.65
EMERGENCY_RATE = 0.01          # an hourly funding rate against a weekend leg that closes it. The highest seen to 2026-11-06 is 0.5 %, and the venue's cap is 4 %
MAX_ACCRUE_H = 24.0            # a long gap is charged at most this, as the rates in it are not known
PAPER_EQUITY = 10_000.0
# Most builder markets take isolated margin only, and portfolio margin nets cross positions alone, so those legs need their own cash.
# At each market's top leverage, mostly 10x, a leg is gone after about a 5 % move: 16 of 436 isolated fade legs moved that far against
# the book on 4-hour closes from 2025-10 to 2026-11, and 2 moved past the 17 % that 3x allows. docs/HL_EDGE.md section 37.
ISO_LEV = 3.0
ISOLATED = ("noCross", "strictIsolated")
MODES = Path("state/hl_core_exec/margin_modes.json")
MODES_STALE_H = 24.0


def all_mids(post: Callable = requests.post) -> Dict[str, float]:
    """The main venue's prices must arrive. Builder market prices only add to them, so losing them holds the fade's legs and nothing else."""
    out = hx.mainnet_mids(post)
    try:
        r = post(hx.HL_MAINNET_INFO, json={"type": "allMids", "dex": "xyz"}, timeout=15)
        r.raise_for_status()
        out.update({k: float(v) for k, v in r.json().items() if k.startswith("xyz:")})
    except (requests.RequestException, ValueError):
        pass
    return out


def hourly_rates(post: Callable = requests.post) -> Dict[str, float]:
    """Each market's current funding rate per hour."""
    out: Dict[str, float] = {}
    for body in ({"type": "metaAndAssetCtxs"}, {"type": "metaAndAssetCtxs", "dex": "xyz"}):
        r = post(hx.HL_MAINNET_INFO, json=body, timeout=15)
        r.raise_for_status()
        meta, ctx = r.json()
        out.update({u["name"]: float(c.get("funding") or 0.0) for u, c in zip(meta["universe"], ctx)})
    return out


class FundedPaperVenue(PaperVenue):
    """PaperVenue with funding, which the older runner leaves out. A long pays a positive rate and a short collects it."""

    def __init__(self, state_dir: Path, mids_fn: Callable, rates_fn: Callable, now: pd.Timestamp, equity: float = PAPER_EQUITY):
        super().__init__(state_dir, mids_fn, equity=equity)
        self.rates_fn, self.now = rates_fn, now

    def account(self):
        last = self.s.get("funded_at")
        if not self.s["qty"]:
            self.s["funded_at"] = self.now.isoformat()
        elif last:
            hours = min((self.now - pd.Timestamp(last)) / pd.Timedelta(hours=1), MAX_ACCRUE_H)
            if hours > 0:
                try:
                    rates = self.rates_fn()
                except (requests.RequestException, ValueError, KeyError):    # the hours stay owed, and the next look charges them
                    rates = None
                if rates is not None:
                    px = self.mids()
                    paid = sum(q * self.s["px"].get(c, px.get(c, 0.0)) * rates.get(c, 0.0) * hours for c, q in self.s["qty"].items())
                    self.s["equity"] -= paid
                    self.s["funding_paid"] = float(self.s.get("funding_paid", 0.0)) + paid
                    self.s["funded_at"] = self.now.isoformat()
        else:
            self.s["funded_at"] = self.now.isoformat()
        return super().account()


def weekend_of(now: pd.Timestamp) -> Tuple[pd.Timestamp, bool, bool]:
    """(this weekend's Sunday, may a fade be entered now, should one be held now). A missed entry is not chased past 22:00 UTC, when the first markets reopen."""
    s = now.floor("D") - pd.Timedelta(days=(now.dayofweek + 1) % 7)
    start = s + 20 * x.HOUR
    return s, start <= now < s + 22 * x.HOUR, start <= now < s + 28 * x.HOUR


def fade_targets(state: Path, now: pd.Timestamp, mids: Dict[str, float], loader: Callable = x.load) -> Tuple[Dict[str, float], str]:
    """Positions are set once per weekend at entry and held to the exit, as the rule says, whatever the prices do in between."""
    s, can_enter, hold = weekend_of(now)
    if not hold:
        return {}, ""
    p = Path(state) / "fade_legs.json"
    saved = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if saved.get("sunday") == str(s.date()):
        return {c: float(w) for c, w in saved["targets"].items()}, ""
    if not can_enter:
        return {}, f"weekend of {s.date()}: entry missed, so no fade this weekend"
    d = loader(now)
    if s - 28 * x.HOUR not in d["H4"].index or s - pd.Timedelta(days=2) not in d["Q"].index:
        return {}, f"weekend of {s.date()}: Friday's data has not been refreshed, so no fade this weekend"
    legs = x.fade_from_prices(d, s, pd.Series(mids))
    targets = {c: round(float(r["side"] * r["w"]), 5) for c, r in legs.iterrows()}
    hx._save(p, {"sunday": str(s.date()), "targets": targets})
    return targets, ""


def emergency_exits(state: Path, fade: Dict[str, float], rates: Dict[str, float]) -> Tuple[Dict[str, float], list]:
    """A weekend leg paying funding at the emergency rate is dropped for the rest of the weekend. A position long pays a positive rate, and a short pays a negative one."""
    out = [c for c, w in fade.items() if w * rates.get(c, 0.0) / abs(w or 1.0) >= EMERGENCY_RATE]
    if not out:
        return fade, []
    kept = {c: w for c, w in fade.items() if c not in out}
    p = Path(state) / "fade_legs.json"
    saved = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if saved:
        saved["targets"] = kept
        hx._save(p, saved)
    return kept, out


def stack_targets(t: dict, fade: Dict[str, float]) -> dict:
    """hl_core's file holds half of capital in the carry book and a third in the hedge. Here each gets the whole of it, and the fade comes on top."""
    perps = {c: 2.0 * float(w) for c, w in t["binance_sleeve_perps"].items()}
    for c, w in fade.items():
        perps[c] = perps.get(c, 0.0) + w
    hedge = HYPE_UNITS if float(t["hype_sleeve"]["spot_HYPE"]) > 0 else 0.0
    return {"as_of": t["as_of"], "binance_sleeve_perps": perps, "hype_sleeve": {"spot_HYPE": hedge, "perp_HYPE": -hedge}}


def margin_modes(path: Path = MODES, now: Optional[pd.Timestamp] = None, post: Callable = requests.post) -> Dict[str, dict]:
    """Each market's margin mode, top leverage and whether it is delisted, from the venue once a day. A failed read keeps the last one."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    old = hx._load(path)
    if old.get("ran") and (now - pd.Timestamp(old["ran"])) < pd.Timedelta(hours=MODES_STALE_H):
        return old.get("markets", {})
    try:
        out: Dict[str, dict] = {}
        for body in ({"type": "meta"}, {"type": "meta", "dex": "xyz"}):
            r = post(hx.HL_MAINNET_INFO, json=body, timeout=15)
            r.raise_for_status()
            for u in r.json()["universe"]:
                out[u["name"]] = {"mode": u.get("marginMode") or "cross", "lev": int(u.get("maxLeverage") or 1), "delisted": bool(u.get("isDelisted"))}
    except (requests.RequestException, ValueError, KeyError):
        return old.get("markets", {})
    hx._save(path, {"ran": now.isoformat(), "markets": out})
    return out


RATES = Path("state/hl_core_exec/usdc_rates.json")


def usdc_rates(path: Path = RATES, now: Optional[pd.Timestamp] = None, post: Callable = requests.post) -> Dict[str, float]:
    """The venue's USDC supply and borrow rates a year, once a day. Under portfolio margin idle USDC is lent at the supply rate. A failed read keeps the last one."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    old = hx._load(path)
    if old.get("ran") and (now - pd.Timestamp(old["ran"])) < pd.Timedelta(hours=MODES_STALE_H):
        return {k: old[k] for k in ("supply", "borrow") if k in old}
    try:
        r = post(hx.HL_MAINNET_INFO, json={"type": "borrowLendReserveState", "token": 0}, timeout=15)
        r.raise_for_status()
        j = r.json()
        out = {"supply": float(j["supplyYearlyRate"]), "borrow": float(j["borrowYearlyRate"])}
    except (requests.RequestException, ValueError, KeyError):
        return {k: old[k] for k in ("supply", "borrow") if k in old}
    hx._save(path, {"ran": now.isoformat(), **out})
    return out


def idle_cash(targets: dict, modes: Optional[Dict[str, dict]] = None) -> float:
    """Equity left as USDC after the HYPE spot and the isolated legs' cash. Negative is borrowed. Cross margin is left in it, as the venue says idle USDC under
    portfolio margin is lent while it backs positions; whether margin in use also earns is not confirmed."""
    return 1.0 - float(targets["hype_sleeve"]["spot_HYPE"]) - isolated_cash(targets, modes)


def isolated(coin: str, modes: Optional[Dict[str, dict]]) -> bool:
    """A market taking isolated margin only. A builder market the venue has not described counts as one, which is the safer guess."""
    m = (modes or {}).get(coin)
    return m["mode"] in ISOLATED if m else coin.startswith("xyz:")


def isolated_cash(targets: dict, modes: Optional[Dict[str, dict]] = None) -> float:
    """Cash, as a share of equity, that isolated legs lock up at ISO_LEV. Nothing else can use it."""
    return sum(abs(w) for c, w in targets["binance_sleeve_perps"].items() if isolated(c, modes)) / ISO_LEV


def margin_use(targets: dict, modes: Optional[Dict[str, dict]] = None) -> float:
    """Margin the book needs over what its HYPE could back, at assumed leverage. Above 1 it would not fit. Isolated legs cannot rest on the HYPE, so their cash
    has to be borrowed against it, and they count in full at ISO_LEV. The venue's real answer needs an account."""
    perps = targets["binance_sleeve_perps"]
    hedge = float(targets["hype_sleeve"]["spot_HYPE"])
    need = sum(abs(w) for c, w in perps.items() if not isolated(c, modes)) / PERP_LEV + isolated_cash(targets, modes) + hedge / HYPE_LEV
    room = hedge * HYPE_LTV
    return need / room if room > 0 else (float("inf") if need > 0 else 0.0)


def delisted_legs(targets: dict, modes: Optional[Dict[str, dict]]) -> list:
    return sorted(c for c, w in targets["binance_sleeve_perps"].items() if w and (modes or {}).get(c, {}).get("delisted"))


def build(state: Path, now: pd.Timestamp) -> Tuple[FundedPaperVenue, hx.PaperSpot]:
    return FundedPaperVenue(state, all_mids, hourly_rates, now), hx.PaperSpot(state)


def run(state: Optional[Path] = None, now: Optional[pd.Timestamp] = None, force: bool = False, limits_only: bool = False, built=None, targets_path: Path = hx.TARGETS, loader: Callable = x.load) -> dict:
    """limits_only: act on a limit or a large move and leave trading alone, as in hl_core_exec. It runs before the hour's scoring, which can be slow."""
    state = Path(state or STATE)
    state.mkdir(parents=True, exist_ok=True)
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    venue, spot = built or build(state, now)
    trigger, px = hx.watch(venue, spot, state, now, MAX_DD, MAX_DAY_LOSS)
    stuck = sorted(c for c in venue.account()[1] if not venue.mids().get(c))      # a position with no price cannot be closed or valued
    hx._save(state / "last_watch.json", {"ran": now.isoformat(), "no_price": stuck})
    note = ""
    try:
        base = hx.read_targets(targets_path)
    except (OSError, ValueError) as e:                     # JSONDecodeError is a ValueError
        base = None
        note = f"{type(e).__name__}: {str(e)[:200]}"
    moved = bool(trigger and trigger.startswith(hx.MOVE_PREFIX))
    if base is None and (moved or not trigger):
        return {"status": "no_targets", "reason": note}
    fade: Dict[str, float] = {}
    if base is not None and not limits_only:
        fade, why = fade_targets(state, now, venue.mids(), loader)
        note = why or note
        if fade:
            try:
                fade, closed = emergency_exits(state, fade, venue.rates_fn())
                if closed:
                    note = f"funding emergency: closed {','.join(closed)} for the rest of the weekend"
            except (requests.RequestException, ValueError, KeyError) as e:      # no rates this hour: the legs stay, and the next look tries again
                note = f"could not read funding for the emergency check: {type(e).__name__}"
    held = {c for c in venue.account()[1] if c.startswith("xyz:")}
    fade_due = not limits_only and base is not None and set(fade) != held
    if not (force or trigger or fade_due or (not limits_only and hx.due(state, now))):
        return {"status": "watched"}
    if limits_only:                                        # a resize or limit pass must not close a weekend position it was not asked about
        fade = {c: q * venue.mids().get(c, 0.0) / max(hx._equity(venue, spot, px), 1e-9) for c, q in venue.account()[1].items() if c.startswith("xyz:")}
    targets = stack_targets(base, fade) if base is not None else hx.flat_targets(now)
    rec = hx.cycle(venue, spot, targets, state, now, resize=moved, tag="-limit" if limits_only else ("-fade" if fade_due else ""), limits=LIMITS, max_dd=MAX_DD, max_day=MAX_DAY_LOSS, max_order_frac=MAX_ORDER_FRAC)
    rec["trigger"] = trigger or ("forced" if force else ("fade" if fade_due else "schedule"))
    modes = margin_modes()
    use, cash, gone = margin_use(targets, modes), isolated_cash(targets, modes), delisted_legs(targets, modes)
    idle, rates = idle_cash(targets, modes), usdc_rates()
    if note:
        rec.setdefault("notes", []).append(note)
    st = hx._load(state / "risk.json")
    if px and not rec.get("failed") and rec["status"] in ("traded", "resized", "flattened"):
        st["hedge_ref"] = px
    hx._save(state / "risk.json", st)
    last = hx._load(state / "last_run.json")
    hx._save(state / "last_run.json", {"ran": now.isoformat(), "status": rec["status"], "trigger": rec["trigger"], "hedge_gap": rec.get("hedge_gap"), "failed": rec.get("failed", 0), "margin_use": round(use, 3) if use != float("inf") else None,
                                       "isolated_cash": round(cash, 3), "delisted_legs": gone, "idle_cash": round(idle, 3), "usdc_rates": rates, "fade_legs": len(fade), "funding_paid": round(float(venue.s.get("funding_paid", 0.0)), 2), "notes": rec.get("notes", [])[-3:],
                                       "last_traded": now.isoformat() if hx.did_its_job(rec) and not limits_only else last.get("last_traded")})
    return rec


def hourly(limits_only: bool = False, capped: bool = False, netted: bool = False) -> dict:
    if netted:
        r = run(state=STATE_N, targets_path=TARGETS_N, limits_only=limits_only)
    else:
        r = run(state=STATE_C, targets_path=TARGETS_C, limits_only=limits_only) if capped else run(limits_only=limits_only)
    return {k: r.get(k) for k in ("status", "trigger", "failed", "equity", "hedge_gap", "reason")}


if __name__ == "__main__":
    a = argparse.ArgumentParser(description="full_stack on a paper venue. It has no testnet or mainnet option.")
    a.add_argument("--force", action="store_true")
    r = run(force=a.parse_args().force)
    print(json.dumps({k: v for k, v in r.items() if k not in ("orders", "fills")}, indent=1, default=str))
