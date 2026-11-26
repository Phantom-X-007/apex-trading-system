"""Parameters of the stop-and-reverse rule, the registered grid, and per-instrument scaling (docs/pending/gold_sar_scalper.md).

Units: every distance is in the instrument's price units (USD an ounce for gold; 1 point = 0.01 on a 2-digit XAUUSD feed). Sizes are in the instrument's
base units (ounces for gold: 0.1 lot = 10 oz, so $1.00 of gold is $10 of P&L).

The engine reads a flat float64 vector (numba-friendly); `SARParams.vector()` builds it and the I_* constants name its slots.
"""
from __future__ import annotations

import itertools
from dataclasses import asdict, dataclass, field, replace
from typing import Dict, List

import numpy as np

# slots of the parameter vector the kernel reads
(I_INIT, I_TRAIL, I_GAP, I_TSTART, I_TSTEP, I_REVSL, I_MAXSPR, I_MODE, I_BAR_MS, I_SESSION, I_SESS_A, I_SESS_B, I_FIRST, I_REARM, I_REVERSE,
 I_MAXMODS, I_LAT_MS, I_STOPS, I_FREEZE, I_QTY, I_FEE_BP, I_FEE_UNIT, I_FEE_MULT, I_TICK, I_SLIP_A, I_SLIP_N0, I_SLIP_CAP, I_XTICKS, I_XHALF,
 I_MAXFLIPS, I_DAYLOSS, I_DAYLOCK, I_SEED, I_DOUBLE, I_FILL_LAT) = range(35)
N_PARAMS = 35

TRAIL_MODES = {"tick": 0, "bar_close": 1}
SESSIONS = {"all": 0, "london_ny": 1}
FIRST_ENTRY = {"both_stops": 0, "market_last_close": 1, "market_random": 2}
# both stops triggered by one tick (a spread wider than the two stops apart): hedging accounts fill both and the EA closes the leg with the
# smaller overshoot at market on the same tick; one-way (netting) venues fill both and end flat; "ignore" fills only one (not realistic)
DOUBLE_FILL = {"ignore": 0, "hedging": 1, "netting": 2}

# distances scaled by k for non-gold instruments (registration, "Scaling to other instruments")
SCALED = ("init_stop", "trail_dist", "rev_gap", "trail_start", "trail_step", "rev_sl", "max_spread", "stops_level", "freeze_level")


