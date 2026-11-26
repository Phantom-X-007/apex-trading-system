"""Shared exact-Decimal Hyperliquid unified-account NAV calculation (read-only).

Why this module lives beside `ledger_recon.py` and uses standard library only:
  - `MainnetVenue.account()` (PR #158) values a unified account running the HYPE spot hedge as
    `spot USDC + sleeve_spot_HYPE * HYPE_mid`, where `sleeve_spot_HYPE = max(0, total_HYPE - outside)`
    and `outside` is the owner's pre-existing HYPE balance recorded in `<book>/hedge.json`.
  - Without a shared reader, `ledger_recon.py` and app readers counted spot USDC alone, causing a false
    reconciliation break by the full HYPE notional as soon as `hedge_share > 0`.
  - Pure stdlib (`decimal`, `json`, `math`, `pathlib`) keeps `tests/test_live_reachability.py` clean.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

ZERO = Decimal("0")
ONE = Decimal("1")
DEFAULT_DOLLAR_COINS: Tuple[str, ...] = ("USDC",)
ALL_DOLLAR_COINS: Tuple[str, ...] = ("USDC", "USDT", "USDH")
HEDGE_COIN = "HYPE"
HEDGE_FILE = "hedge.json"


def to_decimal(value: Any, label: str = "value") -> Decimal:
    """Parse a finite non-boolean numeric value as exact Decimal; fail closed on bool/NaN/Inf/garbage."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid {label}: {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite {label}: {value!r}")
        d = Decimal(str(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"blank {label}")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"unparseable {label}: {value!r}") from exc
    else:
        raise ValueError(f"unsupported {label} type: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"non-finite {label}: {value!r}")
    return d


def load_hedge_outside(hedge_path: Optional[Path]) -> Optional[Decimal]:
    """Read the owner's pre-existing spot HYPE baseline (`outside`) from `hedge.json`.

    Returns `None` when the file is absent (spot sleeve not active), unreadable, or invalid.
    """
    if hedge_path is None:
        return None
    p = Path(hedge_path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or "outside" not in raw:
        return None
    try:
        out = to_decimal(raw["outside"], "hedge.outside")
    except ValueError:
        return None
    if out < ZERO:
        return None
    return out


def spot_dollar_totals(
    spot_balances: Sequence[Mapping[str, Any]],
    dollar_coins: Sequence[str] = DEFAULT_DOLLAR_COINS,
) -> Tuple[Decimal, Decimal]:
    """Return `(total_dollars, hold_dollars)` across the named spot stablecoin balances as exact Decimal."""
    wanted = set(dollar_coins)
    total, hold = ZERO, ZERO
    for row in spot_balances or ():
        if not isinstance(row, Mapping):
            continue
        if row.get("coin") not in wanted:
            continue
        raw_tot = row.get("total")
        if raw_tot not in (None, ""):
            t = to_decimal(raw_tot, f"spot.{row.get('coin')}.total")
            if t < ZERO:
                raise ValueError(f"negative spot total for {row.get('coin')}: {t}")
            total += t
        raw_hold = row.get("hold")
        if raw_hold not in (None, ""):
            h = to_decimal(raw_hold, f"spot.{row.get('coin')}.hold")
            if h < ZERO:
                raise ValueError(f"negative spot hold for {row.get('coin')}: {h}")
            hold += h
    return total, hold


def spot_coin_qty(spot_balances: Sequence[Mapping[str, Any]], coin: str) -> Decimal:
    """Return exact Decimal spot `total` balance for `coin` (ZERO if absent)."""
    qty = ZERO
    for row in spot_balances or ():
        if not isinstance(row, Mapping) or row.get("coin") != coin:
            continue
        raw_tot = row.get("total")
        if raw_tot not in (None, ""):
            q = to_decimal(raw_tot, f"spot.{coin}.total")
            if q < ZERO:
                raise ValueError(f"negative spot balance for {coin}: {q}")
            qty += q
    return qty


def sleeve_spot_qty(
    spot_balances: Sequence[Mapping[str, Any]],
    *,
    hedge_coin: str = HEDGE_COIN,
    hedge_outside: Optional[Decimal] = None,
) -> Decimal:
    """Quantity of `hedge_coin` owned by the spot sleeve (`max(0, total - outside)`), or ZERO when inactive."""
    if hedge_outside is None:
        return ZERO
    out = to_decimal(hedge_outside, "hedge_outside")
    if out < ZERO:
        raise ValueError(f"negative hedge_outside: {out}")
    total = spot_coin_qty(spot_balances, hedge_coin)
    return max(ZERO, total - out)


def unified_nav(
    perp_account_value: Any,
    spot_balances: Sequence[Mapping[str, Any]],
    *,
    mids: Optional[Mapping[str, Any]] = None,
    hedge_coin: str = HEDGE_COIN,
    hedge_outside: Optional[Decimal] = None,
    dollar_coins: Sequence[str] = DEFAULT_DOLLAR_COINS,
    slack_usd: Decimal = ONE,
) -> Tuple[Decimal, Decimal, Decimal]:
    """Compute `(nav_usd, spot_dollars, sleeve_spot_usd)` for a Hyperliquid unified account.

    Enforces `GROUND_TRUTH §1.1`:
      1. In unified mode, perp `accountValue` is collateral drawn from spot dollars, so the two are
         NEVER summed; if `spot_dollars + slack_usd < perp_account_value`, raises `RuntimeError`
         (inconsistent split-moment read).
      2. When `hedge_outside is not None` and `spot_coin_qty(hedge_coin) > hedge_outside`, the sleeve's
         excess spot holding is valued strictly at `mids[hedge_coin]` (raises `RuntimeError` if missing,
         non-finite, or <= 0 — fail closed, never silently $0).
      3. Arbitrary unrelated spot tokens (e.g. testnet faucet tokens or PURR) are never included here.
    """
    perp = to_decimal(perp_account_value, "perp_account_value")
    dollars, _ = spot_dollar_totals(spot_balances, dollar_coins=dollar_coins)
    if dollars + slack_usd < perp:
        raise RuntimeError(
            f"unified account: spot dollars {dollars:.2f} below the perp value {perp:.2f}; "
            "not reading an equity from it"
        )
    qty = sleeve_spot_qty(spot_balances, hedge_coin=hedge_coin, hedge_outside=hedge_outside)
    if qty <= ZERO:
        return dollars, dollars, ZERO
    raw_px = mids.get(hedge_coin) if isinstance(mids, Mapping) else None
    if raw_px in (None, ""):
        raise RuntimeError(f"unified account: missing {hedge_coin} mid price to value sleeve spot holding ({qty})")
    try:
        px = to_decimal(raw_px, f"mid.{hedge_coin}")
    except ValueError as exc:
        raise RuntimeError(f"unified account: invalid {hedge_coin} mid price {raw_px!r}") from exc
    if px <= ZERO:
        raise RuntimeError(f"unified account: non-positive {hedge_coin} mid price {px}")
    hedge_usd = qty * px
    return dollars + hedge_usd, dollars, hedge_usd
