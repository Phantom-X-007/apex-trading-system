"""Risk committee on the live book, runner `stack_core`: what kills it, and whether its record is evidence (docs/RISK_COMMITTEE_2026-11-20.md).

Why it exists
  On 2026-11-20 the owner put `stack_core` (HL_EDGE 109) on two accounts. The testnet copy runs the carry at 5x behind the drawdown throttle,
  bayes_band at 0.25, the weekend fade, no hedge, under stack_max's limits (6x gross, 125 % a coin, flat at 25 % drawdown or an 8 % day). The
  unarmed $5k mainnet pilot runs the carry at 3x inside a 2x gross cap, 5 % a coin, flat at a 10 % drawdown or a 3 % day, with exchange
  stops sized to lose 0.5 % a position. The mix was picked on 11 to 15 forward days among 66 records, so the committee treats every high
  Sharpe here as a bug until shown otherwise, and asks what a hostile market and a hostile market maker would do to the book.
  This module MEASURES. It sends no order, reads no key, writes no file a runner reads, and changes no limit, weight or signal.

Part 1, stress
  The book: each runner's weights rebuilt from the files it reads (hl_core_targets.json, the stack_core runner's last applied bayes_band and
  its last saved weekend legs, the throttle from its risk.json), through stack_exec.net_caps, stack_exec.stack_targets and desk/risk.review
  with the runner's own limits: the clipping is the live clipping.
  Shocks are replayed hour by hour (synthetic) or day by day (history) through one simulator that applies what would act:
    the PC's own limits (hl_core_exec.check_halt, so the 10 %/3 % or 25 %/8 % trips are the live rule), and a flatten that fills only what
      rests within MAX_SLIPPAGE of the mid (the loop's IOC "market" orders, desk.execution), retried each look;
    the funding stop (0.1 % an hour against a leg for 2 prints), the throttle (x max(0, 1 - drawdown / 25 %));
    exchange stops (exch_stops.py): flat 20 % on the testnet rehearsal, by weight on the pilot (0.5 % / weight inside [10 %, 20 %]); a stop
      past its limit price (10 % beyond the trigger) fills nothing; while the PC runs a stop is set again whenever the mid moves a quarter of
      its distance EITHER way (exch_stops.fresh), so it only catches a fast move;
    isolated legs lost at a 1/(2 x 3) move (stack_exec.ISO_LEV, HL_EDGE 37), the account liquidated at maintenance margin (half of initial at
      each market's top leverage, margin_modes.json, else hl_hold.DEFAULT_LEV), auto-deleveraging of the winning side, an exchange outage
      (nothing trades or triggers, the book is still marked and pays funding, the reopen is a gap), and the PC offline (no limit, no throttle, no funding stop, no fade exit, stops not reset).
  Slippage at exits: the recorded order books (data/hl/tape, the last hours) walked at the order's size times the scenario's depth cut,
  plus the widened spread; with no tape, the square-root rule of hl_hold (one day's vol x root of the share of a day's volume).
  Book size: slippage and how much of a flatten fills each look are in dollars, so the size tested decides them. The testnet book is
  stack_exec.PAPER_EQUITY; the mainnet book is the cap the owner would arm (state/mainnet/config.json cap_usd through mainnet.config(),
  mainnet.DEFAULT_CAP_USD with no config file, as in CI), or --mainnet-equity. Every report names the size it tested (mainnet_equity).
  Historical windows (March 2020, LUNA, FTX, August 2024, October 2025, where the PC's data covers them) two ways: today's weights through
  those days' prices (a coin with no history then moves with the alt basket and is named), and the book as it would have held then
  (cap_study.simulate on the Binance list for 2020-23 and on Hyperliquid's own panel from 2024, with the runner's own limits).

Part 2, statistics, for carry, bayes_band and the weekend fade, from the repo's own loaders
  deflated Sharpe at the firm's trial count (apex/trials.py) and three trial-Sharpe spreads (HL_EDGE 38), PSR, the minimum track record;
  the probability of backtest overfitting by CSCV (Bailey, Borwein, Lopez de Prado and Zhu) on each family's recorded variants;
  anchored walk-forward with a purge gap, and purged k-fold with an embargo, of the three parameters chosen (carry multiplier, band weight,
  fade size), scored by log growth with the runner's own stops; rolling and yearly Sharpe, a CUSUM and a sup-F test for a break in the mean;
  skew, kurtosis and expected shortfall at 97.5 %; bug probes (signal a day early and late, autocorrelation-adjusted Sharpe, the share of
  the gain in the best days).

Holdouts: the pilot's 5 %-cap book on cap_study's locked dates (after cap_study.DEV_END) is not replayed unless that holdout has been opened
(reports/cap_study_holdouts_opened.txt), so this cannot open it by the back door. Every other date read here has been seen before.
No trial: nothing is chosen. docs/pending/committee_wiring.md wires it as a research job.

python -m apex.stress_committee run [--quick] [--workers N] [--mainnet-equity USD]   -> reports/stress_committee_<time>.json and .md
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy import stats as st

from .backtest.metrics import deflated_sharpe, expected_max_sharpe, probabilistic_sharpe, sharpe
from .desk.execution import MAX_SLIPPAGE
from .desk.risk import RiskLimits, review
from .hl_edge import FIRM_SR_SD, PERP_TAKER_BP, SLIP_LARGE_BP, SLIP_SMALL_BP
from .hl_hold import DEFAULT_LEV, IMPACT_Y, MAINT_SHARE
from .live import dynamic, exch_stops as xs
from .live import hl_core_exec as hx
from .live import mainnet as mn
from .live import stack_exec as se
from .trials import REGISTRY_TRIALS

TRIALS = REGISTRY_TRIALS
SR_SDS = (0.45, FIRM_SR_SD, 1.38)                  # HL_EDGE 38: the old spread, the search's robust one (used by hl_edge.report), the plain one
REPORTS = Path("reports")
MAJORS = ("BTC", "ETH")
ISO_SURVIVE = 1.0 / (2.0 * se.ISO_LEV)             # HL_EDGE 37: an isolated leg at 3x survives about a 17 % move
IOC_BAND = float(MAX_SLIPPAGE)                     # the loop's "market" order is an IOC limit this far from the mid (desk.execution)
LOOKS_PER_HOUR = 60 // mn.WATCH_MIN                # the pilot's limit check runs every WATCH_MIN minutes; each look can retry a part flatten
TRIG_SLIP = float(xs.TRIGGER_SLIPPAGE)             # an exchange stop's limit price, past its trigger
FADE_GROSS = min(1.0, se.FADE_STRESS_LOSS / se.FADE_STRESS_MOVE)     # the weekend fade's entry gross after its stress sizing (0.267)
XYZ_BP = 9.0 + 8.0                                 # a builder market off growth mode at the worst slippage tier (hl_xyz.fee_bp, slip_bp)
STRESS = {"normal": (1.0, 1.0), "crash": (3.0, 5.0), "reopen": (5.0, 10.0), "weekend": (3.0, 5.0)}    # (spread multiple, depth divided by)
WINDOWS = {"covid_2020_03": ("2020-03-08", "2020-03-20"), "luna_2022_05": ("2022-05-05", "2022-05-20"),
           "ftx_2022_11": ("2022-11-05", "2022-11-20"), "yen_carry_2024_08": ("2024-08-01", "2024-08-10"),
           "tariff_2025_10": ("2025-10-08", "2025-10-16")}
MULTS = (1.0, 2.0, 3.0, 4.0, 5.0)
BAND_WEIGHTS = (0.0, 0.12, 0.25, 0.47, 1.0)        # none, cluster 234's proposal, the live pick, risk parity, stack_lab's first size
FADE_SIZES = (0.0, FADE_GROSS / 2, FADE_GROSS, 0.5, 1.0)
FADE_MOVES = (0.005, 0.01, 0.015, 0.02, 0.03)      # cluster 62 registered 1 %
FADE_EXITS = (20, 24, 28, 32)                      # H4 rows after Sunday 00:00 whose close is Mon 00:00, 04:00 (registered), 08:00, 12:00


# ------------------------------------------------------------------------------------------------ the two runners
@dataclass(frozen=True)
class BookSpec:
    name: str
    mult: float                  # the carry leg's multiplier before the throttle
    limits: RiskLimits
    max_dd: float
    max_day: float
    equity: float                # dollars, for slippage and the share of a flatten each look fills (simulate_shock only)
    stop_pct: float              # exchange stop distance (the widest, when sized by weight)
    leg_loss: Optional[float]    # sized by weight: a triggered stop loses at most this share of equity; None is the flat distance
    fade: bool                   # builder legs (the weekend fade) can open on this account


def _usd(v) -> Optional[float]:
    """A finite number of dollars, or None (a bool, text, NaN or infinity is not one)."""
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def mainnet_size(mainnet_equity: Optional[float] = None, path: Path = mn.CONFIG) -> dict:
    """The dollars the mainnet book is tested at, and where the figure came from. Given: that figure, a what-if (a positive finite number;
    above HARD_CAP_USD it is flagged, since the app cannot arm there). Else the cap the owner would arm: cap_usd from mainnet.config()
    (state/mainnet/config.json over mainnet.DEFAULTS, so DEFAULT_CAP_USD where there is no file, as in CI). A stored cap the app could not
    have set (not a number, or outside [MIN_EQUITY_USD, HARD_CAP_USD]) is tested at HARD_CAP_USD, the largest book the code allows, and
    the source says so: a figure that does not read is never taken as the small, cheap book. mainnet.config() only reads a readable file."""
    out = {"hard_cap_usd": mn.HARD_CAP_USD, "default_cap_usd": mn.DEFAULT_CAP_USD}
    if mainnet_equity is not None:
        v = _usd(mainnet_equity)
        if v is None or v <= 0:
            raise ValueError(f"mainnet_equity must be a positive number of dollars, not {mainnet_equity!r}")
        return {"usd": v, "source": "given (--mainnet-equity)", "above_hard_cap": v > mn.HARD_CAP_USD, **out}
    p = Path(path)
    raw = mn.config(p).get("cap_usd")
    src = f"{p.as_posix()} cap_usd" if p.exists() and "cap_usd" in mn._load(p) else f"mainnet.DEFAULTS cap_usd (no cap in {p.as_posix()})"
    v = _usd(raw)
    if v is None or not (mn.MIN_EQUITY_USD <= v <= mn.HARD_CAP_USD):
        return {"usd": mn.HARD_CAP_USD, "source": f"{src} is {raw!r}, not a cap the app could set: tested at HARD_CAP_USD",
                "above_hard_cap": False, **out}
    return {"usd": v, "source": src, "above_hard_cap": False, **out}


def books(builder: Optional[bool] = None, mainnet_equity: Optional[float] = None) -> Dict[str, BookSpec]:
    """Every figure from the module that sets it live, so the committee tests what runs, not a copy of it. builder: the pilot's own
    config.json "builder" switch where the PC has one (its default is on: the weekend legs then open on a unified account).
    mainnet_equity: the mainnet book's dollars (mainnet_size): None is the cap the owner would arm, read from state/mainnet/config.json.
    A test of the simulator's mechanics passes its own figure, so the answer does not move with the PC's config."""
    mn_eq = mainnet_size(mainnet_equity)["usd"]
    return {"testnet": BookSpec("testnet", se.CORE_CARRY_MULT, se.LIMITS_MAX, se.MAX_DD, se.MAX_DAY_LOSS, se.PAPER_EQUITY, xs.STOP_PCT, None, True),
            "mainnet": BookSpec("mainnet", mn.MAINNET_CORE_CARRY_MULT,
                                RiskLimits(max_gross=mn.MAX_GROSS, max_coin=mn.MAX_COIN, max_turnover=mn.MAX_TURNOVER, max_data_age_h=se.LIMITS_MAX.max_data_age_h),
                                float(mn.DEFAULTS["max_dd"]), float(mn.DEFAULTS["max_day"]), mn_eq, xs.STOP_PCT, xs.LEG_LOSS,
                                bool(mn.DEFAULTS.get("builder")) if builder is None else bool(builder))}


def kind(c: str) -> str:
    return "builder" if ":" in c else ("major" if c in MAJORS else "alt")


def stop_distance(spec: BookSpec, w: float) -> float:
    """exch_stops: the flat distance, or by weight LEG_LOSS / weight inside [PCT_MIN, stop_pct] (weighted_pcts)."""
    if spec.leg_loss is None or not w:
        return spec.stop_pct
    return min(spec.stop_pct, max(xs.PCT_MIN, spec.leg_loss / abs(w)))


# ------------------------------------------------------------------------------------------------ the book as the runner would size it now
def book_inputs(root: Path = Path(".")) -> dict:
    """What the stack_core runner reads: hl_core's carry targets, its last applied bayes_band legs, its last saved weekend legs, its throttle,
    and the venue's margin modes. Read only; a missing file is named and its part is empty."""
    root = Path(root)
    out: dict = {"missing": []}
    p = root / hx.TARGETS
    out["targets"] = hx.read_targets(p) if p.exists() else None
    if out["targets"] is None:
        out["missing"].append(str(hx.TARGETS))
    state = root / se.STATE_CORE
    last = hx._load(state / "last_run.json") if (state / "last_run.json").exists() else {}
    out["band"] = {c: float(v) for c, v in (last.get("extra_applied") or {}).items() if float(v)}
    if not last:
        out["missing"].append(str(se.STATE_CORE / "last_run.json"))
    legs = hx._load(state / "fade_legs.json") if (state / "fade_legs.json").exists() else {}
    out["fade"] = {c: float(v) for c, v in (legs.get("targets") or {}).items() if float(v)}
    out["fade_sunday"] = legs.get("sunday")
    out["throttle"] = float(dynamic.throttle(state)) if (state / "risk.json").exists() else 1.0
    out["modes"] = (hx._load(root / se.MODES).get("markets") or {}) if (root / se.MODES).exists() else {}
    cfg = root / mn.CONFIG                                  # only its builder switch is read; nothing else in it is kept or printed
    out["mainnet_builder"] = (json.loads(cfg.read_text(encoding="utf-8")).get("builder") if cfg.exists() else None)
    held = hx._load(state / "paper_venue.json") if (state / "paper_venue.json").exists() else {}
    if held.get("qty") and held.get("equity"):
        out["held_gross"] = round(sum(abs(q * float(held["px"].get(c, 0.0))) for c, q in held["qty"].items()) / float(held["equity"]), 3)
    return out


