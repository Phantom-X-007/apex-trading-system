"""Pure, deterministic risk-committee and execution guardrails for APEX.

Covers GO_LIVE_CHECKLIST.md B4/B5/B6/B8 and 2026-11-21 audit findings E09, E12, E17, V03, V07, L3, and S10.
Every function here is pure (no disk I/O, no network, no global mutable state) so it can be property-tested
exhaustively and wired cleanly into live runners behind owner switches without side effects.

Mathematical specifications and invariants are stated in each function's docstring.
"""
from __future__ import annotations

import math
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

DEFAULT_EXIT_SLIPPAGE = "0.005"
ESCALATED_EXIT_BANDS: Tuple[Tuple[float, str], ...] = (
    (1800.0, "0.05"),   # >= 30 min with < 50% filled -> 5% IOC band
    (900.0, "0.02"),    # >= 15 min with < 50% filled -> 2% IOC band
)
EXIT_FILL_OK_RATIO = 0.50

MAJORS: AbstractSet[str] = frozenset({"BTC", "ETH"})


def _finite(x: Any) -> Optional[float]:
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ------------------------------------------------------------------------------------------------ B4 / E12: Kill-switch exit band
def kill_switch_exit_slippage(elapsed_s: float, fill_ratio: float, *, enabled: bool = False) -> str:
    """Staged IOC slippage ceiling for kill-switch FLATTEN / tripped-limit closes only (never openings).

    Spec (RISK_COMMITTEE guardrail 5, GO_LIVE_CHECKLIST B4, Audit E12):
      - When `enabled` is False (default, ships OFF): always returns `"0.005"` (0.5%).
      - When `enabled` is True:
          * If `fill_ratio >= 0.50` or `elapsed_s < 900` (15 min): `"0.005"`.
          * If `900 <= elapsed_s < 1800` and `fill_ratio < 0.50`: `"0.02"` (2.0%).
          * If `elapsed_s >= 1800` (30 min) and `fill_ratio < 0.50`: `"0.05"` (5.0% hard cap).
      - Boundary conditions: NaN/inf/negative `elapsed_s` -> `"0.005"`; NaN `fill_ratio` treated as 0.0 (unfilled).
    """
    if not enabled:
        return DEFAULT_EXIT_SLIPPAGE
    el = _finite(elapsed_s)
    if el is None or el < 0:
        return DEFAULT_EXIT_SLIPPAGE
    fr = _finite(fill_ratio)
    fr = 0.0 if fr is None else max(0.0, min(1.0, fr))
    if fr >= EXIT_FILL_OK_RATIO:
        return DEFAULT_EXIT_SLIPPAGE
    for min_s, band in ESCALATED_EXIT_BANDS:
        if el >= min_s:
            return band
    return DEFAULT_EXIT_SLIPPAGE


# ------------------------------------------------------------------------------------------------ B5: Leverage-scaled funding stop
def leverage_scaled_funding_stop(carry_mult: float, *, base_rate_h: float = 0.001, max_daily_equity_drag: float = 0.01) -> float:
    """Hourly adverse funding rate threshold scaled inversely with carry leverage (RISK_COMMITTEE guardrail 3, B5).

    Spec:
      For carry multiplier M = max(carry_mult, 1.0):
        theta_h(M) = min(base_rate_h / M, max_daily_equity_drag / (24 * M))
      Guarantees hourly adverse funding cannot exceed `max_daily_equity_drag` (default 1%/day of equity)
      nor `base_rate_h / M` (default 0.1%/h at 1x). Raises ValueError on non-finite or non-positive inputs.
    """
    m = _finite(carry_mult)
    b = _finite(base_rate_h)
    d = _finite(max_daily_equity_drag)
    if m is None or m <= 0 or b is None or b <= 0 or d is None or d <= 0:
        raise ValueError(f"invalid funding-stop inputs: carry_mult={carry_mult!r}, base_rate_h={base_rate_h!r}, max_daily_equity_drag={max_daily_equity_drag!r}")
    eff = max(m, 1.0)
    return min(b / eff, d / (24.0 * eff))


