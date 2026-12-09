"""HLP deposit / withdrawal: the one exchange action that puts APEX money into Hyperliquid's protocol vault, disarmed by default.

Why. HyperCore's backstop liquidations go only to HLP, which pays depositors pro rata with no commission: $63k a day over the last 12
months, 9.6 %/yr (docs/research/extraction/POOL_CENSUS_2026-12.md). The sizing and replay are Lane A (apex/pool_census/hlp.py); this file
is the only path that can send. Nothing imports it: the owner wires a signer and creates the ARMED file. Moving funds is the owner's act.

State transitions (per intent; journal = durable JSON dict id -> record, fsutil.write_durable)
  (none) -> PENDING   journaled with the vault equity read BEFORE signing; then signed and posted
  PENDING -> SENT     the venue answered status "ok"
  PENDING -> FAILED   the venue answered an error (nothing moved; a new intent may be made on a later UTC day or another size)
  PENDING stays       post raised (timeout, disconnect): outcome UNKNOWN
  PENDING -> SENT     on the next call, lookup first: equity moved by >= half the amount in the intended direction -> it landed
Invariants
  I1 Only HLP_VAULT, only {"type","vaultAddress","isDeposit","usd"}; usd is integer micro-USDC (6 decimals), exact Decimal input.
  I2 Nothing is signed unless armed_path exists; a refusal is raised before sign_action is called.
  I3 One intent id per (direction, micro-USDC, UTC day): a crash and rerun reuses it; SENT/FAILED intents are never sent again.
  I4 An UNKNOWN outcome is never resent blindly: lookup first; if equity did not move, refuse UNRESOLVED for the owner to reconcile.
  I5 Reductions are never blocked by caps or GLOBAL_HALT: the deposit cap and the halt file refuse deposits only.
Failure modes: torn journal -> write_durable is atomic with a backup; second process -> same id, same journal, I3/I4; stale equity
read -> lookup can only say "landed" when equity moved, so a stale read refuses (fails closed); venue lockup (4 days after a deposit) ->
withdrawal refused before signing using the follower's lockupUntil.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from apex.fsutil import read_json_safe, write_durable

HLP_VAULT = "0xdfc24b077bc1425ad1dea75bcb6f8158e10df303"
MICRO = Decimal(1_000_000)
LIVE_ORDER_CAPABLE = False  # unwired; the owner's runtime wires sign_action/post and creates ARMED


class Refusal(Exception):
    """Raised before anything is signed or posted."""


def to_micro(usd: Any) -> int:
    if isinstance(usd, (float, bool)) or not isinstance(usd, (Decimal, str, int)):
        raise Refusal("USD_NOT_EXACT")
    try:
        d = Decimal(str(usd))
    except InvalidOperation:
        raise Refusal("USD_NOT_A_NUMBER")
    if not d.is_finite() or d <= 0:
        raise Refusal("USD_NOT_POSITIVE_FINITE")
    m = d * MICRO
    if m != m.to_integral_value():
        raise Refusal("USD_FINER_THAN_MICRO")
    return int(m)


def equity_micro(equity: Any) -> int:
    """Vault equity as the venue reports it (up to 8 decimals) floored to micro-USDC; refuses non-finite or negative (fails closed)."""
    if isinstance(equity, (float, bool)):
        raise Refusal("EQUITY_NOT_EXACT")
    try:
        d = Decimal(str(equity))
    except InvalidOperation:
        raise Refusal("EQUITY_NOT_A_NUMBER")
    if not d.is_finite() or d < 0:
        raise Refusal("EQUITY_NOT_FINITE")
    return int((d * MICRO).to_integral_value(rounding=ROUND_FLOOR))


def build_action(is_deposit: bool, usd: Any) -> Dict[str, Any]:
    if not isinstance(is_deposit, bool):
        raise Refusal("DIRECTION_NOT_BOOL")
    return {"type": "vaultTransfer", "vaultAddress": HLP_VAULT, "isDeposit": is_deposit, "usd": to_micro(usd)}


def intent_id(action: Mapping[str, Any], now_ms: int) -> str:
    day = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    key = f"{action['vaultAddress']}|{'D' if action['isDeposit'] else 'W'}|{action['usd']}|{day}"
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def _landed(rec: Mapping[str, Any], equity_now_micro: int) -> bool:
    moved = equity_now_micro - int(rec["equity_before_micro"])
    half = int(rec["action"]["usd"]) // 2
    return moved >= half if rec["action"]["isDeposit"] else -moved >= half


def execute(direction: str, usd: Any, *, now_ms: int, nonce: int, sign_action: Callable[[Dict[str, Any], int, Optional[str]], Any],
            post: Callable[[Dict[str, Any]], Mapping[str, Any]], read_follower: Callable[[], Tuple[Decimal, Optional[int]]],
            journal_path: Path, armed_path: Path, deposit_cap_usd: Decimal, halt_path: Optional[Path] = None) -> Dict[str, Any]:
    """Deposit to or withdraw from HLP once per intent. read_follower() -> (vault equity USD as Decimal, lockupUntil ms or None)."""
    if direction not in ("deposit", "withdraw"):
        raise Refusal("DIRECTION")
    is_dep = direction == "deposit"
    action = build_action(is_dep, usd)
    if not Path(armed_path).exists():
        raise Refusal("NOT_ARMED")
    if is_dep:
        cap = Decimal(str(deposit_cap_usd))
        if not cap.is_finite() or action["usd"] > int(cap * MICRO):
            raise Refusal("ABOVE_DEPOSIT_CAP")
        if halt_path is not None and Path(halt_path).exists():
            raise Refusal("GLOBAL_HALT_BLOCKS_DEPOSIT")
    iid = intent_id(action, now_ms)
    journal: Dict[str, Any] = read_json_safe(journal_path, default={}, strict=True, recover_missing=True) or {}
    equity, lockup_until = read_follower()
    eq_micro = equity_micro(equity)
    rec = journal.get(iid)
    if rec is not None:
        if rec["state"] in ("SENT", "FAILED"):
            return {"id": iid, "state": rec["state"], "resent": False}
        if _landed(rec, eq_micro):                       # PENDING with unknown outcome: lookup first (I4)
            rec.update(state="SENT", confirmed_by="equity_lookup", confirmed_ms=now_ms)
            write_durable(journal_path, journal)
            return {"id": iid, "state": "SENT", "resent": False}
        raise Refusal("UNRESOLVED_PRIOR_SEND")
    if not is_dep:
        if lockup_until is not None and now_ms < int(lockup_until):
            raise Refusal("INSIDE_LOCKUP")
        if action["usd"] > eq_micro:
            raise Refusal("ABOVE_VAULT_EQUITY")
    journal[iid] = {"state": "PENDING", "action": action, "nonce": nonce, "created_ms": now_ms, "equity_before_micro": eq_micro}
    write_durable(journal_path, journal)                      # journal BEFORE signing and sending
    payload = {"action": action, "nonce": nonce, "signature": sign_action(action, nonce, None)}
    resp = post(payload)                                      # an exception leaves PENDING: unknown outcome, lookup first next time
    ok = isinstance(resp, Mapping) and resp.get("status") == "ok"
    journal[iid].update(state="SENT" if ok else "FAILED", response=str(resp)[:300], answered_ms=now_ms)
    write_durable(journal_path, journal)
    return {"id": iid, "state": journal[iid]["state"], "resent": False}