def synthetic_fade(n: int = 10, side: float = -1.0) -> Dict[str, float]:
    """A stand-in weekend fade when none is saved: n builder legs at the stress-sized gross, all one side (69 % of the fade's book was sold
    after a weekend rise, HL_EDGE section 15's diagnosis)."""
    return {f"xyz:LEG{k}": side * FADE_GROSS / n for k in range(n)}


def build_book(spec: BookSpec, inputs: dict, with_fade: bool = True) -> dict:
    """The runner's weights now: carry x multiplier x throttle, the band, the fade, through net_caps, stack_targets and review."""
    t = inputs.get("targets")
    if not t:
        raise ValueError("no carry targets: " + ", ".join(inputs.get("missing") or ["targets"]))
    k = spec.mult * float(inputs.get("throttle", 1.0))
    base = {**t, "binance_sleeve_perps": {c: float(w) * k for c, w in t["binance_sleeve_perps"].items()}, "hype_sleeve": {"spot_HYPE": 0.0, "perp_HYPE": 0.0}}
    fade_in = dict(inputs.get("fade") or {}) if (with_fade and spec.fade) else {}
    fade_src = "saved" if fade_in else "none"
    if with_fade and spec.fade and not fade_in:
        fade_in, fade_src = synthetic_fade(), "synthetic"
    extra, fade, net_k = se.net_caps(dict(inputs.get("band") or {}), fade_in, False, (se.NET_CRYPTO_CAP, se.NET_XYZ_CAP))
    want = se.stack_targets(base, fade, extra)["binance_sleeve_perps"]
    # Sized with the turnover limit open: it governs how fast the book is traded, not how big it is held. Whether a pass from flat
    # would be held by it is reported (cold_start_held).
    d = review(want, {}, 1.0, 0.0, cycle_id=f"committee-{spec.name}", limits=replace(spec.limits, max_turnover=1e9))
    cold = review(want, {}, 1.0, 0.0, cycle_id=f"committee-{spec.name}", limits=spec.limits)
    w = {c: float(v) for c, v in (d.targets if d.approved else {}).items() if v}
    carry = {c: 2.0 * float(v) * k for c, v in t["binance_sleeve_perps"].items()}
    parts = {"carry": {}, "band": {}, "fade": {}}
    for c, v in w.items():
        raw = want.get(c, 0.0)
        s = v / raw if raw else 0.0
        for name, src in (("carry", carry), ("band", extra), ("fade", fade)):
            if src.get(c):
                parts[name][c] = src[c] * s
    return {"weights": w, "parts": parts, "approved": d.approved, "reason": d.reason, "notes": d.notes[-6:], "net_caps": net_k,
            "cold_start_held": None if cold.approved else cold.reason,
            "carry_mult": round(k, 4), "fade_source": fade_src}


def summarize_book(book: dict, spec: BookSpec, modes: Optional[dict] = None) -> dict:
    """Gross, net and where it leans, and how far a move must go to empty the account."""
    w = book["weights"]
    by = lambda f: sum(v for c, v in w.items() if f(c))
    gross = sum(abs(v) for v in w.values())
    crypto = {c: v for c, v in w.items() if kind(c) != "builder"}
    mm = maintenance(w, modes)
    long_stop = sum(abs(v) * stop_distance(spec, v) for v in w.values() if v > 0)
    short_stop = sum(abs(v) * stop_distance(spec, v) for v in w.values() if v < 0)
    out = {"legs": len(w), "gross": round(gross, 3), "net": round(sum(w.values()), 3), "long": round(by(lambda c: w[c] > 0), 3),
           "short": round(by(lambda c: w[c] < 0), 3), "net_majors": round(by(lambda c: kind(c) == "major"), 3),
           "net_alts": round(by(lambda c: kind(c) == "alt"), 3), "net_builder": round(by(lambda c: kind(c) == "builder"), 3),
           "largest": sorted(((c, round(v, 4)) for c, v in w.items()), key=lambda kv: -abs(kv[1]))[:8],
           "at_coin_cap": sum(1 for v in w.values() if abs(v) >= spec.limits.max_coin - 1e-9),
           "parts_gross": {p: round(sum(abs(v) for v in d.values()), 3) for p, d in book["parts"].items()},
           "parts_net": {p: round(sum(d.values()), 3) for p, d in book["parts"].items()},
           "maintenance_margin": round(mm, 4), "carry_mult": book["carry_mult"], "fade_source": book["fade_source"],
           "cold_start_held": book.get("cold_start_held"), "pre_clip_gross_note": "; ".join(n for n in book.get("notes", []) if "gross" in n),
           "loss_if_every_long_stop_fires": round(long_stop, 4), "loss_if_every_short_stop_fires": round(short_stop, 4)}
    alts = by(lambda c: kind(c) == "alt" and w[c] != 0)
    netc = sum(crypto.values())
    out["alt_move_to_liquidation"] = round(-(1 - mm) / alts, 3) if alts else None          # alts alone move this much, majors flat
    out["market_move_to_liquidation"] = round(-(1 - mm) / netc, 3) if netc else None       # every crypto leg moves together
    out["over_leg_loss"] = sorted(c for c, v in w.items() if spec.leg_loss is not None and abs(v) * xs.PCT_MIN > spec.leg_loss + 1e-12)
    return out


def leverage_of(c: str, modes: Optional[dict]) -> float:
    m = (modes or {}).get(c) or {}
    try:
        lev = float(m.get("lev") or 0.0)
    except (TypeError, ValueError):
        lev = 0.0
    return lev if lev >= 1.0 else float(DEFAULT_LEV)


def isolated(c: str, modes: Optional[dict]) -> bool:
    return se.isolated(c, modes)


def maintenance(w: Mapping[str, float], modes: Optional[dict]) -> float:
    """Maintenance margin on the cross legs, as a share of equity: half of initial at each market's top leverage (hl_hold.MAINT_SHARE)."""
    return float(sum(abs(v) * MAINT_SHARE / leverage_of(c, modes) for c, v in w.items() if not isolated(c, modes)))


# ------------------------------------------------------------------------------------------------ liquidity at the exits
class Liquidity:
    """Exit cost and the share an IOC order within IOC_BAND fills, per coin, for a signed trade (dollars: negative sells into the bids,
    positive buys from the asks) at a stress (spread multiple, depth divided by). From recorded books when given (hl_capacity.Snapshot
    lists): the book walked at the size times the depth cut, plus the widened half spread. Else the square-root rule of hl_hold: one day's
    volatility times the root of the trade's share of a day's volume, the volume divided by the depth cut."""

    def __init__(self, snaps: Optional[Dict[str, list]] = None, adv: Optional[Mapping[str, float]] = None, vol: Optional[Mapping[str, float]] = None):
        self.snaps, self.adv, self.vol = snaps or {}, dict(adv or {}), dict(vol or {})

    def _adv(self, c: str) -> float:
        return float(self.adv.get(c) or (1e9 if kind(c) == "major" else (2e7 if kind(c) == "alt" else 5e6)))

    def _vol(self, c: str) -> float:
        return float(self.vol.get(c) or (0.025 if kind(c) == "major" else (0.045 if kind(c) == "alt" else 0.015)))

    def base_bp(self, c: str) -> float:
        """What the backtests charge a side: the fee and the slippage tier (hl_edge; builder markets at hl_xyz's worst tier, off growth mode)."""
        if kind(c) == "builder":
            return XYZ_BP
        return PERP_TAKER_BP + (SLIP_LARGE_BP if self._adv(c) >= 1e8 else SLIP_SMALL_BP)

    def cost_bp(self, c: str, usd: float, stress: Tuple[float, float] = (1.0, 1.0)) -> float:
        spread, depth = stress
        fee = PERP_TAKER_BP if kind(c) != "builder" else XYZ_BP - 8.0
        snaps = self.snaps.get(c)
        if snaps and usd:
            from .hl_capacity import cost_at
            med, _, thin = cost_at(snaps, float(usd) * depth)
            half = float(np.median([abs(s.asks[0][0] / s.mid - 1) * 1e4 for s in snaps if s.asks and s.mid]))
            if np.isfinite(med) and thin <= 0.5:
                return fee + med + (spread - 1.0) * half
        impact = 1e4 * IMPACT_Y * self._vol(c) * math.sqrt(abs(float(usd)) * depth / self._adv(c)) if usd else 0.0
        return fee + (self.base_bp(c) - fee) * spread + impact

    def fill_share(self, c: str, usd: float, stress: Tuple[float, float] = (1.0, 1.0), looks: int = 1) -> float:
        """The share of the trade that IOC orders within IOC_BAND of the mid fill in `looks` tries, the book refilling between them. A wider
        spread leaves less of the band for resting size, so the band is narrowed by the spread multiple."""
        spread, depth = stress
        size = abs(float(usd))
        if size <= 0:
            return 1.0
        snaps = self.snaps.get(c)
        if snaps:
            near = [sum(px * sz for px, sz in (s.bids if usd < 0 else s.asks) if abs(px / s.mid - 1) <= IOC_BAND / spread) for s in snaps if s.mid]
            avail = float(np.median(near)) / depth if near else 0.0
        else:
            avail = self._adv(c) * 2e-4 / depth / spread            # resting within 50 bp: about 0.02 % of a day's volume (assumed)
        return float(min(1.0, looks * avail / size))


# ------------------------------------------------------------------------------------------------ the shock simulator
@dataclass
class Shock:
    name: str
    what: str
    ret: pd.DataFrame                    # steps x coins: each step's simple return (a coin not named does not move)
    fund: pd.DataFrame                   # steps x coins: funding paid by a long for the step (a short receives it)
    step_hours: int = 1
    pc: Optional[np.ndarray] = None      # the PC's loop is running (default always)
    up: Optional[np.ndarray] = None      # the exchange is up (default always)
    gap: Optional[np.ndarray] = None     # the step's move is a jump: a stop fills at the price after it, not at its trigger
    stress: Tuple[float, float] = STRESS["crash"]
    adl_step: Optional[int] = None       # auto-deleveraging closes every winning leg (of adl_side, or both) at this step
    adl_side: Optional[int] = None
    fade_exit: Optional[int] = None      # the step the weekend legs are closed by the hourly pass (Monday 04:00 UTC)
    with_fade: bool = False
    proxied: List[str] = field(default_factory=list)
    frozen_settle: Optional[Dict[str, Tuple[int, float]]] = None     # Audit V07: {coin: (settle_step, settle_px_mult)} validator freeze & force-settle

    def __post_init__(self):
        n = len(self.ret)
        self.pc = np.ones(n, bool) if self.pc is None else np.asarray(self.pc, bool)
        self.up = np.ones(n, bool) if self.up is None else np.asarray(self.up, bool)
        self.gap = np.zeros(n, bool) if self.gap is None else np.asarray(self.gap, bool)