# ------------------------------------------------------------------------------------------------ B6: Carry net dollar & alt caps
def _cap_subset_net(weights: Dict[str, float], coins: Sequence[str], max_abs_net: float) -> Tuple[bool, float]:
    """Scale ONLY the overweight side of `coins` strictly downward so |sum(w_i)| <= max_abs_net.
    Invariants: never grows any leg, never flips any sign, idempotent."""
    net = sum(weights[c] for c in coins)
    if abs(net) <= max_abs_net + 1e-12:
        return False, 1.0
    if net > 0:
        longs = [c for c in coins if weights[c] > 0]
        sum_l = sum(weights[c] for c in longs)
        sum_s = sum(-weights[c] for c in coins if weights[c] < 0)
        target_l = sum_s + max_abs_net
        scale = max(0.0, min(1.0, target_l / sum_l)) if sum_l > 0 else 0.0
        for c in longs:
            weights[c] *= scale
        return True, scale
    shorts = [c for c in coins if weights[c] < 0]
    sum_s = sum(-weights[c] for c in shorts)
    sum_l = sum(weights[c] for c in coins if weights[c] > 0)
    target_s = sum_l + max_abs_net
    scale = max(0.0, min(1.0, target_s / sum_s)) if sum_s > 0 else 0.0
    for c in shorts:
        weights[c] *= scale
    return True, scale


def enforce_carry_net_caps(
    weights: Mapping[str, float],
    *,
    max_net_dollar: float = 0.25,
    max_net_alts: float = 0.25,
    majors: AbstractSet[str] = MAJORS,
) -> Tuple[Dict[str, float], List[str]]:
    """Enforce net dollar and net altcoin exposure caps directly on carry weights (RISK_COMMITTEE guardrail 2, B6).

    Invariants:
      1. |sum(w_out)| <= max_net_dollar
      2. |sum(w_out[c] for c not in majors)| <= max_net_alts
      3. For every coin c: |w_out[c]| <= |w_in[c]| and sign(w_out[c]) == sign(w_in[c]) (or 0).
      4. Non-finite weights are dropped and noted.
    """
    if _finite(max_net_dollar) is None or max_net_dollar < 0 or _finite(max_net_alts) is None or max_net_alts < 0:
        raise ValueError("net caps must be finite non-negative numbers")
    out: Dict[str, float] = {}
    notes: List[str] = []
    for c, v in weights.items():
        fv = _finite(v)
        if fv is None:
            notes.append(f"dropped non-finite weight on {c}")
            continue
        if fv != 0.0:
            out[str(c)] = fv
    all_coins = list(out.keys())
    major_coins = [c for c in all_coins if c in majors]
    alt_coins = [c for c in all_coins if c not in majors]
    # Exact closed-form 2-step projection (converges in 1 pass to machine epsilon, never grows a leg, never flips a sign):
    # Step 1: cap alt_net within [-max_net_alts, +max_net_alts].
    if alt_coins:
        c1, s1 = _cap_subset_net(out, alt_coins, max_net_alts)
        if c1:
            notes.append(f"net alts capped at {max_net_alts:.2f} (overweight alt side scaled to {s1:.1%})")
    # Step 2: cap total_net within [-max_net_dollar, +max_net_dollar] by shrinking overweight majors first (leaves alt_net untouched),
    # then shrinking overweight alts if needed (which moves alt_net strictly closer to 0, staying inside [-max_net_alts, +max_net_alts]).
    total_net = sum(out.values())
    if abs(total_net) > max_net_dollar + 1e-12:
        sign = 1.0 if total_net > 0 else -1.0
        excess = abs(total_net) - max_net_dollar
        ow_majors = [c for c in major_coins if out[c] * sign > 0]
        sum_ow_maj = sum(abs(out[c]) for c in ow_majors)
        if sum_ow_maj > 0:
            take = min(excess, sum_ow_maj)
            scale_m = max(0.0, 1.0 - take / sum_ow_maj)
            for c in ow_majors:
                out[c] *= scale_m
            excess -= take
            notes.append(f"net dollar capped at {max_net_dollar:.2f} (overweight majors scaled to {scale_m:.1%})")
        if excess > 1e-12:
            ow_alts = [c for c in alt_coins if out[c] * sign > 0]
            sum_ow_alt = sum(abs(out[c]) for c in ow_alts)
            if sum_ow_alt > 0:
                take = min(excess, sum_ow_alt)
                scale_a = max(0.0, 1.0 - take / sum_ow_alt)
                for c in ow_alts:
                    out[c] *= scale_a
                notes.append(f"net dollar capped at {max_net_dollar:.2f} (overweight alts scaled to {scale_a:.1%})")
    out = {c: w for c, w in out.items() if abs(w) > 1e-12}
    return out, notes


