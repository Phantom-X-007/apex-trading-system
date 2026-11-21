"""The simulated clock for the deterministic simulation (apex/sim/__init__.py).

Two clocks run in a simulation, as in life: the venue's (true time, which stamps fills and settles funding) and the PC's (what the loop
reads from time.time and pd.Timestamp.now), which may be skewed against it and may jump. time.monotonic never jumps. time.sleep only
moves the clock forward, and hooks run on every move so the venue's prices, triggers and funding follow it.

install() swaps the clock in with pytest's monkeypatch, including the defaults some functions bound at import time
(stack_exec.state_lock's pause=time.sleep, hl_core_exec.confirmed_halt's pause, charge_settled's clock): a 20-second confirmation wait
is then 20 simulated seconds, never 20 real ones.
"""
from __future__ import annotations

import inspect
import sys
import time as _time
from typing import Callable, List

import pandas as pd

REAL_TIME, REAL_SLEEP, REAL_MONO = _time.time, _time.sleep, _time.monotonic


class SimClock:
    """Venue time t (epoch seconds, UTC) and the PC's view of it, t + skew."""

    def __init__(self, start: pd.Timestamp, skew_s: float = 0.0):
        start = pd.Timestamp(start)
        start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
        self.t = start.timestamp()
        self.mono = 10_000.0
        self.skew = float(skew_s)
        self.hooks: List[Callable[[float], None]] = []        # called with the new venue time after every move
        self.sleep_hooks: List[Callable[[float, float], None]] = []   # called with (from, to) before a sleep moves the clock
        self.slept = 0.0

    # ------------------------------------------------------------------ what the loop reads
    def time(self) -> float:
        return self.t + self.skew

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, s) -> None:
        s = max(0.0, float(s))
        for h in list(self.sleep_hooks):                  # may raise: the end of the run, or a crash scheduled while asleep
            h(self.t, self.t + s)
        self.slept += s
        self.advance(s)

    def now(self, tz=None) -> pd.Timestamp:
        ts = pd.Timestamp(self.time(), unit="s", tz="UTC")
        if tz is None:
            return ts.tz_localize(None)                   # the PC runs on UTC in the simulation
        return ts.tz_convert(tz)

    # ------------------------------------------------------------------ what the simulation does
    def advance(self, s: float) -> None:
        if s <= 0:
            return
        self.t += s
        self.mono += s
        for h in list(self.hooks):
            h(self.t)

    def venue_ms(self) -> int:
        return int(self.t * 1000)

    def ts(self) -> pd.Timestamp:
        """Venue time as a naive UTC timestamp, for the trace."""
        return pd.Timestamp(self.t, unit="s")


def _swap_defaults(fn, swaps: dict, monkeypatch) -> None:
    f = getattr(fn, "__wrapped__", fn)
    f = getattr(f, "__func__", f)
    if not inspect.isfunction(f):
        return
    d = f.__defaults__
    if d and any(any(x is k for k in swaps) for x in d):
        monkeypatch.setattr(f, "__defaults__", tuple(next((v for k, v in swaps.items() if x is k), x) for x in d))
    kd = f.__kwdefaults__
    if kd and any(any(x is k for k in swaps) for x in kd.values()):
        monkeypatch.setattr(f, "__kwdefaults__", {n: next((v for k, v in swaps.items() if x is k), x) for n, x in kd.items()})


def install(monkeypatch, clock: SimClock, prefixes=("apex.",)) -> None:
    """time.time, time.sleep, time.monotonic and pd.Timestamp.now read the simulated clock, and so do the defaults bound to the real
    ones in every loaded module under prefixes."""
    monkeypatch.setattr(_time, "time", clock.time)
    monkeypatch.setattr(_time, "sleep", clock.sleep)
    monkeypatch.setattr(_time, "monotonic", clock.monotonic)
    monkeypatch.setattr(_time, "time_ns", lambda: int(clock.time() * 1e9))          # ccxt's milliseconds() (an action's nonce and expiry)
    monkeypatch.setattr(_time, "monotonic_ns", lambda: int(clock.monotonic() * 1e9))
    monkeypatch.setattr(pd.Timestamp, "now", staticmethod(lambda tz=None: clock.now(tz)))
    swaps = {REAL_TIME: clock.time, REAL_SLEEP: clock.sleep, REAL_MONO: clock.monotonic}
    for name, mod in list(sys.modules.items()):
        if mod is None or not name.startswith(prefixes) or name.startswith("apex.sim"):
            continue
        for obj in list(vars(mod).values()):
            if inspect.isfunction(obj) or hasattr(obj, "__wrapped__"):
                if getattr(obj, "__module__", None) == name:
                    _swap_defaults(obj, swaps, monkeypatch)
            elif inspect.isclass(obj) and getattr(obj, "__module__", None) == name:
                for v in vars(obj).values():
                    _swap_defaults(v, swaps, monkeypatch)


def real_sleep(s: float) -> None:
    """For the harness itself, never for the loop."""
    REAL_SLEEP(s)


def wall() -> float:
    return REAL_MONO()


__all__ = ["SimClock", "install", "wall", "real_sleep"]
