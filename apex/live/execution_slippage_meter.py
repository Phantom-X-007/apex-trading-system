"""P16 testnet-to-mainnet execution slippage meter, with the Rust hot-path bridge seam OFF by default. Advisory and read-only on
execution: it measures fills that already happened and never sends, changes or delays an order.

Sign: basis points of the decision mid, positive when the fill cost us (a BUY above the mid, a SELL below it), negative when it paid.
gap_bp = realised_slip_bp - modelled_slip_bp: positive means the venue filled worse than the model charged (PaperVenue: 2 bp a side).
Exact Decimal under a fixed context, quantised to 1e-6 bp half-even, so no result depends on the caller's context. A fill that is not
sound (side not "BUY"/"SELL", a price, quantity or model that is not a finite Decimal or unpadded decimal string without "_", a float
anywhere, no cloid or venue, a missing timestamp, a fill stamped before its decision) comes back ok=False with its reason and no
numbers. Records persist sealed (seam_store).

Rust bridge, APEX_RUST_HOTPATH_ENABLED (only "1" turns it on): evaluate_hotpath_math runs a caller-supplied native kernel
native(side: int, ref_px: str, fill_px: str) -> str, only when the switch is on AND that very native object's self-parity over
PARITY_CASES (ties, both signs, scientific inputs) gave the Python's exact digits and sign. Otherwise, and on any native error or
unsound answer, the Python runs with backend="python_decimal". This module loads no native code itself."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Context, Decimal, DecimalException, localcontext
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Union

from .seam_store import KEEP, append_sealed, verify_sealed

ENV_FLAG = "APEX_RUST_HOTPATH_ENABLED"
PYTHON, NATIVE = "python_decimal", "rust_native"
SIDES = {"BUY": 1, "SELL": -1}
BP = Decimal(10000)
Q = Decimal("0.000001")
_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN)
PARITY_CASES = ((1, "100", "100.05"), (-1, "100", "99.95"), (1, "100", "99.9"), (-1, "100", "100.1"), (1, "0.000123", "0.000124"),
                (-1, "65432.1", "65431.7"), (1, "3", "3.0000001"), (-1, "1", "1"), (1, "97.13", "97.1300049"),
                # exact ties to an even and an odd 6th digit, both signs (HALF_UP / HALF_DOWN / UP / CEILING / FLOOR, f64, "-0")
                (1, "10000", "10000.0000005"), (1, "10000", "10000.0000015"), (-1, "10000", "10000.0000005"),
                (-1, "10000", "10000.0000015"),
                (1, "3", "3.0000002"), (-1, "3", "3.0000002"),      # non-exact both signs (DOWN / FLOOR / CEILING truncation)
                (1, "0.0000001", "0.00000010005"))                  # str(Decimal("0.0000001")) is "1E-7": scientific input


def _clean(s) -> bool:
    return isinstance(s, str) and bool(s) and s == s.strip()


def _dec(x) -> Optional[Decimal]:
    """A finite Decimal from a Decimal or an exact, unpadded decimal string without "_"; None for a float, int, bool, NaN, Inf,
    padding, "1_000" or junk."""
    if isinstance(x, str) and (not _clean(x) or "_" in x):
        return None
    try:
        d = x if isinstance(x, Decimal) else Decimal(x) if isinstance(x, str) else None
    except DecimalException:
        return None
    return d if d is not None and d.is_finite() else None


def _q(x: Decimal) -> Decimal:
    with localcontext(_CTX):
        r = x.quantize(Q)
    return r if r else abs(r)                        # never "-0.000000"


def slip_bp_python(side: int, ref_px: Decimal, fill_px: Decimal) -> Decimal:
    """Signed slippage of fill_px against ref_px in bp, positive = cost; exact Decimal, 1e-6 bp half-even."""
    with localcontext(_CTX):
        return _q(side * (fill_px - ref_px) * BP / ref_px)


def _native_value(native, side: int, ref_px: Decimal, fill_px: Decimal) -> Optional[Decimal]:
    """The native answer only as an exact str already at the Python's scale and sign ("5.000000"; never "5.00", "-0.000000", a
    float, a Decimal object or subclass, padding or "_")."""
    try:
        raw = native(side, str(ref_px), str(fill_px))
        if type(raw) is not str or not _clean(raw) or "_" in raw:
            return None
        v = Decimal(raw)
        return v if v.is_finite() and v.as_tuple() == _q(v).as_tuple() else None
    except Exception:                                 # foreign code: any failure is the Python's turn
        return None


def _matches(native, side: int, ref: str, fill: str) -> bool:
    v = _native_value(native, side, Decimal(ref), Decimal(fill))
    return v is not None and v.as_tuple() == slip_bp_python(side, Decimal(ref), Decimal(fill)).as_tuple()


@dataclass(frozen=True)
class RustHotpathBridgeConfig:
    """Frozen. The parity verdict is bound to the exact native object it was measured on, so a native swapped in afterwards (even
    through object.__setattr__) runs parity again instead of inheriting the verdict."""
    enabled: bool = False
    native: Optional[Callable[[int, str, str], object]] = None
    _verdict: list = field(default_factory=list, init=False, repr=False, compare=False)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None, native=None) -> "RustHotpathBridgeConfig":
        return cls(enabled=(os.environ if env is None else env).get(ENV_FLAG, "0") == "1", native=native)

    def parity_for(self, enabled, native) -> bool:
        """True only when on and this very native object matched the Python exactly on every PARITY_CASE (once per object)."""
        if enabled is not True or not callable(native):
            return False
        for seen, ok in self._verdict:
            if seen is native:
                return ok
        ok = all(_matches(native, s, a, b) for s, a, b in PARITY_CASES)
        self._verdict[:] = [(native, ok)]
        return ok

    def parity_verified(self) -> bool:
        return self.parity_for(self.enabled, self.native)


@dataclass(frozen=True)
class HotpathResult:
    value: Decimal
    backend: str
    parity_verified: bool
    reason: Optional[str]


def evaluate_hotpath_math(config: Optional[RustHotpathBridgeConfig], side: int, ref_px: Decimal, fill_px: Decimal) -> HotpathResult:
    if type(side) is not int or side not in (1, -1) or not all(isinstance(p, Decimal) and p.is_finite() and p > 0 for p in (ref_px, fill_px)):
        raise ValueError("side must be 1 or -1 and prices finite positive Decimals")
    enabled, native = (False, None) if config is None else (config.enabled, config.native)   # read once: parity and call share them
    if enabled is not True:
        return HotpathResult(slip_bp_python(side, ref_px, fill_px), PYTHON, False, "off")
    if not config.parity_for(enabled, native):
        return HotpathResult(slip_bp_python(side, ref_px, fill_px), PYTHON, False, "parity_failed" if callable(native) else "no_native")
    v = _native_value(native, side, ref_px, fill_px)
    if v is None:
        return HotpathResult(slip_bp_python(side, ref_px, fill_px), PYTHON, True, "native_error")
    return HotpathResult(v, NATIVE, True, None)


def record_fill_slippage(*, symbol: str, side: str, decision_mid, fill_px, qty, modelled_slip_bp, decision_ts_ms: int, fill_ts_ms: int,
                         cloid: Optional[str] = None, venue: str = "testnet",
                         bridge: Optional[RustHotpathBridgeConfig] = None) -> dict:
    head = {"symbol": symbol if isinstance(symbol, str) else None, "cloid": cloid if isinstance(cloid, str) else None}
    mid, px, q, model = _dec(decision_mid), _dec(fill_px), _dec(qty), _dec(modelled_slip_bp)
    reason = ("bad_symbol" if not _clean(symbol)
              else "bad_id" if not _clean(cloid) or not _clean(venue)
              else "bad_side" if not isinstance(side, str) or side not in SIDES
              else "bad_price" if mid is None or mid <= 0 or px is None or px <= 0
              else "bad_qty" if q is None or q <= 0
              else "bad_model" if model is None
              else "missing_timestamp" if any(type(t) is not int or t <= 0 for t in (decision_ts_ms, fill_ts_ms))
              else "fill_before_decision" if fill_ts_ms < decision_ts_ms else None)
    if reason:
        return {"ok": False, "reason": reason, **head}
    try:
        hot = evaluate_hotpath_math(bridge, SIDES[side], mid, px)
        with localcontext(_CTX):
            gap, notional = _q(hot.value - model), q * px
    except DecimalException:
        return {"ok": False, "reason": "decimal_range", **head}
    return {"ok": True, "reason": None, **head, "side": side, "venue": venue, "decision_mid": mid, "fill_px": px, "qty": q,
            "notional_usd": notional, "realised_slip_bp": hot.value, "modelled_slip_bp": model, "gap_bp": gap,
            "decision_ts_ms": decision_ts_ms, "fill_ts_ms": fill_ts_ms, "latency_ms": fill_ts_ms - decision_ts_ms,
            "backend": hot.backend, "parity_verified": hot.parity_verified}


def summarize_slippage_gap(records: Iterable[Mapping]) -> dict:
    """Means over the sound fills. Rejected fills (ok=False) are counted and left out; anything else that is not a sound ok record
    (not a mapping, missing or non-finite numbers, gap != realised - modelled) fails the whole summary closed."""
    rows, rejected = [], 0
    with localcontext(_CTX):
        for r in records:
            if isinstance(r, Mapping) and r.get("ok") is False:
                rejected += 1
                continue
            v = [_dec(r.get(k)) for k in ("realised_slip_bp", "modelled_slip_bp", "gap_bp", "notional_usd")] if (
                isinstance(r, Mapping) and r.get("ok") is True) else [None]
            try:
                sound = None not in v and v[3] > 0 and _q(v[0] - v[1]) == v[2]
            except DecimalException:
                sound = False
            if not sound:
                return {"status": "fail_closed", "reason": "inconsistent_record", "fills": 0, "rejected": rejected}
            rows.append(v)
    if not rows:
        return {"status": "no_data", "reason": None, "fills": 0, "rejected": rejected}
    try:
        with localcontext(_CTX):
            n, notional = Decimal(len(rows)), sum((v[3] for v in rows), Decimal(0))
            return {"status": "ok", "reason": None, "fills": len(rows), "rejected": rejected, "notional_usd": notional,
                    "mean_realised_slip_bp": _q(sum((v[0] for v in rows), Decimal(0)) / n),
                    "mean_modelled_slip_bp": _q(sum((v[1] for v in rows), Decimal(0)) / n),
                    "mean_gap_bp": _q(sum((v[2] for v in rows), Decimal(0)) / n),
                    "notional_weighted_gap_bp": _q(sum((v[2] * v[3] for v in rows), Decimal(0)) / notional),
                    "worst_gap_bp": _q(max(v[2] for v in rows))}
    except DecimalException:                          # overflow or a quantise past the context: no number is better than a wrong one
        return {"status": "fail_closed", "reason": "decimal_range", "fills": 0, "rejected": rejected}


def persist_slippage_record(path: Union[str, Path], record: Mapping, *, keep: int = KEEP) -> dict:
    """Seals one record_fill_slippage result. Raises ValueError for anything else (not a mapping, ok not a bool, a "kind" key)."""
    if not isinstance(record, Mapping) or "kind" in record or type(record.get("ok")) is not bool:
        raise ValueError("record must be a record_fill_slippage result: a mapping with a bool 'ok' and no 'kind' key")
    return append_sealed(path, {**record, "kind": "p16_slippage"}, keep=keep)


def summarize_slippage_file(path: Union[str, Path]) -> dict:
    """The summary of a sealed store, or fail_closed when it does not verify (tampered, malformed, unreadable)."""
    ok, reason, records = verify_sealed(path)
    return summarize_slippage_gap(records) if ok else {"status": "fail_closed", "reason": reason, "fills": 0, "rejected": 0}