# ------------------------------------------------------------------------------------------------ B8: Stepped re-entry under turnover cap
def stepped_reentry_weights(
    current: Mapping[str, float],
    target: Mapping[str, float],
    max_turnover: float,
    *,
    safety_margin: float = 0.95,
) -> Tuple[Dict[str, float], float]:
    """Scale a planned portfolio move so total turnover stays inside `max_turnover * safety_margin` (RISK_COMMITTEE guardrail 8, B8).

    Spec:
      Let T = sum_c |target[c] - current[c]|, cap = max_turnover * safety_margin.
      If T <= cap: alpha = 1.0, w_step = target.
      Else: alpha = cap / T in (0, 1), w_step[c] = current[c] + alpha * (target[c] - current[c]).
      Invariants:
        - Turnover(current -> w_step) <= cap < max_turnover (never triggers cold_start_held).
        - Convex combination preserves dollar-neutrality: sum(w_step) = (1 - alpha)*sum(current) + alpha*sum(target).
    """
    mt = _finite(max_turnover)
    sm = _finite(safety_margin)
    if mt is None or mt <= 0 or sm is None or not (0 < sm <= 1.0):
        raise ValueError(f"invalid turnover parameters: max_turnover={max_turnover!r}, safety_margin={safety_margin!r}")
    cap = mt * sm
    coins = sorted(set(current) | set(target))
    cur = {c: _finite(current.get(c, 0.0)) or 0.0 for c in coins}
    tgt = {c: _finite(target.get(c, 0.0)) or 0.0 for c in coins}
    turnover = sum(abs(tgt[c] - cur[c]) for c in coins)
    if turnover <= cap + 1e-12 or turnover == 0.0:
        return {c: w for c, w in tgt.items() if abs(w) > 1e-12}, 1.0
    alpha = cap / turnover
    stepped = {c: cur[c] + alpha * (tgt[c] - cur[c]) for c in coins}
    return {c: w for c, w in stepped.items() if abs(w) > 1e-12}, alpha


# ------------------------------------------------------------------------------------------------ E09: Transfer-adjusted risk baseline
_TRANSFER_TYPES = frozenset({
    "deposit", "withdraw", "accountClassTransfer", "spotTransfer", "internalTransfer",
    "subAccountTransfer", "send", "vaultDeposit", "vaultCreate", "vaultWithdraw",
})


def _transfer_delta_usd(ev: Mapping[str, Any], address: Optional[str], unified: bool) -> Optional[float]:
    """Signed USD equity delta for one Hyperliquid userNonFundingLedgerUpdates event, or None if not a capital flow."""
    delta = ev.get("delta") if isinstance(ev.get("delta"), Mapping) else ev
    kind = str(delta.get("type") or "")
    if kind not in _TRANSFER_TYPES:
        return None
    tok_s = ""
    if kind in ("send", "spotTransfer"):
        tok = delta.get("token")
        tok_s = str(tok).strip() if tok is not None else ""
        if tok_s and tok_s.split(":")[0].strip().upper() != "USDC":
            return None
    if kind == "vaultWithdraw":
        raw = delta.get("netWithdrawnUsd")
        if raw is None:
            raw = delta.get("usdc") if delta.get("usdc") is not None else delta.get("usdcValue")
    else:
        raw = delta.get("usdc") if delta.get("usdc") is not None else delta.get("usdcValue")
        if raw is None and kind in ("send", "spotTransfer"):
            raw = delta.get("amount")
    amt = _finite(raw)
    if amt is None:
        return None
    if kind in ("withdraw", "vaultDeposit", "vaultCreate"):
        return -abs(amt)
    if kind in ("deposit", "vaultWithdraw"):
        return abs(amt)
    if kind == "accountClassTransfer":
        to_perp = delta.get("toPerp")
        if unified or not isinstance(to_perp, bool):
            return None
        return abs(amt) if to_perp else -abs(amt)
    user, destination = delta.get("user"), delta.get("destination")
    if kind == "send" and isinstance(user, str) and user and isinstance(destination, str) and destination and user.lower() == destination.lower():
        if address and user.lower() != address:
            return None
        if not unified and ("sourceDex" in delta or "destinationDex" in delta):
            src = str(delta.get("sourceDex") or "").strip().lower()
            dst = str(delta.get("destinationDex") or "").strip().lower()
            if dst == "" and src != "":
                return abs(amt)
            if src == "" and dst != "":
                return -abs(amt)
        return 0.0
    if not address or not isinstance(user, str) or not user or not isinstance(destination, str) or not destination:
        return None
    sent, received = user.lower() == address, destination.lower() == address
    if sent == received:
        return None
    return -abs(amt) if sent else abs(amt)