@dataclass(frozen=True)
class SARParams:
    """One setting of the rule. Defaults are the brief's best reading of the video (section 2)."""
    init_stop: float = 0.30          # entry fill to initial SL
    trail_dist: float = 0.30         # SL distance behind the best price once trailing
    rev_gap: float = 0.00            # SL to the opposite stop's entry
    trail_start: float = 0.30        # profit (price) before trailing starts
    trail_step: float = 0.05         # minimum SL improvement before a modify is sent
    rev_sl: float = 0.30             # the resting stop's own attached SL, from its entry price (= init_stop in every registered run)
    max_spread: float = 0.25         # no new first entry while the spread is wider
    trail_mode: str = "tick"         # tick | bar_close
    bar_minutes: int = 5             # M5
    sessions: str = "all"            # all | london_ny
    session_start_min: int = 7 * 60  # london_ny: 07:00-20:00 UTC, Monday to Friday
    session_end_min: int = 20 * 60
    first_entry: str = "both_stops"  # both_stops | market_last_close | market_random (control C1)
    rearm_after_stopout: bool = True
    reverse: bool = True             # False is control C2 (stop out, then wait)
    max_mods_per_sec: int = 2        # per order (the EA's throttle); 0 = off
    latency_ms: int = 0              # modification and placement latency
    stops_level: float = 0.0         # SYMBOL_TRADE_STOPS_LEVEL in price
    freeze_level: float = 0.0        # SYMBOL_TRADE_FREEZE_LEVEL in price
    qty: float = 10.0                # 0.1 lot of gold
    max_flips_per_hour: int = 0      # 0 = off
    daily_loss_cap_usd: float = 0.0  # 0 = off
    daily_profit_lock_usd: float = 0.0
    seed: int = 20261126
    double_fill: str = "netting"     # netting (exchanges, one-way mode) | hedging (MT5 hedging account) | ignore
    fill_latency_ms: int = 0         # a triggered stop fills at the first tick >= trigger + this (0 = the triggering tick: registered, tester rule)

    def scaled(self, k: float, tick: float) -> "SARParams":
        """Every price distance times k, rounded to the tick (non-gold instruments)."""
        ch = {}
        for name in SCALED:
            v = getattr(self, name) * k
            ch[name] = float(np.round(v / tick) * tick) if v else 0.0
            # a distance the rule needs cannot be smaller than the venue's tick: floor at one tick (reported per cell)
            if name in ("init_stop", "trail_dist", "trail_step", "rev_sl", "max_spread") and v and ch[name] < tick:
                ch[name] = float(tick)
        return replace(self, **ch)

    def vector(self, cost: "object", fill: "object") -> np.ndarray:
        """The kernel's float64 vector. `cost` is a costs.VenueCost, `fill` a fills.FillModel."""
        v = np.zeros(N_PARAMS)
        v[I_INIT], v[I_TRAIL], v[I_GAP], v[I_TSTART], v[I_TSTEP] = self.init_stop, self.trail_dist, self.rev_gap, self.trail_start, self.trail_step
        v[I_REVSL], v[I_MAXSPR] = self.rev_sl, self.max_spread
        v[I_MODE] = TRAIL_MODES[self.trail_mode]
        v[I_BAR_MS] = self.bar_minutes * 60_000
        v[I_SESSION] = SESSIONS[self.sessions]
        v[I_SESS_A], v[I_SESS_B] = self.session_start_min, self.session_end_min
        v[I_FIRST] = FIRST_ENTRY[self.first_entry]
        v[I_REARM], v[I_REVERSE] = float(self.rearm_after_stopout), float(self.reverse)
        v[I_MAXMODS], v[I_LAT_MS] = self.max_mods_per_sec, self.latency_ms
        v[I_STOPS], v[I_FREEZE] = self.stops_level, self.freeze_level
        v[I_QTY] = self.qty
        v[I_FEE_BP], v[I_FEE_UNIT], v[I_FEE_MULT] = cost.taker_bp, cost.per_unit_side, cost.fee_mult
        v[I_TICK] = fill.tick
        v[I_SLIP_A], v[I_SLIP_N0], v[I_SLIP_CAP] = fill.slip_per_update, fill.free_updates, fill.cap_ticks
        v[I_XTICKS], v[I_XHALF] = fill.extra_stop_ticks, fill.extra_half_spread
        v[I_MAXFLIPS], v[I_DAYLOSS], v[I_DAYLOCK] = self.max_flips_per_hour, self.daily_loss_cap_usd, self.daily_profit_lock_usd
        v[I_SEED] = self.seed
        v[I_DOUBLE] = DOUBLE_FILL[self.double_fill]
        v[I_FILL_LAT] = self.fill_latency_ms
        return v

    def as_dict(self) -> Dict:
        return asdict(self)


# the registered grid (216 points a cell): init_stop x trail_dist x rev_gap x trail_start x trail_mode x sessions
GRID_AXES: Dict[str, List] = {
    "init_stop": [0.20, 0.30, 0.50],
    "trail_dist": [0.20, 0.30, 0.50],
    "rev_gap": [0.0, 0.10, 0.20],
    "trail_start": [0.0, 0.30],
    "trail_mode": ["tick", "bar_close"],
    "sessions": ["all", "london_ny"],
}


def grid(base: SARParams = SARParams()) -> List[SARParams]:
    """The 216 registered points in a fixed order (rev_sl follows init_stop)."""
    keys = list(GRID_AXES)
    out = []
    for combo in itertools.product(*(GRID_AXES[k] for k in keys)):
        d = dict(zip(keys, combo))
        d["rev_sl"] = d["init_stop"]
        out.append(replace(base, **d))
    return out


def grid_frame(points: List[SARParams]):
    """Numeric coding of the grid for plateau selection: categoricals 0/1."""
    import pandas as pd
    rows = []
    for p in points:
        rows.append({"init_stop": p.init_stop, "trail_dist": p.trail_dist, "rev_gap": p.rev_gap, "trail_start": p.trail_start,
                     "trail_mode": TRAIL_MODES[p.trail_mode], "sessions": SESSIONS[p.sessions]})
    return pd.DataFrame(rows)


def gold_units(p: SARParams, gold_k: float) -> Dict[str, float]:
    """A scaled setting expressed back in gold dollars (for the report)."""
    return {k: getattr(p, k) / gold_k for k in ("init_stop", "trail_dist", "rev_gap", "trail_start")} if gold_k else {}