def simulate_shock(book: dict, spec: BookSpec, shock: Shock, liq: Liquidity, exch: bool, modes: Optional[dict] = None) -> dict:
    """One path. Equity starts at 1. Positions are shares of the starting equity, marked each step. Returns the loss and what acted.
    Order inside a step: the move (and any exchange stop it crosses), funding, isolated and account liquidation, ADL; then, only while the
    PC runs, its limits (check_halt), a flatten's next fills, the funding stop, the throttle, re-hedging what ADL took, the fade's exit,
    and the stops set again."""
    w = {c: v for c, v in book["weights"].items() if v and (shock.with_fade or kind(c) != "builder")}
    coins = sorted(w)
    n = dict(w)
    carry_share = {c: (book["parts"]["carry"].get(c, 0.0) / w[c]) if w[c] else 0.0 for c in coins}
    px = {c: 1.0 for c in coins}
    anchor = {c: 1.0 for c in coins}
    dist = {c: stop_distance(spec, w[c]) for c in coins}
    live = {c: bool(exch) for c in coins}
    reopen_gap = False                                      # the venue was down: its first step up is a gap for the stops
    run_against = {c: 0 for c in coins}
    prints = max(1, math.ceil(se.FUNDING_STOP_PRINTS / shock.step_hours))
    per_day = max(1, 24 // shock.step_hours)
    looks = LOOKS_PER_HOUR * shock.step_hours
    E, low, slip, k_now = 1.0, 1.0, 0.0, 1.0
    halt: dict = {"peak": 1.0, "day": "0", "day_start": 1.0}
    frozen_settle = dict(shock.frozen_settle or {})
    frozen_now: set = set()
    ev = {"pc_stop": None, "exch_stops": [], "stops_unfilled": [], "funding_stops": [], "iso_liquidated": [], "adl_closed": [], "adl_reopened": [],
          "frozen_settled": [], "account_liquidated": None, "flatten_left": None}
    flat = False
    closed_by_adl: Dict[str, float] = {}

    def close(c: str, share: float = 1.0) -> None:
        """Trades share of the leg out at the scenario's depth; the trade sells a long into the bids and buys a short back from the asks."""
        nonlocal E, slip
        if c in frozen_now:                                 # single-market freeze: venue refuses all orders on this coin until settlement
            return
        q = n[c] * share
        cost = abs(q) * liq.cost_bp(c, -q * spec.equity, shock.stress) * 1e-4
        E -= cost
        slip += cost
        n[c] -= q

    for t in range(len(shock.ret)):
        rt, ft = shock.ret.iloc[t], shock.fund.iloc[t]
        frozen_now.clear()
        frozen_now.update(c for c, (st_step, _) in frozen_settle.items() if t < st_step)
        if not shock.up[t]:                                 # nothing trades, triggers or is liquidated, but the book is still marked:
            for c in coins:                                 # the move and the scenario's funding accrue (audit E01: they were dropped,
                R = float(rt.get(c, 0.0) or 0.0)            # so an outage ending the horizon hid its loss), and the reopen is a gap
                if n[c]:
                    E += n[c] * R
                    n[c] *= 1 + R
                px[c] *= 1 + R
            for c in coins:
                if n[c]:
                    E -= n[c] * float(ft.get(c, 0.0) or 0.0)
            low = min(low, E)
            reopen_gap = True
            continue
        pc = bool(shock.pc[t])
        day = str(t // per_day)
        if pc and halt.get("day") != day:                   # the loop's first look of a UTC day fixes the day's start, before the day moves
            halt["day"], halt["day_start"] = day, E
        jump = bool(shock.gap[t]) or reopen_gap
        reopen_gap = False
        for c in coins:
            if c in frozen_now:                             # frozen market: no trading, no stop execution, mark frozen until settlement
                continue
            if c in frozen_settle and t == frozen_settle[c][0]:
                settle_px = max(0.0, float(frozen_settle[c][1]))
                if n[c]:
                    if live[c]:                             # resting stop cannot fill on a validator-frozen / delisted market
                        live[c] = False
                        ev["stops_unfilled"].append(c)
                    E += n[c] * (settle_px / px[c] - 1.0)
                    n[c] = 0.0
                    ev["frozen_settled"].append(c)
                px[c] = settle_px
                continue
            R = float(rt.get(c, 0.0) or 0.0)
            p_new = px[c] * (1 + R)
            if n[c] and live[c]:
                side = 1.0 if n[c] > 0 else -1.0
                trig = anchor[c] * (1 - side * dist[c])
                if (p_new <= trig) if side > 0 else (p_new >= trig):
                    fill = p_new if jump else trig
                    live[c] = False
                    if side * (fill / trig - 1) < -TRIG_SLIP:        # past the stop's limit price: nothing fills, and the order is gone
                        ev["stops_unfilled"].append(c)
                    else:
                        E += n[c] * (fill / px[c] - 1)
                        n[c] *= fill / px[c]
                        px[c] = p_new
                        close(c)
                        ev["exch_stops"].append(c)
                        continue
            E += n[c] * R
            n[c] *= 1 + R
            px[c] = p_new
        for c in coins:
            if n[c]:
                E -= n[c] * float(ft.get(c, 0.0) or 0.0)
        for c in coins:                                       # an isolated leg is closed by the venue once the move passes its margin's
            adverse = -np.sign(w[c]) * (px[c] - 1)          # maintenance; past the whole margin the venue, not the account, takes the rest
            if n[c] and isolated(c, modes) and adverse >= ISO_SURVIVE:
                E += abs(w[c]) * max(0.0, adverse - 1.0 / se.ISO_LEV)
                n[c] = 0.0
                ev["iso_liquidated"].append(c)
        if shock.adl_step is not None and t == shock.adl_step:
            for c in coins:
                if n[c] and w[c] * (px[c] - 1) > 0 and (shock.adl_side is None or np.sign(n[c]) == shock.adl_side):
                    closed_by_adl[c] = w[c]
                    n[c] = 0.0
                    ev["adl_closed"].append(c)
        if (any(n.values()) and E <= maintenance(n, modes)) or E <= 0.0:
            for c in coins:
                if n[c]:
                    close(c)
            E = max(0.0, E)
            ev["account_liquidated"] = t
            low = min(low, E)
            break
        low = min(low, E)
        if not pc:
            continue
        why = hx.check_halt(E, halt, day, spec.max_dd, spec.max_day)
        if why and not flat:
            flat = True
            ev["pc_stop"] = {"step": t, "why": why}
        if flat:
            for c in coins:
                if n[c]:
                    close(c, liq.fill_share(c, -n[c] * spec.equity, shock.stress, looks))
            left = sum(abs(v) for v in n.values())
            ev["flatten_left"] = round(left, 4) if left > 1e-9 else None
            continue
        for c in coins:                                       # the funding stop: 2 hourly prints at 0.1 % an hour against the leg
            if not n[c] or kind(c) == "builder":
                continue
            against = np.sign(n[c]) * float(ft.get(c, 0.0) or 0.0) / shock.step_hours
            run_against[c] = run_against[c] + 1 if against >= se.FUNDING_STOP_RATE else 0
            if run_against[c] >= prints:
                close(c)
                ev["funding_stops"].append(c)
        k = max(0.0, 1 - (1 - E / float(halt.get("peak", E))) / dynamic.TURBO_DD)
        if k < k_now - 1e-3:                                   # the throttle cuts the carry part of each leg
            ratio = k / k_now
            for c in coins:
                if n[c] and carry_share[c]:
                    # The carry part as a signed notional. A share above 1 (another sleeve nets against carry on this coin) can flip the
                    # leg's sign when the carry part is cut; the old max(1e-12, ...) clamp then made the share about 1e12 (audit V05).
                    carry_n = carry_share[c] * n[c]
                    cut = carry_n * (1 - ratio)
                    close(c, cut / n[c])
                    carry_share[c] = (carry_n - cut) / n[c] if n[c] else 0.0
            k_now = k
        for c, w0 in list(closed_by_adl.items()):              # the next pass trades the legs ADL took back to their targets
            n[c] = w0 * E
            cost = abs(n[c]) * liq.cost_bp(c, n[c] * spec.equity, shock.stress) * 1e-4
            E -= cost
            slip += cost
            anchor[c] = px[c]
            live[c] = bool(exch)
            ev["adl_reopened"].append(c)
            del closed_by_adl[c]
        if shock.fade_exit is not None and t >= shock.fade_exit:
            for c in coins:
                if n[c] and kind(c) == "builder":
                    close(c)
        if exch:                                               # each pass sets a stop again once the mid has moved a quarter of its distance
            for c in coins:                                    # either way (exch_stops.fresh): a slow move against the leg is followed
                if not n[c] or c in frozen_now:
                    continue
                if not live[c] or abs(px[c] / anchor[c] - 1) > xs.REANCHOR_SHARE * dist[c]:
                    anchor[c], live[c] = px[c], True
                    dist[c] = stop_distance(spec, n[c] / max(E, 1e-9))
    gross0 = sum(abs(v) for v in w.values())
    return {"loss": round(1 - E, 4), "worst": round(1 - low, 4), "gross": round(gross0, 3), "pc_stop": ev["pc_stop"],
            "exch_stops": len(ev["exch_stops"]), "stops_unfilled": len(ev["stops_unfilled"]), "funding_stops": len(ev["funding_stops"]),
            "iso_liquidated": len(ev["iso_liquidated"]), "adl_closed": len(ev["adl_closed"]), "adl_reopened": len(ev["adl_reopened"]),
            "frozen_settled": len(ev["frozen_settled"]), "account_liquidated": ev["account_liquidated"], "flatten_left": ev["flatten_left"],
            "throttle_end": round(k_now, 3), "slippage_pct": round(slip, 5), "slippage_usd": round(slip * spec.equity, 2),
            "proxied": list(shock.proxied)}


# ------------------------------------------------------------------------------------------------ the shocks
def _ramp(total: float, steps: int, a: int, b: int) -> np.ndarray:
    """A move of `total` spread evenly in log over steps a..b-1 of `steps`."""
    out = np.zeros(steps)
    if b > a:
        out[a:b] = math.expm1(math.log1p(total) / (b - a))
    return out


def _frame(coins: Sequence[str], steps: int, fn: Callable[[str], np.ndarray]) -> pd.DataFrame:
    return pd.DataFrame({c: fn(c) for c in coins}, index=range(steps)) if coins else pd.DataFrame(index=range(steps))


def synthetic_shocks(book: dict) -> List[Shock]:
    """The committee's list, hour by hour, on the book's own coins and sides. Sizes are round numbers set before any was run."""
    w = book["weights"]
    carry = book["parts"]["carry"]
    coins = sorted(w)
    side = {c: (1.0 if w[c] > 0 else -1.0) for c in coins}
    zero = lambda c: np.zeros(steps)
    out: List[Shock] = []
    steps = 72
    for rate, label in ((0.0003, "funding_flip"), (0.00095, "funding_flip_under_stop")):
        f = _frame(coins, steps, lambda c: np.full(steps, side[c] * rate) if kind(c) != "builder" else np.zeros(steps))
        out.append(Shock(label, f"every crypto leg's funding turns against it at {rate:.3%} an hour for 3 days, prices flat"
                         + (" (just under the 0.1 %/h funding stop)" if rate > 0.0009 else ""), _frame(coins, steps, zero), f, stress=STRESS["normal"]))
    steps = 24
    mv = {"BTC": 0.10, "ETH": 0.03}
    r = _frame(coins, steps, lambda c: _ramp(mv.get(c, -0.30), steps, 0, 24) if kind(c) != "builder" else np.zeros(steps))
    f = _frame(coins, steps, lambda c: np.full(steps, -0.0001 if kind(c) == "alt" else 0.00005))
    out.append(Shock("alt_crash_btc_rally", "alts -30 % over a day while BTC +10 % and ETH +3 %; alt funding turns negative", r, f))
    steps = 12
    up = np.ones(steps, bool)
    up[2:6] = False
    r = _frame(coins, steps, lambda c: _ramp(-0.12 if kind(c) == "major" else -0.20, steps, 2, 6) if kind(c) != "builder" else np.zeros(steps))
    out.append(Shock("outage_crash", "the exchange is down 4 hours while majors fall 12 % and alts 20 %; it reopens on a gap with a tenth of the depth",
                     r, _frame(coins, steps, zero), up=up, stress=STRESS["reopen"]))
    r = _frame(coins, steps, lambda c: _ramp(-0.08 if kind(c) == "major" else -0.15, steps, 0, 6) + _ramp(-0.05 if kind(c) == "major" else -0.15, steps, 6, 12)
               if kind(c) != "builder" else np.zeros(steps))
    out.append(Shock("adl_crash", "alts -15 % in 6 hours, auto-deleveraging closes every winning short, alts -15 % more; the next pass re-hedges",
                     r, _frame(coins, steps, zero), adl_step=5, adl_side=-1))
    sq = lambda c: (_ramp(0.25, steps, 0, 6) + _ramp(0.20, steps, 6, 12)) if (carry.get(c, 0.0) < 0) else (_ramp(0.05, steps, 0, 12) if kind(c) != "builder" else np.zeros(steps))
    out.append(Shock("adl_squeeze", "carry shorts squeeze +25 % in 6 hours, ADL closes every winning long, the shorts run +20 % more",
                     _frame(coins, steps, sq), _frame(coins, steps, zero), adl_step=5, adl_side=1))
    r = _frame(coins, steps, lambda c: (_ramp(0.35, steps, 0, 12) if carry.get(c, 0.0) < 0 else _ramp(0.05, steps, 0, 12)) if kind(c) != "builder" else np.zeros(steps))
    f = _frame(coins, steps, lambda c: np.full(steps, 0.0003 if carry.get(c, 0.0) < 0 else 0.0))
    out.append(Shock("short_squeeze", "every short carry leg +35 % in 12 hours, the longs +5 %", r, f))
    crypto = [c for c in coins if kind(c) != "builder"]
    if crypto:
        big = max(crypto, key=lambda c: abs(w[c]))
        steps = 3
        r = _frame(coins, steps, lambda c: np.array([0.0, -side[c] * 0.25, 1 / (1 - side[c] * 0.25) - 1]) if c == big else np.zeros(steps))
        g = np.array([False, True, True])
        out.append(Shock("oracle_deviation", f"the largest crypto leg ({big}) marks 25 % against for one hour, then back", r, _frame(coins, steps, zero), gap=g))
        # Audit V07 (JELLY/XPL 2025): single-market manipulation where a small-cap short is frozen by validators and force-settled at 2.5x
        short_alts = [c for c in crypto if kind(c) == "alt" and w[c] < 0]
        alts = [c for c in crypto if kind(c) == "alt"]
        pool = short_alts or alts or crypto
        victim = max(pool, key=lambda c: (abs(w[c]), c))
        settle_px = 2.5 if w[victim] < 0 else 0.4
        desc = "short squeezed & force-settled at 2.5x" if w[victim] < 0 else "long crashed & force-settled at 0.4x"
        out.append(Shock("frozen_and_settled",
                         f"single-market manipulation (V07, JELLY/XPL): {victim} validator-frozen then {desc} with stops unfilled",
                         _frame(coins, steps, zero), _frame(coins, steps, zero),
                         gap=np.array([False, True, False]), stress=STRESS["reopen"],
                         frozen_settle={victim: (1, settle_px)}))
    steps = 12
    pc = np.zeros(steps, bool)
    r = _frame(coins, steps, lambda c: _ramp(-0.08 if kind(c) == "major" else -0.18, steps, 0, 12) if kind(c) != "builder" else np.zeros(steps))
    f = _frame(coins, steps, lambda c: np.full(steps, side[c] * 0.0002) if kind(c) != "builder" else np.zeros(steps))
    out.append(Shock("pc_offline_12h", "the PC is off 12 hours while majors grind 8 % and alts 18 % lower, funding against every leg",
                     r, f, pc=pc))
    fade = [c for c in coins if kind(c) == "builder"]
    if fade:
        steps = 8                                             # Sunday 20:00 to Monday 04:00 UTC, the reopen at step 4 (Asia from Monday 00:00)
        for g_, label in ((0.06, "weekend_gap_6"), (0.12, "weekend_gap_12"), (0.25, "weekend_gap_25")):
            r = _frame(coins, steps, lambda c: (np.eye(1, steps, 4).ravel() * (-side[c] * g_)) if kind(c) == "builder" else np.zeros(steps))
            gp = np.zeros(steps, bool)
            gp[4] = True
            out.append(Shock(label, f"every weekend leg opens {g_:.0%} against it at the Monday reopen", r, _frame(coins, steps, zero), gap=gp,
                             stress=STRESS["weekend"], with_fade=True, fade_exit=7))
        steps = 18
        pc = np.zeros(steps, bool)
        r = _frame(coins, steps, lambda c: (_ramp(-side[c] * 0.10, steps, 4, 18) if kind(c) == "builder"
                                            else _ramp(-0.08 if kind(c) == "major" else -0.25 if kind(c) == "alt" else 0.0, steps, 0, 18)))
        f = _frame(coins, steps, lambda c: np.full(steps, side[c] * 0.0003) if kind(c) != "builder" else np.zeros(steps))
        gp = np.zeros(steps, bool)
        gp[4] = True
        out.append(Shock("perfect_storm", "Sunday night, PC off 18 hours: weekend legs 10 % against into the US open, alts -25 %, BTC -8 %, funding "
                         "against every crypto leg at 0.03 %/h, a tenth of the depth", r, f, pc=pc, gap=gp, stress=STRESS["reopen"], with_fade=True, fade_exit=8))
    return out


# ------------------------------------------------------------------------------------------------ history: today's weights through old days
def window_shock(book: dict, P: pd.DataFrame, F: pd.DataFrame, name: str, start: str, end: str) -> Optional[Shock]:
    """Daily closes of the window. A coin with under 80 % of its days moves with the equal-weight alt basket of the day, pays its median
    funding, and is named; builder legs are left out (no weekend fade in these windows). None when the panel does not cover the window."""
    a, b = pd.Timestamp(start), pd.Timestamp(end)
    if not len(P) or P.index.min() > a or P.index.max() < b:
        return None
    days = P.index[(P.index >= a - pd.Timedelta(days=1)) & (P.index <= b)]
    R = P.loc[days].pct_change(fill_method=None).iloc[1:]
    Fw = F.reindex(index=R.index, columns=P.columns)
    alts = [c for c in R.columns if kind(c) == "alt"]
    basket = R[alts].median(axis=1)
    fmed = Fw[alts].median(axis=1).fillna(0.0)
    ret, fund, proxied = {}, {}, []
    for c in sorted(c for c in book["weights"] if kind(c) != "builder"):
        own = R[c] if c in R.columns else None
        if own is None or own.notna().mean() < 0.8:
            proxied.append(c)
            ret[c], fund[c] = basket.fillna(0.0).to_numpy(), fmed.to_numpy()
        else:
            ret[c], fund[c] = own.fillna(0.0).to_numpy(), Fw[c].fillna(fmed).to_numpy()
    idx = range(len(R))
    return Shock(name, f"{start}..{end} daily closes", pd.DataFrame(ret, index=idx), pd.DataFrame(fund, index=idx), step_hours=24, proxied=proxied)


def proxy_share(book: dict, shock: Shock) -> float:
    g = sum(abs(v) for c, v in book["weights"].items() if kind(c) != "builder")
    return round(sum(abs(book["weights"][c]) for c in shock.proxied) / g, 3) if g else 0.0


# ------------------------------------------------------------------------------------------------ history: the book as it held then
def apply_stops(r: pd.Series, max_dd: float, max_day: float) -> Tuple[pd.Series, Optional[str]]:
    """The daily record with the PC's limits: flat from the first day the loss passes max_day or the drawdown max_dd, until cleared by hand
    (here: to the end). Checked at the close, so an intraday trip is late by up to a day."""
    eq, peak, out, hit = 1.0, 1.0, [], None
    for d, x in r.items():
        if hit:
            out.append(0.0)
            continue
        out.append(float(x))
        eq *= 1 + float(x)
        peak = max(peak, eq)
        if float(x) <= -max_day or 1 - eq / peak >= max_dd:
            hit = f"{pd.Timestamp(d).date()}: " + ("day" if float(x) <= -max_day else "drawdown")
    return pd.Series(out, index=r.index), hit


def window_record(sim: pd.DataFrame, spec: BookSpec, start: str, end: str) -> Optional[dict]:
    s = sim[(sim.index >= pd.Timestamp(start)) & (sim.index <= pd.Timestamp(end))]
    if not len(s):
        return None
    r = s["ret"]
    eq = (1 + r).cumprod()
    _, hit = apply_stops(r, spec.max_dd, spec.max_day)
    return {"days": int(len(r)), "return": round(float(eq.iloc[-1] - 1), 4), "worst_day": round(float(r.min()), 4),
            "max_dd": round(float((1 - eq / np.maximum(eq.cummax(), 1.0)).max()), 4), "pc_stop": hit,
            "day_stop_days": int((r <= -spec.max_day).sum()), "exch_stop_flat10": int(s["stop_n"].sum()), "exch_stop_by_weight": int(s["wstop_n"].sum()),
            "exch_stop_by_weight_loss": round(float(s["wstop_loss"].sum()), 4), "gross_mean": round(float(s["gross"].mean()), 2),
            "throttle_min": round(float(s["carry_k"].min()) / spec.mult, 3)}


def record_summary(sim: pd.DataFrame, spec: BookSpec) -> dict:
    r = sim["ret"]
    eq = (1 + r).cumprod()
    stopped, hit = apply_stops(r, spec.max_dd, spec.max_day)
    yrs = max(len(r) / 365, 1e-9)
    return {"from": str(r.index[0].date()), "to": str(r.index[-1].date()), "annual": round(float(eq.iloc[-1] ** (1 / yrs) - 1), 4),
            "sharpe": round(sharpe(r, 365), 3), "max_dd": round(float((1 - eq / np.maximum(eq.cummax(), 1.0)).max()), 4),
            "worst_day": round(float(r.min()), 4), "day_stop_days": int((r <= -spec.max_day).sum()), "first_pc_stop": hit,
            "with_stops_flat_after": round(float((1 + stopped).prod() - 1), 4), "gross_mean": round(float(sim["gross"].mean()), 2),
            "gross_max": round(float(sim["gross"].max()), 2), "by_year": {int(y): round(float((1 + g).prod() - 1), 4) for y, g in r.groupby(r.index.year)}}


# ------------------------------------------------------------------------------------------------ statistics
def sr_daily(r: pd.Series) -> float:
    s = float(r.std(ddof=1))
    return float(r.mean()) / s if s > 0 else 0.0


def dsr_table(r: pd.Series, periods: int = 365, trials: int = TRIALS, sds: Sequence[float] = SR_SDS) -> dict:
    """The deflated Sharpe at the firm's count for each annual spread of trial Sharpes (per-period variance sd^2 / periods)."""
    r = r.dropna()
    out = {"periods": int(len(r)), "sharpe": round(sharpe(r, periods), 3), "psr_0": round(probabilistic_sharpe(r), 4), "trials": trials}
    for sd in sds:
        out[f"dsr_sd{sd:g}"] = round(float(deflated_sharpe(r, trials, sd ** 2 / periods)), 4)
        out[f"bar_sharpe_sd{sd:g}"] = round(expected_max_sharpe(trials, sd ** 2 / periods) * math.sqrt(periods), 3)
    return out


def min_track_record(r: pd.Series, periods: int = 365, target: float = 0.0, alpha: float = 0.05) -> Optional[float]:
    """Bailey and Lopez de Prado (2012): periods needed before PSR(target) reaches 1 - alpha at the sample's Sharpe, skew and kurtosis. Years."""
    r = r.dropna()
    if len(r) < 10:
        return None
    sr = sr_daily(r)
    tgt = target / math.sqrt(periods)
    if sr <= tgt:
        return float("inf")
    g3, g4 = float(st.skew(r)), float(st.kurtosis(r, fisher=False))
    n = 1 + (1 - g3 * sr + (g4 - 1) / 4 * sr ** 2) * (st.norm.ppf(1 - alpha) / (sr - tgt)) ** 2
    return round(n / periods, 2)


def lo_sharpe(r: pd.Series, periods: int = 365, lags: int = 10) -> dict:
    """Lo (2002): the annual Sharpe corrected for serial correlation, and the first autocorrelations. Smoothed or stale marks inflate a
    Sharpe through positive autocorrelation."""
    r = r.dropna()
    rho = [float(r.autocorr(k)) if len(r) > k + 2 else 0.0 for k in range(1, lags + 1)]
    rho = [0.0 if not math.isfinite(v) else v for v in rho]
    q = periods
    denom = q + 2 * sum((q - k) * rho[k - 1] for k in range(1, min(lags, q - 1) + 1))
    eta = q / math.sqrt(denom) if denom > 0 else float("nan")
    return {"ac1": round(rho[0], 3), "ac1_5_sum": round(sum(rho[:5]), 3), "sharpe_lo": round(sr_daily(r) * eta, 3) if math.isfinite(eta) else None}


def tails(r: pd.Series, q: float = 0.025, periods: int = 365) -> dict:
    r = r.dropna()
    if len(r) < 20:
        return {}
    var = float(r.quantile(q))
    es = float(r[r <= var].mean())
    mu, sd = float(r.mean()), float(r.std(ddof=1))
    es_norm = mu - sd * float(st.norm.pdf(st.norm.ppf(q))) / q
    pos = r[r > 0].sort_values(ascending=False)
    k = max(1, int(round(0.01 * len(r))))
    return {"skew": round(float(st.skew(r)), 3), "excess_kurtosis": round(float(st.kurtosis(r)), 3), "var_97_5": round(var, 5),
            "es_97_5": round(es, 5), "es_97_5_if_normal": round(es_norm, 5), "es_ratio": round(es / es_norm, 2) if es_norm else None,
            "worst": round(float(r.min()), 5), "best": round(float(r.max()), 5),
            "best_1pct_share_of_gain": round(float(pos.iloc[:k].sum() / r.sum()), 3) if r.sum() > 0 else None,
            "sharpe_without_best_1pct": round(sharpe(r.drop(pos.index[:k]), periods), 3)}


def newey_west_var(x: np.ndarray, lags: Optional[int] = None) -> float:
    x = np.asarray(x, float) - np.mean(x)
    n = len(x)
    L = int(4 * (n / 100) ** (2 / 9)) if lags is None else lags
    v = float(x @ x) / n
    for k in range(1, L + 1):
        v += 2 * (1 - k / (L + 1)) * float(x[k:] @ x[:-k]) / n
    return max(v, 1e-30)


def kolmogorov_p(x: float) -> float:
    """P(sup |Brownian bridge| > x)."""
    if x <= 0:
        return 1.0
    return float(max(0.0, min(1.0, 2 * sum((-1) ** (j - 1) * math.exp(-2 * j * j * x * x) for j in range(1, 101)))))


def cusum_test(r: pd.Series) -> dict:
    """Ploberger and Kramer's OLS-CUSUM on the mean, with a Newey-West long-run variance. Large: the mean is not the same throughout."""
    x = r.dropna().to_numpy(float)
    n = len(x)
    if n < 30:
        return {}
    s = np.cumsum(x - x.mean())
    stat = float(np.abs(s).max() / math.sqrt(newey_west_var(x) * n))
    return {"stat": round(stat, 3), "p": round(kolmogorov_p(stat), 4), "crit_5pct": 1.358, "peak_at": str(r.dropna().index[int(np.abs(s).argmax())].date())}


def sup_f_test(r: pd.Series, trim: float = 0.15) -> dict:
    """Andrews' sup-F for one break in the mean at an unknown date (critical values for one restriction at 15 % trimming, Andrews 2003:
    7.12 / 8.68 / 12.16 at 10 / 5 / 1 %), with a Newey-West variance. Reports the date and the Sharpe either side of it."""
    s = r.dropna()
    x = s.to_numpy(float)
    n = len(x)
    if n < 40:
        return {}
    v = newey_west_var(x)
    cs = np.cumsum(x)
    lo, hi = int(trim * n), int((1 - trim) * n)
    best, at = -1.0, lo
    for k in range(lo, hi):
        m1, m2 = cs[k - 1] / k, (cs[-1] - cs[k - 1]) / (n - k)
        f = (m1 - m2) ** 2 / (v * (1 / k + 1 / (n - k)))
        if f > best:
            best, at = f, k
    return {"stat": round(best, 2), "crit_5pct": 8.68, "crit_1pct": 12.16, "break": bool(best > 8.68), "date": str(s.index[at].date()),
            "sharpe_before": round(sharpe(s.iloc[:at], 365), 2), "sharpe_after": round(sharpe(s.iloc[at:], 365), 2)}


def rolling_sharpe(r: pd.Series, window: int, periods: int = 365) -> dict:
    r = r.dropna()
    if len(r) < window + 5:
        return {}
    roll = r.rolling(window).mean() / r.rolling(window).std() * math.sqrt(periods)
    roll = roll.dropna()
    return {"window": window, "min": round(float(roll.min()), 2), "p10": round(float(roll.quantile(0.1)), 2), "median": round(float(roll.median()), 2),
            "max": round(float(roll.max()), 2), "share_below_0": round(float((roll < 0).mean()), 3), "last": round(float(roll.iloc[-1]), 2),
            "min_at": str(roll.idxmin().date())}


def by_year(r: pd.Series, periods: int = 365) -> Dict[int, dict]:
    return {int(y): {"sharpe": round(sharpe(g, periods), 2), "return": round(float((1 + g).prod() - 1), 4), "n": int(len(g))}
            for y, g in r.dropna().groupby(r.dropna().index.year)}


def component_stats(r: pd.Series, periods: int = 365, window: Optional[int] = None) -> dict:
    """Every number part 2 asks of one return record."""
    r = r.dropna()
    if len(r) < 20:
        return {"error": f"only {len(r)} periods"}
    return {"from": str(r.index[0].date()), "to": str(r.index[-1].date()), **dsr_table(r, periods),
            "min_track_years_sr0": min_track_record(r, periods), "min_track_years_bar": min_track_record(r, periods,
                                                                                                 expected_max_sharpe(TRIALS, FIRM_SR_SD ** 2 / periods) * math.sqrt(periods)),
            "lo": lo_sharpe(r, periods), "tails": tails(r, periods=periods), "by_year": by_year(r, periods),
            "rolling": rolling_sharpe(r, window or (182 if periods > 100 else 13), periods), "cusum": cusum_test(r), "sup_f": sup_f_test(r)}


def selection_luck(n_books: int, days: int, periods: int = 365) -> float:
    """The expected best annual Sharpe among n_books with no edge at all, each measured over `days`: what picking the top of a short
    scoreboard returns by luck (the Sharpe estimate's spread is about 1 / root(days) a day)."""
    return round(expected_max_sharpe(n_books, 1.0 / days) * math.sqrt(periods), 2)


# ------------------------------------------------------------------------------------------------ overfitting: CSCV and walk-forward
def pbo_cscv(M: pd.DataFrame, blocks: int = 16, periods: int = 365) -> dict:
    """Combinatorially symmetric cross-validation: every split of `blocks` time blocks into halves; the variant best in-sample is ranked
    out of sample. PBO is the share of splits where it falls to the lower half. Also the chance it loses out of sample, and the slope of
    out-of-sample on in-sample Sharpe across variants (negative: the better it looked, the worse it did)."""
    X = M.dropna(how="any").to_numpy(float)
    T, N = X.shape if X.ndim == 2 else (0, 0)
    if N < 2 or T < blocks * 4:
        return {"error": f"{N} variants on {T} shared periods: too few for {blocks} blocks"}
    edges = np.linspace(0, T, blocks + 1).astype(int)
    cnt = np.diff(edges).astype(float)
    S1 = np.array([X[a:b].sum(0) for a, b in zip(edges[:-1], edges[1:])])
    S2 = np.array([(X[a:b] ** 2).sum(0) for a, b in zip(edges[:-1], edges[1:])])

    def sr(mask):
        n = cnt[mask].sum()
        m = S1[mask].sum(0) / n
        v = (S2[mask].sum(0) - n * m ** 2) / max(n - 1, 1)
        return m / np.sqrt(np.maximum(v, 1e-30)) * math.sqrt(periods)
    lam, loss, slopes, best_oos = [], 0, [], []
    for c in itertools.combinations(range(blocks), blocks // 2):
        mask = np.zeros(blocks, bool)
        mask[list(c)] = True
        a, b = sr(mask), sr(~mask)
        j = int(np.argmax(a))
        rank = float((b < b[j]).sum() + 1 + 0.5 * ((b == b[j]).sum() - 1))
        w = rank / (N + 1)
        lam.append(math.log(w / (1 - w)))
        loss += int(b[j] < 0)
        best_oos.append(float(b[j]))
        if np.std(a) > 0:
            slopes.append(float(np.polyfit(a, b, 1)[0]))
    lam = np.array(lam)
    return {"variants": N, "periods": T, "blocks": blocks, "splits": len(lam), "pbo": round(float((lam <= 0).mean()), 3),
            "mean_logit": round(float(lam.mean()), 3), "p_oos_loss": round(loss / len(lam), 3), "median_oos_sharpe_of_is_best": round(float(np.median(best_oos)), 2),
            "slope_oos_on_is": round(float(np.median(slopes)), 3) if slopes else None,
            "full_sample_best": str(M.dropna(how="any").columns[int(np.argmax([sharpe(M[c].dropna(), periods) for c in M.dropna(how="any").columns]))])}


def governed(parts: Mapping[str, pd.Series], weights: Mapping[str, float], lever: Optional[str], mult: float, max_dd: float, max_day: float,
             throttle: bool = True) -> pd.Series:
    """A book holding each part at its weight, the lever part at mult x max(0, 1 - drawdown through yesterday / 25 %), and flat for good
    after the first day past max_day or a drawdown past max_dd (the PC's limits; cleared by hand, which this does not assume)."""
    df = pd.concat(dict(parts), axis=1).fillna(0.0)
    eq, peak, out, stopped = 1.0, 1.0, [], False
    for _, row in df.iterrows():
        if stopped:
            out.append(0.0)
            continue
        k = max(0.0, 1 - (1 - eq / peak) / dynamic.TURBO_DD) if throttle else 1.0
        x = sum(float(row[p]) * (mult * k if p == lever else 1.0) * float(weights.get(p, 1.0)) for p in df.columns)
        out.append(x)
        eq *= 1 + x
        peak = max(peak, eq)
        if x <= -max_day or 1 - eq / peak >= max_dd:
            stopped = True
    return pd.Series(out, index=df.index)


def _runs(idx: np.ndarray) -> List[np.ndarray]:
    if not len(idx):
        return []
    cut = np.flatnonzero(np.diff(idx) > 1) + 1
    return np.split(idx, cut)


def segment_growth(make: Callable[[pd.Series], pd.Series], base: pd.DataFrame, idx: np.ndarray) -> float:
    """Log growth summed over each contiguous run of idx, the book restarted (equity 1, no stop) at each run's start."""
    tot = 0.0
    for run in _runs(idx):
        r = make(base.iloc[run])
        g = float(np.log1p(r.clip(lower=-0.999999)).sum())
        tot += g
    return tot


def walk_splits(n: int, folds: int, purge: int, embargo: int, anchored: bool) -> List[Tuple[np.ndarray, np.ndarray]]:
    """Anchored walk-forward (train is everything up to purge days before the test fold) or purged k-fold (train on both sides, with
    purge days dropped either side of the test fold and embargo more after it). The first fold has no past, so walk-forward skips it."""
    edges = np.linspace(0, n, folds + 1).astype(int)
    out = []
    for i in range(folds):
        a, b = edges[i], edges[i + 1]
        test = np.arange(a, b)
        if anchored:
            train = np.arange(0, max(0, a - purge))
        else:
            train = np.array([j for j in range(n) if j < a - purge or j >= b + purge + embargo], dtype=int)
        if len(train) >= 30 and len(test):
            out.append((train, test))
    return out


def walk_forward(base: pd.DataFrame, make: Callable[[float], Callable[[pd.Series], pd.Series]], grid: Sequence[float], live: float,
                 folds: int = 6, purge: int = 7, embargo: int = 7) -> dict:
    """For each split, the grid value with the most in-sample log growth, then its out-of-sample growth beside the live value's and the
    most cautious value's (grid[0]). Both split kinds."""
    out = {}
    n = len(base)
    for kind_, anchored in (("walk_forward", True), ("purged_kfold", False)):
        rows = []
        for train, test in walk_splits(n, folds, purge, embargo, anchored):
            g_is = {v: segment_growth(make(v), base, train) for v in grid}
            pick = max(g_is, key=g_is.get)
            oos = {v: segment_growth(make(v), base, test) for v in grid}
            rows.append({"test": f"{base.index[test[0]].date()}..{base.index[test[-1]].date()}", "picked": pick,
                         "oos_picked": round(oos[pick], 4), "oos_live": round(oos[live], 4), "oos_cautious": round(oos[grid[0]], 4),
                         "oos_best": max(oos, key=oos.get)})
        if rows:
            out[kind_] = {"folds": rows, "live_picked_share": round(sum(r["picked"] == live for r in rows) / len(rows), 3),
                          "oos_growth_picked": round(sum(r["oos_picked"] for r in rows), 4), "oos_growth_live": round(sum(r["oos_live"] for r in rows), 4),
                          "oos_growth_cautious": round(sum(r["oos_cautious"] for r in rows), 4),
                          "is_oos_rank_agree": round(sum(r["picked"] == r["oos_best"] for r in rows) / len(rows), 3)}
    return out


# ------------------------------------------------------------------------------------------------ the repo's records (on the PC)
def _name(sym: str) -> str:
    s = sym[:-4] if sym.endswith("USDT") else sym
    return "k" + s[4:] if s.startswith("1000") else s


def load_binance_panel(start: str = "2019-09-01", root: Path = Path("data/universe"), ohlcv: Path = Path("data/universe_ohlcv")) -> Dict[str, pd.DataFrame]:
    """Binance's survivorship-free USDT perps (broad.load_universe's files, delisted coins kept), named as Hyperliquid names them, with the
    day's open, high and low from data/universe_ohlcv where it has them (else the close)."""
    from .broad import load_universe
    P, Q, F = load_universe(str(root), start)
    keep = [c for c in P.columns if str(c).endswith("USDT")]
    ren = {c: _name(c) for c in keep}
    P, Q, F = (x[keep].rename(columns=ren) for x in (P, Q, F))
    P, Q, F = (x.loc[:, ~x.columns.duplicated()] for x in (P, Q, F))
    ohl = {"O": {}, "H": {}, "L": {}}
    for sym, c in ren.items():
        p = Path(ohlcv) / f"{sym}.parquet"
        if p.exists():
            k = pd.read_parquet(p)
            ohl["O"][c], ohl["H"][c], ohl["L"][c] = k["open"], k["high"], k["low"]
    frames = {n: (pd.DataFrame(v).reindex(index=P.index, columns=P.columns) if v else pd.DataFrame(index=P.index, columns=P.columns, dtype=float))
              for n, v in ohl.items()}
    for n in frames:
        frames[n] = frames[n].fillna(P)
    return {"P": P, "V": Q, "F": F, **frames, "BF": F}


def load_band_bars(roots: Sequence[Path] = (Path("data/lab/test"), Path("data/lab/fresh2020"))) -> Dict[str, pd.DataFrame]:
    """Binance 1h bars of the bayes_band coins for 2020-23 (cluster 231's test coins and cluster 232's fresh ones)."""
    from .fund import estate_shadow as es
    from .strat_lab import load
    bars: Dict[str, List[pd.DataFrame]] = {}
    for r in roots:
        if not Path(r).exists():
            continue
        for sym, b in load(Path(r)).items():
            c = _name(sym)
            if c in es.LAB_COINS:
                bars.setdefault(c, []).append(b)
    out = {}
    for c, parts in bars.items():
        b = pd.concat(parts).sort_index()
        if b.index.tz is not None:
            b.index = b.index.tz_convert(None)
        out[c] = b[~b.index.duplicated(keep="last")]
    return out


def cap_holdout_open() -> bool:
    from . import cap_study as cs
    return cs.OPENED.exists() and "cap_study" in cs.OPENED.read_text(encoding="utf-8").split()


def replay_runner(prep: dict, spec: BookSpec, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """cap_study.simulate with this runner's multiplier and limits: the live code path (hl_shadow.core_targets, net_caps, stack_targets,
    review), one decision a day, no weekend fade."""
    from . import cap_study as cs
    return cs.simulate(prep, None, start, end, mult=spec.mult, limits=spec.limits)


def carry_record(delay: int = 0, live_form: bool = False) -> pd.Series:
    """binance_carry as recorded (hl_search3.binance_carry_record), with the weights shifted `delay` days (-1 reads a day ahead: a bug probe).
    The registered record reads the same day's funding, which the live book cannot see. live_form=True builds the signal as live does
    (cap_study.carry_signal: known one day late, before the Monday is sampled), so the table can show the book that trades (audit S04)."""
    from .hl_edge import binance_funding, xs_book
    from .hl_search3 import CORE_END, extended_panel
    from .portfolio import vol_target
    D = extended_panel(CORE_END)
    cols = list(D["P"].columns)
    fund = binance_funding(cols, D["P"].index)
    if live_form:
        from .cap_study import carry_signal
        sig = carry_signal(fund).reindex(columns=cols)
    else:
        sig = -fund.rolling(7, min_periods=5).sum().reindex(columns=cols)
    return vol_target(xs_book(sig, "weekly", D, delay=delay)[0], 0.10, 365)


def carry_long_record(panel: Dict[str, pd.DataFrame]) -> pd.Series:
    """The same rule on Binance's own list and prices, back to 2020 where the archive reaches (HL_EDGE section 23's table did this from 2022)."""
    from .hl_edge import xs_book
    from .portfolio import vol_target
    sig = -panel["F"].rolling(7, min_periods=5).sum()
    return vol_target(xs_book(sig, "weekly", {"P": panel["P"], "V": panel["V"], "F": panel["F"]})[0], 0.10, 365)


def carry_variants(live_form: bool = False) -> pd.DataFrame:
    """The cross-sectional family binance_carry was chosen from on this venue (clusters 38, 41 and 51), each through the same book.
    live_form=True reads every signal one day late, as a decision at the day's start can (audit S04)."""
    from .hl_edge import _book, binance_funding, followups, load_native, signals
    d = load_native()
    lag = (lambda s: s.shift(1)) if live_form else (lambda s: s)
    out = {name: _book(lag(s), freq, d)[0] for name, (s, freq) in signals(d).items()}
    for name, (s, freq, top) in followups(d).items():
        out[name] = _book(lag(s), freq, d, top=top)[0]
    out["binance_carry"] = _book(lag(-binance_funding(list(d["P"].columns), d["P"].index).rolling(7, min_periods=5).sum().reindex(columns=d["P"].columns)), "weekly", d)[0]
    return pd.DataFrame(out)


def _band_job(job):
    from . import bayes_v2 as b
    mode, n, tf, period = job
    return job, b.daily(mode, n, tf, period)


def band_variants(workers: int = 8) -> pd.DataFrame:
    """Cluster 230's registered grid (3 modes x 3 lengths x 2 clocks), each on test (2020-23), build (2024-25) and 2026, joined in date order."""
    from concurrent.futures import ProcessPoolExecutor
    from . import bayes_v2 as b
    jobs = [(m, n, tf, p) for m in b.MODES for n in b.LENGTHS for tf in b.CLOCKS for p in ("test", "build", "y2026")]
    with ProcessPoolExecutor(max(1, workers)) as pool:
        res = dict(pool.map(_band_job, jobs))
    cols = {}
    for m in b.MODES:
        for n in b.LENGTHS:
            for tf in b.CLOCKS:
                s = pd.concat([res[(m, n, tf, p)] for p in ("test", "build", "y2026")]).sort_index()
                cols[f"{m}_{n}_{tf}"] = s[~s.index.duplicated(keep="last")]
    return pd.DataFrame(cols)


def band_record(workers: int = 8, variants: Optional[pd.DataFrame] = None) -> pd.Series:
    """bayes_band as registered (band_vt 4h, lengths 30/60/120 blended), 2020-23 then 2024-25 then 2026."""
    if variants is not None and all(f"band_vt_{n}_4h" in variants for n in (30, 60, 120)):
        return variants[[f"band_vt_{n}_4h" for n in (30, 60, 120)]].mean(axis=1)
    from . import bayes_v2 as b
    parts = [pd.concat([b.daily("band_vt", n, "4h", p) for n in (30, 60, 120)], axis=1).fillna(0.0).mean(axis=1) for p in ("test", "build", "y2026")]
    s = pd.concat(parts).sort_index()
    return s[~s.index.duplicated(keep="last")]


def fade_grid(d: dict, min_move: float = 0.01, exit_row: int = 24) -> pd.Series:
    """Cluster 62's rule with its two free numbers open (the move that triggers it, the hour it exits); weekly, on the Monday.
    At (1 %, row 24: Monday 04:00) it is hl_xyz.weekend_fade's research path, which the report checks."""
    from . import hl_xyz as x
    C = d["H4"][[c for c in d["H4"].columns if c.startswith("xyz:")]]
    P, H = d["P"], d["H"]
    med, vol = x.median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
    slip, fee = x.slip_bp(med), x.fee_bp(d["growth"], C.columns, False)
    rows = {}
    for s in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN"):
        ref, info, entry, exit_ = s - 28 * x.HOUR, s + 16 * x.HOUR, s + 16 * x.HOUR, s + exit_row * x.HOUR
        fri = s - pd.Timedelta(days=2)
        if not all(t in C.index for t in (ref, info, entry, exit_)) or fri not in med.index:
            continue
        move = np.log(C.loc[info] / C.loc[ref])
        go = (med.loc[fri].reindex(C.columns).ge(x.MIN_USD) & vol.loc[fri].reindex(C.columns).gt(0) & C.loc[entry].notna()
              & C.loc[exit_].notna() & move.abs().ge(min_move))
        if not go.any():
            continue
        names = go[go].index
        side = -np.sign(move[names])
        wgt = 1 / vol.loc[fri, names]
        wgt = wgt / wgt.sum()
        cost = (fee[names] * 2 + slip.loc[fri, names] * 3) * 1e-4
        fund = x._held_funding(H, entry + 4 * x.HOUR, exit_ + 4 * x.HOUR).reindex(names).fillna(0.0)
        ret = side * (C.loc[exit_, names] / C.loc[entry, names] - 1) - side * fund - cost
        rows[s + pd.Timedelta(days=1)] = float((wgt * ret).sum())
    return pd.Series(rows, dtype=float).sort_index()


def fade_variants(d: dict) -> pd.DataFrame:
    """Cluster 62's 5 x 4 grid, a flat Monday where a variant had no trade (so a stricter trigger is not dropped from the weeks it sat out)."""
    M = pd.DataFrame({f"move{m:g}_row{e}": fade_grid(d, m, e) for m in FADE_MOVES for e in FADE_EXITS})
    if not len(M):
        return M
    return M.reindex(pd.date_range(M.index.min(), M.index.max(), freq="W-MON")).fillna(0.0)


def mondays(daily: pd.Series) -> pd.Series:
    s = daily.dropna()
    return s[s.index.dayofweek == 0]


def forward_records(root: Path = Path(".")) -> Dict[str, pd.Series]:
    """The scored forward records of the parts (no capital): core_turbo_30 and hl_core, bayes_band in the estate shadow, the weekend fade."""
    files = {"core_turbo_30": "state/fund/hl_shadow/core_turbo_30_daily.parquet", "core_turbo_20": "state/fund/hl_shadow/core_turbo_20_daily.parquet",
             "hl_core": "state/fund/hl_shadow/hl_core_daily.parquet", "bayes_band": "state/fund/estate/bayes_band_daily.parquet",
             "weekend_fade": "state/fund/hl_shadow/weekend_fade_daily.parquet"}
    out = {}
    for k, f in files.items():
        p = Path(root) / f
        if p.exists():
            d = pd.read_parquet(p)
            out[k] = (d["net"] if "net" in d else d.iloc[:, 0]).astype(float)
    return out


def fade_real_costs(root: Path = Path(".")) -> Optional[dict]:
    """The weekend fade's measured cost each weekend against the assumed (state/fund/hl_shadow/fade_costs.jsonl, HL_EDGE section 11)."""
    p = Path(root) / "state/fund/hl_shadow/fade_costs.jsonl"
    if not p.exists():
        return None
    rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    return {"weekends": len(rows), "last": rows[-1] if rows else None}


def tape_liquidity(coins: Iterable[str], hours: int = 6, root: Optional[Path] = None) -> Liquidity:
    """Snapshots from the last `hours` of recorded books and the median day volume, for the coins asked; an empty Liquidity without tape."""
    from .hl_capacity import Snapshot, _read
    from .hl_recorder import ROOT
    from .tape_io import hour_paths
    root = Path(root or ROOT)
    files = hour_paths(root, "book")[-hours:] if (root / "book").exists() else []
    wanted = set(coins)
    snaps: Dict[str, list] = {}
    for f in files:
        frames, _ = _read([f], usecols=["time", "coin", "side", "level", "px", "sz"])
        for d in frames:
            d = d[d["coin"].isin(wanted)]
            first = d.groupby(["coin", d["time"] // 300_000])["time"].transform("min")
            d = d[d["time"] == first].sort_values(["coin", "time", "side", "level"])
            for (coin, _), s in d.groupby(["coin", "time"], sort=False):
                bid, ask = s[s["side"] == "B"], s[s["side"] == "A"]
                if len(bid) and len(ask):
                    b, a = list(zip(bid["px"], bid["sz"])), list(zip(ask["px"], ask["sz"]))
                    snaps.setdefault(coin, []).append(Snapshot((b[0][0] + a[0][0]) / 2, b, a))
    adv: Dict[str, float] = {}
    ctx = hour_paths(root, "ctx")[-24:] if (root / "ctx").exists() else []
    if ctx:
        frames, _ = _read(ctx, usecols=["coin", "day_ntl"])
        if frames:
            adv = pd.concat(frames, ignore_index=True).groupby("coin")["day_ntl"].median().dropna().to_dict()
    return Liquidity(snaps, adv)


def carry_decomposition(prep: dict) -> dict:
    """Where the carry sleeve's money comes from on Hyperliquid's panel (cap_study.prepare's weights at their vol scale): funding received
    against price, the long leg against the short, and how far the inverse-vol weights leave it net long or short in dollars."""
    w = prep["w"].mul(prep["scale"].reindex(prep["w"].index).fillna(1.0), axis=0)
    held = w.shift(1).fillna(0.0)
    R = prep["P"].pct_change(fill_method=None).reindex_like(held).fillna(0.0)
    F = prep["F"].reindex_like(held).fillna(0.0)
    on = held.abs().sum(axis=1) > 0
    price, fund = (held * R).sum(axis=1)[on], -(held * F).sum(axis=1)[on]
    longp, shortp = (held.clip(lower=0) * R).sum(axis=1)[on], (held.clip(upper=0) * R).sum(axis=1)[on]
    net = held.sum(axis=1)[on]
    out = {"days": int(on.sum()), "price_annual": round(float(price.mean()) * 365, 4), "funding_annual": round(float(fund.mean()) * 365, 4),
           "price_sharpe": round(sharpe(price, 365), 2), "funding_sharpe": round(sharpe(fund, 365), 2),
           "long_leg_price_annual": round(float(longp.mean()) * 365, 4), "short_leg_price_annual": round(float(shortp.mean()) * 365, 4),
           "net_dollar_mean": round(float(net.mean()), 3), "net_dollar_p95_abs": round(float(net.abs().quantile(0.95)), 3),
           "net_dollar_max_abs": round(float(net.abs().max()), 3)}
    if "BTC" in R.columns:
        out["price_corr_btc"] = round(float(price.corr(R["BTC"][on])), 3)
    return out


# ------------------------------------------------------------------------------------------------ the run
def _try(out: dict, key: str, fn: Callable, *a, **k):
    """A part that fails (a missing data file, most often) is written as its error and the rest runs."""
    try:
        out[key] = fn(*a, **k)
    except Exception as e:                                  # research: report and go on
        out[key] = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
    return out[key]


def stress_part(inputs: dict, liq: Liquidity, panels: Mapping[str, Optional[dict]], preps: Mapping[str, Optional[dict]],
                mainnet_equity: Optional[float] = None) -> dict:
    """Part 1 for both runners: the book now, the synthetic shocks with exchange stops off and on, the windows two ways. mainnet_equity:
    the mainnet book's dollars (books)."""
    out: dict = {"inputs": {"missing": inputs.get("missing"), "fade_sunday": inputs.get("fade_sunday"), "throttle": inputs.get("throttle"),
                            "band_legs": len(inputs.get("band") or {}), "fade_legs": len(inputs.get("fade") or {}), "held_gross": inputs.get("held_gross")}}
    modes = inputs.get("modes") or {}
    for name, spec in books(inputs.get("mainnet_builder"), mainnet_equity).items():
        res: dict = {"spec": {"mult": spec.mult, "max_gross": spec.limits.max_gross, "max_coin": spec.limits.max_coin, "max_dd": spec.max_dd,
                              "max_day": spec.max_day, "equity": spec.equity, "stop_pct": spec.stop_pct, "leg_loss": spec.leg_loss, "fade": spec.fade}}
        book = build_book(spec, inputs, with_fade=True)
        res["book"] = summarize_book(book, spec, modes)
        sc = {}
        for shock in synthetic_shocks(book):
            sc[shock.name] = {"what": shock.what, "exch_off": simulate_shock(book, spec, shock, liq, False, modes),
                              "exch_on": simulate_shock(book, spec, shock, liq, True, modes)}
        res["synthetic"] = sc
        hist = {}
        panel = panels.get("binance")
        for wname, (a, b) in WINDOWS.items():
            row: dict = {}
            shock = window_shock(book, panel["P"], panel["F"], wname, a, b) if panel else None
            if shock is None:
                row["today_weights"] = "not covered by the data on this PC"
            else:
                row["today_weights"] = {**simulate_shock(book, spec, shock, liq, True, modes), "proxied_share_of_gross": proxy_share(book, shock)}
                row["today_weights_exch_off"] = simulate_shock(book, spec, shock, liq, False, modes)
            src = "binance" if pd.Timestamp(b) < pd.Timestamp("2024-02-01") else "hl"
            sim = (preps.get(f"{name}_{src}") if preps.get(f"{name}_{src}") is not None else None)
            rec = window_record(sim, spec, a, b) if isinstance(sim, pd.DataFrame) and len(sim) else None
            row["as_held_then"] = rec if rec else "not covered (no replay of this runner on these dates)"
            hist[wname] = row
        res["history"] = hist
        res["replays"] = {k.split("_", 1)[1]: record_summary(v, spec) for k, v in preps.items() if k.startswith(name + "_") and isinstance(v, pd.DataFrame) and len(v)}
        out[name] = res
    # capacity: a crash flatten of the testnet book and the mainnet pilot book (including $250k and severe reopen depth cut)
    def _cap_table(book_weights: Mapping[str, float], sizes: Sequence[int], stress_cfg: Tuple[float, float]) -> dict:
        cap = {}
        for eq in sizes:
            usd = {c: abs(v) * eq for c, v in book_weights.items()}
            tot = sum(usd.values())
            cost = sum(u * liq.cost_bp(c, u, stress_cfg) for c, u in usd.items()) * 1e-4
            fill = sum(u * liq.fill_share(c, u, stress_cfg, 1) for c, u in usd.items())
            cap[str(eq)] = {"gross_usd": round(tot), "flatten_cost_pct_equity": round(cost / eq, 5), "flatten_cost_bp": round(cost / tot * 1e4, 1) if tot else None,
                            "filled_first_look": round(fill / tot, 3) if tot else None}
        return cap

    try:
        book = build_book(books()["testnet"], inputs, with_fade=False)
        out["capacity_crash_flatten"] = _cap_table(book["weights"], (5_000, 100_000, 1_000_000), STRESS["crash"])
    except Exception as e:                                  # research: report and go on
        out["capacity_crash_flatten"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        pilot_book = build_book(books(inputs.get("mainnet_builder"), mainnet_equity)["mainnet"], inputs, with_fade=False)
        pilot_sizes = (5_000, 100_000, 250_000, 500_000, 1_000_000)
        out["pilot_capacity_crash_flatten"] = {
            "crash": _cap_table(pilot_book["weights"], pilot_sizes, STRESS["crash"]),
            "reopen": _cap_table(pilot_book["weights"], pilot_sizes, STRESS["reopen"]),
        }
    except Exception as e:                                  # research: report and go on
        out["pilot_capacity_crash_flatten"] = {"error": f"{type(e).__name__}: {e}"}
    out["liquidity_source"] = {"tape_coins": len(liq.snaps), "adv_coins": len(liq.adv)}
    return out


def stats_part(rec: Mapping[str, pd.Series], variants: Mapping[str, Optional[pd.DataFrame]], fwd: Mapping[str, pd.Series], probes: Mapping[str, float]) -> dict:
    """Part 2: each record's numbers, PBO on each family, the walk-forward of the three chosen parameters, the forward evidence."""
    out: dict = {"trials": TRIALS, "sr_spreads": list(SR_SDS)}
    comp = {}
    for k, r in rec.items():
        periods = 52 if k.startswith("fade") else 365
        comp[k] = component_stats(r, periods)
    out["components"] = comp
    out["bug_probes"] = dict(probes)
    pbo = {}
    for k, M in variants.items():
        if M is None or isinstance(M, dict):
            pbo[k] = M if isinstance(M, dict) else {"error": "not computed"}
            continue
        periods = 52 if k.startswith("fade") else 365
        pbo[k] = pbo_cscv(M, blocks=8 if periods == 52 else 16, periods=periods)
    out["pbo"] = pbo
    out["walk_forward"] = walk_forward_part(rec)
    out["forward"] = {k: {"days": int(len(v.dropna())), "return": round(float((1 + v.dropna()).prod() - 1), 4), "sharpe": round(sharpe(v.dropna(), 365), 2),
                          "psr_0": round(probabilistic_sharpe(v.dropna()), 3), **({"min_track_years_sr0": min_track_record(v.dropna())} if len(v.dropna()) >= 10 else {})}
                      for k, v in fwd.items()}
    out["selection_luck"] = {"best_of_66_over_11_days": selection_luck(66, 11), "best_of_66_over_15_days": selection_luck(66, 15),
                             "best_of_20_over_11_days": selection_luck(20, 11),
                             "note": "the best annual Sharpe a scoreboard of zero-edge books shows by luck alone (HL_EDGE 109 picked from 66 records over 11 to 15 days)"}
    return out


def walk_forward_part(rec: Mapping[str, pd.Series]) -> dict:
    """The three parameters the owner chose, each on its longest record with the others at their live values, scored with the testnet's limits."""
    out: dict = {}
    spec = books()["testnet"]
    carry = rec.get("carry_hl")
    band = rec.get("band")
    fade = rec.get("fade")
    for suffix, cr in (("", carry), ("_live_form", rec.get("carry_hl_live_form"))):
        if cr is not None and len(cr.dropna()) > 200:
            base = pd.DataFrame({"carry": cr.dropna()})
            for label, sp in (("carry_mult_testnet_stops", spec), ("carry_mult_mainnet_stops", books()["mainnet"])):
                mk = lambda v, sp=sp: (lambda b: governed({"carry": b["carry"]}, {"carry": 1.0}, "carry", v, sp.max_dd, sp.max_day))
                out[label + suffix] = walk_forward(base, mk, MULTS, sp.mult)
    long_ = rec.get("carry_binance_long")
    if long_ is not None and len(long_.dropna()) > 400:                # the same rule on Binance's list, which holds 2022
        base = pd.DataFrame({"carry": long_.dropna()})
        mk = lambda v: (lambda b: governed({"carry": b["carry"]}, {"carry": 1.0}, "carry", v, spec.max_dd, spec.max_day))
        out["carry_mult_binance_long_testnet_stops"] = walk_forward(base, mk, MULTS, spec.mult, folds=8)
    if carry is not None and band is not None:
        base = pd.concat({"carry": carry, "band": band}, axis=1).dropna()
        if len(base) > 200:
            mk = lambda v: (lambda b: governed({"carry": b["carry"], "band": b["band"]}, {"carry": 1.0, "band": v}, "carry", spec.mult, spec.max_dd, spec.max_day))
            out["band_weight"] = walk_forward(base, mk, BAND_WEIGHTS, se.CORE_BAND_WEIGHT)
    if carry is not None and band is not None and fade is not None:
        f = fade.reindex(carry.index).fillna(0.0)
        base = pd.concat({"carry": carry, "band": band, "fade": f}, axis=1).dropna()
        base = base[base.index >= fade.index.min()]
        if len(base) > 120:
            mk = lambda v: (lambda b: governed({"carry": b["carry"], "band": b["band"], "fade": b["fade"]},
                                               {"carry": 1.0, "band": se.CORE_BAND_WEIGHT, "fade": v}, "carry", spec.mult, spec.max_dd, spec.max_day))
            out["fade_size"] = walk_forward(base, mk, FADE_SIZES, FADE_GROSS, folds=4)
    return out


def gather(quick: bool = False, workers: int = 8, root: Path = Path(".")) -> dict:
    """Everything from the PC's files, each piece on its own so one missing source does not stop the rest."""
    g: dict = {"errors": {}}

    def get(key, fn, *a, **k):
        try:
            g[key] = fn(*a, **k)
        except Exception as e:                              # research: name the missing piece and go on
            g[key] = None
            g["errors"][key] = f"{type(e).__name__}: {str(e)[:300]}"
        return g[key]
    get("inputs", book_inputs, root)
    from . import cap_study as cs
    get("hl_data", cs.load_history)
    get("binance_panel", load_binance_panel)
    if not quick:
        get("band_bars_2020", load_band_bars)
    preps = {}
    if g.get("hl_data") is not None:
        p = get("hl_prep", cs.prepare, g["hl_data"])
        if p is not None:
            mend = cs.END if cap_holdout_open() else cs.DEV_END
            preps["testnet_hl"] = get("sim_testnet_hl", replay_runner, p, books()["testnet"], cs.START, cs.END)
            preps["mainnet_hl"] = get("sim_mainnet_hl", replay_runner, p, books()["mainnet"], cs.START, mend)
    if not quick and g.get("binance_panel") is not None and g.get("band_bars_2020"):
        bp = g["binance_panel"]
        data = {**{k: v[v.index <= pd.Timestamp("2023-12-31")] for k, v in bp.items()}, "bars": g["band_bars_2020"]}
        p = get("bn_prep", cs.prepare, data)
        if p is not None:
            a, b = pd.Timestamp("2020-02-15"), pd.Timestamp("2023-12-31")
            preps["testnet_binance"] = get("sim_testnet_bn", replay_runner, p, books()["testnet"], a, b)
            preps["mainnet_binance"] = get("sim_mainnet_bn", replay_runner, p, books()["mainnet"], a, b)
    g["preps"] = {k: v for k, v in preps.items() if v is not None}
    if g.get("hl_prep") is not None:
        get("carry_decomposition", carry_decomposition, g["hl_prep"])
    rec: Dict[str, pd.Series] = {}
    c = get("carry_hl", carry_record)
    if c is not None:
        rec["carry_hl"] = c
    cv = get("carry_hl_live_form", carry_record, 0, True)
    if cv is not None:
        rec["carry_hl_live_form"] = cv
    if g.get("binance_panel") is not None:
        cl = get("carry_binance", carry_long_record, g["binance_panel"])
        if cl is not None:
            rec["carry_binance_long"] = cl
    bv = None if quick else get("band_variants", band_variants, workers)
    b = get("band", band_record, workers, bv)
    if b is not None:
        rec["band"] = b
    from . import hl_xyz as x
    d = get("xyz", x.load)
    if d is not None:
        f = get("fade_daily", lambda: x.weekend_fade(d)[0])
        if f is not None:
            rec["fade"] = mondays(f)
    for k in ("testnet_hl", "mainnet_hl"):
        if isinstance(preps.get(k), pd.DataFrame):
            rec[f"stack_core_{k.split('_')[0]}"] = preps[k]["ret"]
    g["records"] = rec
    g["variants"] = {"carry_family": get("carry_variants", carry_variants),
                     "carry_family_live_form": get("carry_variants_live_form", carry_variants, True), "band_grid_230": bv,
                     "fade_grid": get("fade_variants", fade_variants, d) if d is not None else None}
    probes: Dict[str, float] = {}
    for dl in (-1, 1, 2):
        r = get(f"carry_delay_{dl}", carry_record, dl)
        if r is not None:
            probes[f"carry_sharpe_delay_{dl:+d}d"] = round(sharpe(r.dropna(), 365), 3)
    if c is not None:
        probes["carry_sharpe_on_time"] = round(sharpe(c.dropna(), 365), 3)
    if cv is not None:
        probes["carry_sharpe_live_form"] = round(sharpe(cv.dropna(), 365), 3)
    if d is not None:
        for label, kw in (("fade_stale_signal", {"stale_info": True}), ("fade_double_cost", {"cost_mult": 2.0}), ("fade_standard_fee", {"standard_fee": True})):
            r = get(label, lambda kw=kw: x.weekend_fade(d, **kw)[0])
            if r is not None:
                probes[f"{label}_sharpe_weekly"] = round(sharpe(mondays(r), 52), 3)
        if rec.get("fade") is not None:
            probes["fade_sharpe_weekly"] = round(sharpe(rec["fade"], 52), 3)
            base = g["variants"].get("fade_grid")
            if isinstance(base, pd.DataFrame) and "move0.01_row24" in base:
                j = pd.concat([base["move0.01_row24"], rec["fade"]], axis=1).dropna()
                probes["fade_grid_reproduces_corr"] = round(float(j.corr().iloc[0, 1]), 4) if len(j) > 3 else float("nan")
    g["probes"] = probes
    g["forward"] = get("forward", forward_records, root) or {}
    g["fade_costs"] = get("fade_costs", fade_real_costs, root)
    coins = set((g["inputs"] or {}).get("band") or {}) | set(((g["inputs"] or {}).get("targets") or {}).get("binance_sleeve_perps", {}))
    g["liquidity"] = get("liquidity", tape_liquidity, coins) or Liquidity()
    return g


def run(quick: bool = False, workers: int = 8, now: Optional[pd.Timestamp] = None, out_dir: Path = REPORTS,
        gathered: Optional[dict] = None, mainnet_equity: Optional[float] = None) -> dict:
    """mainnet_equity: the mainnet book's dollars; None is the cap the owner would arm (mainnet_size). Read once, before the data, so a
    bad figure stops the run at once and every part tests the same book."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    size = mainnet_size(mainnet_equity)
    print(f"mainnet book tested at ${size['usd']:,.0f} ({size['source']})", flush=True)
    g = gathered if gathered is not None else gather(quick, workers)
    res: dict = {"study": "stress_committee", "ran": now.isoformat(timespec="seconds"), "runner": "stack_core", "quick": quick,
                 "mainnet_equity": size, "cap_study_holdout_open": _safe(cap_holdout_open), "data_errors": g.get("errors", {})}
    if g.get("inputs") and g["inputs"].get("targets"):
        panels = {"binance": g.get("binance_panel")}
        _try(res, "stress", stress_part, g["inputs"], g.get("liquidity") or Liquidity(), panels, g.get("preps") or {}, size["usd"])
    else:
        res["stress"] = {"error": "no carry targets on this PC (state/fund/hl_shadow/hl_core_targets.json): the book cannot be sized"}
    _try(res, "stats", stats_part, g.get("records") or {}, g.get("variants") or {}, g.get("forward") or {}, g.get("probes") or {})
    res["fade_costs"] = g.get("fade_costs")
    res["carry_decomposition"] = g.get("carry_decomposition")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"stress_committee_{now.strftime('%Y%m%dT%H%M%SZ')}"
    (out_dir / f"{stem}.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    (out_dir / f"{stem}.md").write_text(markdown(res), encoding="utf-8")
    res["written"] = [str(out_dir / f"{stem}.json"), str(out_dir / f"{stem}.md")]
    print(f"written {res['written'][0]} and {res['written'][1]}", flush=True)
    return res


def _safe(fn: Callable) -> Optional[bool]:
    try:
        return bool(fn())
    except Exception:                                      # research: unknown is not open
        return None


# ------------------------------------------------------------------------------------------------ the report
def _pct(v, nd: int = 1) -> str:
    return "-" if v is None or (isinstance(v, float) and not math.isfinite(v)) else f"{v * 100:.{nd}f} %"


def _cell(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.3g}"
    return str(v)


def markdown(res: dict) -> str:
    L = [f"# Risk committee replay of `stack_core` ({res['ran']} UTC)", "",
         "Research only (apex/stress_committee.py). Losses are shares of the account; positive is a loss. Nothing here changed a live file.", ""]
    size = res.get("mainnet_equity")
    if isinstance(size, dict) and size.get("usd") is not None:
        L += [f"Mainnet book tested at **${float(size['usd']):,.0f}** ({size.get('source')}"
              + ("; ABOVE HARD_CAP_USD, which the app cannot arm" if size.get("above_hard_cap") else "")
              + f"). HARD_CAP_USD ${float(size['hard_cap_usd']):,.0f}, fresh-install default ${float(size['default_cap_usd']):,.0f}. "
              "Slippage and how much of a flatten fills each look grow with this size: rerun with --mainnet-equity for another cap.", ""]
    if res.get("data_errors"):
        L += ["Missing or failed sources: " + "; ".join(f"{k}: {v}" for k, v in res["data_errors"].items()), ""]
    s = res.get("stress") or {}
    if "error" in s:
        L += [f"Stress: {s['error']}", ""]
    for name in ("testnet", "mainnet"):
        r = s.get(name)
        if not isinstance(r, dict):
            continue
        b, sp = r["book"], r["spec"]
        L += [f"## {name} (${float(sp['equity']):,.0f} book): carry x{b['carry_mult']}, {sp['max_gross']}x gross, {sp['max_coin']:.0%} a coin, flat at {sp['max_dd']:.0%} / {sp['max_day']:.0%} a day", "",
              f"Book now: {b['legs']} legs, gross {b['gross']}, net {b['net']} (majors {b['net_majors']}, alts {b['net_alts']}, builder {b['net_builder']}), "
              f"parts gross {b['parts_gross']}, at the coin cap {b['at_coin_cap']}, maintenance margin {b['maintenance_margin']}. An alt-only move of "
              f"{_pct(b['alt_move_to_liquidation'])} or a market move of {_pct(b['market_move_to_liquidation'])} empties it. Every long stop firing costs "
              f"{_pct(b['loss_if_every_long_stop_fires'], 2)}, every short {_pct(b['loss_if_every_short_stop_fires'], 2)}. Fade: {b['fade_source']}.", "",
              "| shock | exch stops | loss | worst | PC stop | exch stops fired / unfilled | funding stops | iso lost | ADL | liquidated | slippage | left unclosed |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for k, v in r["synthetic"].items():
            for side in ("exch_off", "exch_on"):
                x = v[side]
                ps = x["pc_stop"]["why"] if x["pc_stop"] else "-"
                L.append(f"| {k} | {side[5:]} | {_pct(x['loss'])} | {_pct(x['worst'])} | {ps} | {x['exch_stops']} / {x['stops_unfilled']} | {x['funding_stops']} | "
                         f"{x['iso_liquidated']} | {x['adl_closed']} | {'step ' + str(x['account_liquidated']) if x['account_liquidated'] is not None else '-'} | "
                         f"{_pct(x['slippage_pct'], 2)} (${x['slippage_usd']}) | {_cell(x['flatten_left'])} |")
        L += ["", "| window | today's weights: loss | worst | PC stop | exch stops | proxied | as held then: return | max DD | worst day | PC stop | by-weight stops |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
        for k, v in r["history"].items():
            t, h = v["today_weights"], v["as_held_then"]
            tw = (f"{_pct(t['loss'])} | {_pct(t['worst'])} | {t['pc_stop']['why'] if t['pc_stop'] else '-'} | {t['exch_stops']} | {_pct(t['proxied_share_of_gross'], 0)}"
                  if isinstance(t, dict) else f"{t} | | | | ")
            hh = (f"{_pct(h['return'])} | {_pct(h['max_dd'])} | {_pct(h['worst_day'])} | {h['pc_stop'] or '-'} | {h['exch_stop_by_weight']}"
                  if isinstance(h, dict) else f"{h} | | | | ")
            L.append(f"| {k} | {tw} | {hh} |")
        if r.get("replays"):
            L += ["", "Whole replays (one decision a day, no fade): " + "; ".join(
                f"{k}: {v['from']}..{v['to']} {_pct(v['annual'])} a year, Sharpe {v['sharpe']}, max DD {_pct(v['max_dd'])}, worst day {_pct(v['worst_day'])}, "
                f"{v['day_stop_days']} day-stop days, first PC stop {v['first_pc_stop'] or 'none'}, flat-after-stop total {_pct(v['with_stops_flat_after'])}"
                for k, v in r["replays"].items())]
        L.append("")
    if s.get("capacity_crash_flatten"):
        L += ["Crash flatten of the testnet book (spread x3, depth / 5): " + json.dumps(s["capacity_crash_flatten"]), ""]
    if s.get("pilot_capacity_crash_flatten"):
        L += ["Crash flatten of the mainnet pilot book (spread x3 / depth 5 and reopen x5 / depth 10): " + json.dumps(s["pilot_capacity_crash_flatten"]), ""]
    if isinstance(res.get("carry_decomposition"), dict):
        L += ["Carry sleeve, where the money comes from (Hyperliquid panel, 10 % vol): " + json.dumps(res["carry_decomposition"]), ""]
    t = res.get("stats") or {}
    if "error" in t:
        L += [f"Statistics: {t['error']}", ""]
    if t.get("components"):
        L += [f"## Statistics (DSR at {t['trials']} trials; spreads {t['sr_spreads']})", "",
              "| record | from | to | Sharpe | DSR 0.45 | DSR 0.91 | DSR 1.38 | bar Sharpe 0.91 | min years SR>0 | min years > bar | Lo Sharpe | skew | ex kurt | ES97.5 | ES/normal | CUSUM p | sup-F (date) |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for k, c in t["components"].items():
            if "error" in c:
                L.append(f"| {k} | {c['error']} |")
                continue
            tl, cu, sf = c.get("tails") or {}, c.get("cusum") or {}, c.get("sup_f") or {}
            L.append(f"| {k} | {c['from']} | {c['to']} | {c['sharpe']} | {c['dsr_sd0.45']} | {c['dsr_sd0.91']} | {c['dsr_sd1.38']} | {c['bar_sharpe_sd0.91']} | "
                     f"{_cell(c['min_track_years_sr0'])} | {_cell(c['min_track_years_bar'])} | {_cell((c.get('lo') or {}).get('sharpe_lo'))} | {_cell(tl.get('skew'))} | "
                     f"{_cell(tl.get('excess_kurtosis'))} | {_pct(tl.get('es_97_5'), 2)} | {_cell(tl.get('es_ratio'))} | {_cell(cu.get('p'))} | "
                     f"{_cell(sf.get('stat'))} ({sf.get('date', '-')}, {sf.get('sharpe_before', '-')} then {sf.get('sharpe_after', '-')}) |")
        if "carry_hl_live_form" in t["components"]:
            L += ["", "carry_hl is the registered record (same-day signal); carry_hl_live_form is the live form (the signal one day late, as "
                  "the live book trades it). The same holds for carry_family and carry_family_live_form, and for the *_live_form walk-forward rows."]
        L += ["", "By year: " + "; ".join(f"{k}: " + ", ".join(f"{y} {v['sharpe']}" for y, v in (c.get("by_year") or {}).items())
                                         for k, c in t["components"].items() if "by_year" in c), "",
              "Rolling Sharpe: " + "; ".join(f"{k}: min {c['rolling'].get('min')} ({c['rolling'].get('min_at')}), median {c['rolling'].get('median')}, "
                                             f"below 0 {_pct(c['rolling'].get('share_below_0'), 0)}" for k, c in t["components"].items() if c.get("rolling")), ""]
    if t.get("bug_probes"):
        L += ["Bug probes: " + ", ".join(f"{k} {v}" for k, v in t["bug_probes"].items()), ""]
    if t.get("pbo"):
        L += ["| family | variants | periods | PBO | P(OOS loss) | median OOS Sharpe of IS best | slope OOS on IS | best on all dates |", "|---|---|---|---|---|---|---|---|"]
        for k, p in t["pbo"].items():
            if not isinstance(p, dict) or "error" in p:
                L.append(f"| {k} | {(p or {}).get('error', 'not computed') if isinstance(p, dict) else p} |")
                continue
            L.append(f"| {k} | {p['variants']} | {p['periods']} | {p['pbo']} | {p['p_oos_loss']} | {p['median_oos_sharpe_of_is_best']} | {p['slope_oos_on_is']} | {p['full_sample_best']} |")
        L.append("")
    if t.get("walk_forward"):
        L += ["| parameter | split | live value picked | OOS log growth: picked / live / cautious | IS pick was OOS best |", "|---|---|---|---|---|"]
        for k, v in t["walk_forward"].items():
            for split, w in v.items():
                L.append(f"| {k} | {split} | {_pct(w['live_picked_share'], 0)} | {w['oos_growth_picked']} / {w['oos_growth_live']} / {w['oos_growth_cautious']} | "
                         f"{_pct(w['is_oos_rank_agree'], 0)} |")
        L.append("")
    if t.get("forward"):
        L += ["Forward records: " + "; ".join(f"{k} {v['days']} days {_pct(v['return'])}, Sharpe {v['sharpe']}, PSR {v['psr_0']}" for k, v in t["forward"].items()), ""]
    if t.get("selection_luck"):
        sl = t["selection_luck"]
        L += [f"Selection luck: the best of 66 zero-edge books shows an annual Sharpe of about {sl['best_of_66_over_11_days']} over 11 days "
              f"({sl['best_of_66_over_15_days']} over 15).", ""]
    return "\n".join(L) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--quick", action="store_true", help="skip the 2020-23 replays and cluster 230's 54 rebuilds")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--mainnet-equity", type=float, default=None, metavar="USD",
                    help="the mainnet book's dollars for slippage and flatten fills (default: cap_usd in state/mainnet/config.json, "
                         f"${mn.DEFAULT_CAP_USD:,.0f} without one)")
    a = ap.parse_args(argv)
    try:
        mainnet_size(a.mainnet_equity)                      # a bad figure is a usage error before any data is read
    except ValueError as e:
        ap.error(str(e))
    run(quick=a.quick, workers=a.workers, mainnet_equity=a.mainnet_equity)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