def _transfer_window_deltas(
    seen_in: Sequence[Any],
    transfers: Sequence[Mapping[str, Any]],
    *,
    last_transfer_ms: int,
    day_start_ms: int,
    last_at_ms: Optional[int],
    address: Optional[str],
    unified: bool,
) -> Tuple[float, float, float, int, List[str], bool]:
    """Sum unseen capital flows in chronological order, keeping hash insertion order and deduping boundary-ms events."""
    seen_list: List[str] = []
    seen_hashes: set[str] = set()
    for item in seen_in:
        s = str(item)
        if s not in seen_hashes:
            seen_hashes.add(s)
            seen_list.append(s)
    net_all = net_today = net_since_last = 0.0
    newest_ms = int(last_transfer_ms)
    applied = False
    for ev in sorted((x for x in transfers if isinstance(x, Mapping)), key=lambda x: int(_finite(x.get("time")) or 0)):
        t = int(_finite(ev.get("time")) or 0)
        if t < last_transfer_ms:
            continue
        amt = _transfer_delta_usd(ev, address, unified)
        if amt is None or amt == 0.0:
            continue
        h = str(ev.get("hash") or f"{t}:{amt}")
        if h in seen_hashes:
            continue
        seen_hashes.add(h)
        seen_list.append(h)
        applied = True
        net_all += amt
        if t >= day_start_ms:
            net_today += amt
        if last_at_ms is not None and t > last_at_ms:
            net_since_last += amt
        if t > newest_ms:
            newest_ms = t
    return net_all, net_today, net_since_last, newest_ms, seen_list[-200:], applied


def _shift_baseline(out: dict, key: str, delta: float, *, drop_extra: Optional[str] = None, cap: Optional[float] = None) -> None:
    if delta == 0.0:
        return
    val = _finite(out.get(key))
    if val is None:
        return
    nxt = val + delta
    if nxt > 0.0:
        out[key] = min(nxt, cap) if cap is not None and cap > 0.0 else nxt
    else:
        out.pop(key, None)
        if drop_extra:
            out.pop(drop_extra, None)


def adjust_risk_for_transfers(
    risk_state: Mapping[str, Any],
    transfers: Sequence[Mapping[str, Any]],
    *,
    last_transfer_ms: int,
    day_start_ms: int,
    account_address: Optional[str] = None,
    unified: bool = False,
) -> Tuple[dict, float, int]:
    """Adjust peak and day_start in risk_state for external deposits/withdrawals (Audit E09).

    Prevents a withdrawal from registering as a drawdown/day-loss and flattening the book,
    and prevents a deposit from masking a real trading loss. Sticky `tripped` is never cleared here.
    Addressed moves use the account's role when known. Class transfers move equity
    between the spot and perp wallets within the same unified balance.

    Returns (updated_risk_state, total_net_delta_usd, new_last_transfer_ms).
    """
    out = dict(risk_state)
    address = account_address.lower() if account_address else None
    last_at_ms = _iso_utc_ms(out.get("last_at")) if "last" in out else None
    net_all, net_today, net_since_last, newest_ms, hashes, _ = _transfer_window_deltas(
        out.get("transfer_hashes") or [],
        transfers,
        last_transfer_ms=last_transfer_ms,
        day_start_ms=day_start_ms,
        last_at_ms=last_at_ms,
        address=address,
        unified=unified,
    )
    _shift_baseline(out, "peak", net_all)
    _shift_baseline(out, "day_start", net_today, drop_extra="day")
    _shift_baseline(out, "last", net_since_last, drop_extra="last_at")
    out["transfer_hashes"] = hashes
    return out, net_all, newest_ms


def _iso_utc_ms(s: Any) -> Optional[int]:
    """A naive-UTC (or zoned) ISO time as epoch ms; None when it does not read as one."""
    from datetime import datetime, timezone
    try:
        t = datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None
    t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
    return int(t.timestamp() * 1000)


# ------------------------------------------------------------------------------------------------ E17 + V03 + L3: Watermark foreign-fill audit
def foreign_fills_watermark(
    fills: Optional[Sequence[Mapping[str, Any]]],
    *,
    last_clean_ms: int,
    armed_ms: int,
    sent_start_ms: int,
    clock_skew_s: float = 0.0,
    is_own: Callable[[str], bool],
    flag_missing_cloid: bool = True,
) -> Tuple[Optional[List[dict]], int, str]:
    """Audit fills since the last clean check watermark without a 6-hour blind spot (Audit E17, V03, OMS L3).

    Invariants:
      1. Fails CLOSED: if `fills is None` (read failed), returns `(None, last_clean_ms, 'fill_read_failed')`
         so callers hold openings instead of proceeding blind.
      2. Watermark cutoff covers outages of arbitrary length (e.g. 9-14 h PC nights):
         `cutoff = max(armed_ms, min(last_clean_ms, sent_start_ms) if last_clean_ms > 0 else armed_ms) - skew_ms`,
         where `skew_ms = max(0, int(clock_skew_s * 1000))` (OMS L3: fast PC clock lowers cutoff, never raises it).
      3. When `flag_missing_cloid=True` (V03), a fill with no client order id is flagged as foreign
         rather than silently ignored.
      4. Advances `new_clean_ms` to max(last_clean_ms, max_seen_fill_time) ONLY when zero foreign fills are found.
    """
    if fills is None:
        return None, int(last_clean_ms), "fill_read_failed"
    skew_ms = max(0, int((_finite(clock_skew_s) or 0.0) * 1000.0))
    base = int(last_clean_ms) if int(last_clean_ms) > 0 else max(int(armed_ms), int(sent_start_ms))
    cutoff = max(0, min(base, max(int(armed_ms), int(sent_start_ms))) - skew_ms)
    if int(last_clean_ms) > 0:
        cutoff = max(0, int(last_clean_ms) - skew_ms)
    floor = max(0, int(armed_ms) - skew_ms)
    cutoff = max(cutoff, floor)

    foreign: List[dict] = []
    max_t = int(last_clean_ms)
    for f in fills:
        if not isinstance(f, Mapping):
            continue
        tv = _finite(f.get("time"))
        t = int(tv) if tv is not None else 0
        if tv is not None:
            if t < cutoff:
                continue
            if t > max_t:
                max_t = t
        # A fill whose time cannot be read cannot be placed before the cutoff: it is classified, not skipped (it was read as t=0 and
        # dropped as old, so a foreign fill with a garbled time passed as clean). It never advances the watermark.
        cid = str(f.get("cloid") or "").strip().lower()
        if not cid:
            if flag_missing_cloid:
                foreign.append({"coin": str(f.get("coin") or ""), "time": t, "cloid": "", "reason": "missing_cloid"})
            continue
        if not is_own(cid):
            foreign.append({"coin": str(f.get("coin") or ""), "time": t, "cloid": cid, "reason": "foreign_cloid"})
    if foreign:
        return foreign, int(last_clean_ms), "foreign_fills_detected"
    return [], max_t, "ok"


# ------------------------------------------------------------------------------------------------ S10: Canonical-spot & basis depeg guard
def filter_canonical_spot_pairs(
    pairs: Mapping[str, str],
    spot_meta: Mapping[str, Any],
    perp_mids: Mapping[str, float],
    spot_mids: Mapping[str, float],
    *,
    max_basis_abs: float = 0.05,
    require_canonical: bool = True,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Filter spot-perp pairs against wrapped-token bridge depegs (Audit S10: XMR1 Wagyu.xyz -99.86% on 2026-11-20).

    Rejects any pair where:
      - `require_canonical=True` and the spot token has `isCanonical is not True` in `spotMeta.tokens`
      - either spot or perp mid is missing/non-positive
      - |spot_mid / perp_mid - 1| > max_basis_abs (active depeg or unit mismatch)

    Returns (accepted_pairs, rejected_reasons). Raises ValueError on a non-finite or negative `max_basis_abs`
    (a NaN cap would make every `basis > cap` False and accept every depegged pair).
    """
    cap = _finite(max_basis_abs)
    if cap is None or cap < 0:
        raise ValueError(f"max_basis_abs must be finite and >= 0, got {max_basis_abs!r}")
    tokens ={str(t.get("name")): t for t in (spot_meta.get("tokens") or []) if isinstance(t, Mapping) and t.get("name")}
    accepted: Dict[str, str] = {}
    rejected: Dict[str, str] = {}
    for perp, spot_tok in pairs.items():
        meta = tokens.get(spot_tok)
        if meta is None:
            rejected[perp] = f"{spot_tok}: absent from spotMeta"
            continue
        if require_canonical and not bool(meta.get("isCanonical")):
            rejected[perp] = f"{spot_tok}: non-canonical wrapped spot token ({meta.get('fullName') or 'third-party bridge'})"
            continue
        pm = _finite(perp_mids.get(perp))
        sm = _finite(spot_mids.get(spot_tok))
        if pm is None or pm <= 0 or sm is None or sm <= 0:
            rejected[perp] = f"{spot_tok}: missing or non-positive mid (spot={sm}, perp={pm})"
            continue
        basis = abs(sm / pm - 1.0)
        if basis > cap:
            rejected[perp] = f"{spot_tok}: basis depeg {basis:.2%} > {cap:.2%} (spot={sm:g}, perp={pm:g})"
            continue
        accepted[perp] = spot_tok
    return accepted, rejected


# ------------------------------------------------------------------------------------------------ V07: Small-cap manipulation / freeze universe filter
def filter_manipulation_risk_universe(
    candidates: Mapping[str, Mapping[str, Any]],
    *,
    min_listing_days: float = 30,
    max_hl_oi_share: float = 0.50,
    exclude_hyperps: bool = True,
    enabled: bool = False,
) -> Tuple[List[str], Dict[str, str]]:
    """Pure, causal universe screen for single-venue manipulation/freeze tail risk (Audit V07: JELLY/XPL 2025).

    Spec:
      - Ships OFF by default (`enabled=False`): returns all candidate coin keys unchanged and an empty drop map.
      - Threshold validation: `min_listing_days` must be finite and >= 0; `max_hl_oi_share` must be finite in [0, 1].
      - When `enabled=True`, each candidate `(coin, meta)` is evaluated causally using only point-in-time
        fields supplied in `meta`:
          1. `is_hyperp`: if `exclude_hyperps=True` and `bool(meta.get("is_hyperp"))` is True -> dropped.
          2. `listing_days`: must be finite and >= `min_listing_days` (missing/non-finite/younger -> dropped, fail-closed).
          3. `hl_oi_share`: Hyperliquid's share of global open interest, read directly from `meta["hl_oi_share"]`
             or computed as `meta["hl_oi"] / meta["global_oi"]` when `global_oi > 0`; must be finite, in [0, 1],
             and <= `max_hl_oi_share` (missing/invalid/higher -> dropped, fail-closed).
      - Preserves input iteration order and never mutates `candidates`.

    Returns `(kept, dropped_reasons)` where `kept` is a list of surviving coin symbols and `dropped_reasons`
    maps each excluded coin symbol to a deterministic semicolon-separated reason string.
    """
    min_days = _finite(min_listing_days)
    max_share = _finite(max_hl_oi_share)
    if min_days is None or min_days < 0.0:
        raise ValueError(f"min_listing_days must be finite and >= 0, got {min_listing_days!r}")
    if max_share is None or not (0.0 <= max_share <= 1.0):
        raise ValueError(f"max_hl_oi_share must be finite in [0, 1], got {max_hl_oi_share!r}")

    if not enabled:
        return [str(c) for c in candidates.keys()], {}

    kept: List[str] = []
    dropped: Dict[str, str] = {}
    for raw_coin, meta in candidates.items():
        coin = str(raw_coin)
        if not isinstance(meta, Mapping):
            dropped[coin] = "invalid candidate metadata"
            continue
        reasons: List[str] = []
        if exclude_hyperps and bool(meta.get("is_hyperp")):
            reasons.append("hyperp (pre-market / thin external oracle)")
        days = _finite(meta.get("listing_days"))
        if days is None or days < 0.0:
            reasons.append("missing or invalid listing_days")
        elif days < min_days:
            reasons.append(f"listing age {days:.1f}d < {min_days:.1f}d")
        share: Optional[float]
        if "hl_oi_share" in meta:
            share = _finite(meta.get("hl_oi_share"))
        elif "hl_oi" in meta and "global_oi" in meta:
            hl_oi = _finite(meta.get("hl_oi"))
            gl_oi = _finite(meta.get("global_oi"))
            share = (hl_oi / gl_oi) if (hl_oi is not None and gl_oi is not None and gl_oi > 0.0 and hl_oi >= 0.0) else None
        else:
            share = None
        if share is None or share < 0.0 or share > 1.0 + 1e-12:
            reasons.append("missing or invalid hl_oi_share")
        elif share > max_share:
            reasons.append(f"hl_oi_share {share:.2%} > {max_share:.2%}")
        if reasons:
            dropped[coin] = "; ".join(reasons)
        else:
            kept.append(coin)
    return kept, dropped
