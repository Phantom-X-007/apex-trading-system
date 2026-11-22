"""Multi-venue OMS spine and idempotency contract (Audit V02, venues_blindspots.md section 3.3).

Solves the cross-venue idempotency gap:
- Hyperliquid uses 34-char 0x+32hex cloids, OKX caps clOrdId at 32 alphanumeric chars and only deduplicates
  against pending orders, Binance USD-M only deduplicates against open orders (resending a filled IOC double-fills),
  and Polymarket/MT5 carry server-assigned IDs.
- Every adapter encodes client IDs from apex.venue_profiles, writes a durable pre-send intent record BEFORE
  submitting, and enforces "unknown outcome: lookup first, never resend".
- CrossVenueRiskBook tracks per-venue margin independently (no cross-venue margin netting), cross-venue net
  exposure per asset, venue concentration limits, venue health gating (reductions always allowed), and global
  HALT/FLATTEN fan-out.

Pure infrastructure: holds no keys and sends no live orders on its own.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from inspect import signature
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

from .. import venue_profiles as vp


class VenueHealth(str, Enum):
    UP = "up"
    DEGRADED = "degraded"
    HALTED = "halted"


@dataclass(frozen=True)
class InstrumentSpec:
    venue: str
    symbol: str
    tick_size: float
    lot_size: float
    min_notional: float
    contract_value: float = 1.0            # OKX ctVal; 1.0 for coin-sized venues
    margin_currency: str = "USDC"


@dataclass(frozen=True)
class OrderLookup:
    client_id: str
    status: str                            # Includes "partially_filled_unknown" when the residual is unverified
    filled_qty: float = 0.0
    avg_px: Optional[float] = None
    venue_order_id: Optional[str] = None
    detail: str = ""
    trade_fills: Optional[Dict[str, List[str]]] = field(default=None, repr=False, compare=False)


def encode_client_id(venue: str, cycle_id: str, coin: str, leg: str = "") -> str:
    """Deterministic per-venue client order ID strictly validated against apex.venue_profiles."""
    prof = vp.profile(venue)
    if not prof.cloid_alphabet or not prof.cloid_max_len:
        raise ValueError(f"{venue}: venue does not support deterministic client order IDs (cloid_uniqueness={prof.cloid_uniqueness!r})")
    payload = f"{venue}|{cycle_id}|{coin}|{leg}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    if venue == "hyperliquid":
        cid = "0x" + digest[:32]
    elif venue == "okx":
        cid = "apx" + digest[:29]
    else:
        max_hash = max(8, min(32, prof.cloid_max_len - 4))
        cid = "apx-" + digest[:max_hash]
    if len(cid) > prof.cloid_max_len or not re.fullmatch(prof.cloid_alphabet, cid):
        raise ValueError(f"{venue}: encoded client id {cid!r} violates profile alphabet {prof.cloid_alphabet!r} / max_len {prof.cloid_max_len}")
    return cid


def may_send_in_health(health: VenueHealth, reduce_only: bool) -> Tuple[bool, str]:
    """Venue-health gate: degraded/halted venues block all new openings while permitting reductions."""
    if health == VenueHealth.UP:
        return True, "ok"
    if reduce_only:
        return True, f"reduction_allowed_while_{health.value}"
    return False, f"openings_blocked_venue_{health.value}"


class SentJournal:
    """Durable pre-send intent log (generalized from state/mainnet/sent_cloids.jsonl) enforcing V02 lookup-before-resend."""

    TERMINAL_FILLED = frozenset({"filled", "open"})
    TERMINAL_CLOSED = frozenset({"rejected", "cancelled", "not_found"})
    PENDING = frozenset({"intent", "unknown", "partially_filled_unknown"})

    def __init__(self, path: Path):
        self.path = Path(path)

    def _append(self, rec: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, sort_keys=True, default=str) + "\n"
        with open(self.path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    def latest_by_id(self) -> Dict[Tuple[str, str], Dict[str, Any]]:
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if not self.path.exists():
            return out
        with open(self.path, "rb") as fh:
            for raw in fh:
                if not raw.endswith(b"\n"):
                    continue  # ignore torn tail
                try:
                    rec = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(rec, dict) and rec.get("venue") and rec.get("client_id"):
                    key = (str(rec["venue"]), str(rec["client_id"]))
                    # Carry forward identity and submitted quantity through outcome-only rows.
                    previous = out.get(key, {})
                    for field_name in ("coin", "symbol", "venue_order_id", "sent_qty"):
                        if field_name not in rec and field_name in previous:
                            rec[field_name] = previous[field_name]
                    out[key] = rec
        return out

    def record_intent(self, venue: str, client_id: str, coin: str, side: str, qty: float,
                      reduce_only: bool, now_ms: Optional[int] = None,
                      *, symbol: Optional[str] = None, wire_qty: Optional[str] = None) -> Dict[str, Any]:
        """MUST be persisted BEFORE sending an order over the network."""
        rec = {
            "t_ms": int(time.time() * 1000) if now_ms is None else int(now_ms),
            "venue": venue,
            "client_id": client_id,
            "coin": coin,
            "side": side,
            "qty": float(qty),
            "reduce_only": bool(reduce_only),
            "status": "intent",
        }
        if symbol is not None:
            rec["symbol"] = symbol
        if wire_qty is not None:
            rec["sent_qty"] = wire_qty
        self._append(rec)
        return rec

    def record_outcome(self, venue: str, client_id: str, status: str, filled_qty: float = 0.0,
                       avg_px: Optional[float] = None, detail: str = "", now_ms: Optional[int] = None,
                       *, venue_order_id: Optional[str] = None,
                       trade_fills: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
        rec = {
            "t_ms": int(time.time() * 1000) if now_ms is None else int(now_ms),
            "venue": venue,
            "client_id": client_id,
            "status": str(status),
            "filled_qty": float(filled_qty),
            "avg_px": avg_px,
            "detail": str(detail)[:240],
        }
        if venue_order_id is not None:
            rec["venue_order_id"] = venue_order_id
        if trade_fills:
            rec["trade_fills"] = trade_fills
        self._append(rec)
        return rec

    def pending_unknown(self, venue: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = []
        for (v, _cid), rec in self.latest_by_id().items():
            if venue is not None and v != venue:
                continue
            if rec.get("status") in self.PENDING:
                rows.append(rec)
        return rows

    def close_cycle_id(self, venue: str) -> str:
        """Use the append-only journal's high-water mark and distinguish overlapping close runs."""
        high_water = sum(record_venue == venue for record_venue, _ in self.latest_by_id())
        return f"emergency-close-{high_water}-{uuid4().hex}"

    def can_submit(self, venue: str, client_id: str) -> Tuple[bool, str]:
        """V02 guard: refuse resending any ID whose outcome is unknown, filled, or already used on an open-only venue."""
        rec = self.latest_by_id().get((venue, client_id))
        if rec is None:
            return True, "ok"
        st = str(rec.get("status") or "unknown")
        if st in self.PENDING:
            return False, "unknown_outcome_lookup_required"
        if st in self.TERMINAL_FILLED:
            return False, f"already_{st}"
        prof = vp.profile(venue)
        if prof.cloid_uniqueness in ("open_only", "account", "unverified"):
            return False, f"id_already_used_{st}_use_new_leg_suffix"
        return False, f"id_already_recorded_{st}"


class MultiVenueAdapter(ABC):
    """Per-venue adapter interface required by the multi-venue OMS spine (venues_blindspots.md section 3.3)."""

    venue_name: str
    default_routed_tif: Optional[str] = None

    @abstractmethod
    def instrument(self, symbol: str) -> InstrumentSpec: ...

    @abstractmethod
    def lookup(self, client_id: str) -> OrderLookup: ...

    @abstractmethod
    def open_orders(self) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def fills(self, since_ms: int) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def cancel(self, client_id: str) -> bool: ...

    @abstractmethod
    def health(self) -> VenueHealth: ...

    @abstractmethod
    def submit(self, client_id: str, coin: str, side: str, qty: float, limit_px: float, reduce_only: bool) -> OrderLookup: ...

    @abstractmethod
    def halt(self, reason: str) -> Dict[str, Any]: ...

    @abstractmethod
    def flatten(self, reason: str) -> Dict[str, Any]: ...

    def client_id(self, cycle_id: str, coin: str, leg: str = "") -> str:
        return encode_client_id(self.venue_name, cycle_id, coin, leg)

    def _open_orders_for_emergency(self, errors: List[str], phase: str) -> Optional[List[Dict[str, Any]]]:
        try:
            orders = self.open_orders()
            if not isinstance(orders, list):
                raise ValueError("expected an open-order list")
            return orders
        except Exception as e:
            errors.append(f"{phase}:{type(e).__name__}:{e}")
            return None


def submit_idempotent(adapter: MultiVenueAdapter, journal: SentJournal, cycle_id: str, coin: str,
                      side: str, qty: float, limit_px: float, reduce_only: bool, leg: str = "",
                      *, tif: Optional[str] = None) -> Tuple[bool, str, Optional[OrderLookup]]:
    """Safe V02 submit wrapper: health gate -> encode ID -> check journal -> persist intent -> submit -> record outcome.
    If submit raises (timeout/disconnect), outcome stays 'unknown' until reconcile_unknown() calls adapter.lookup()."""
    ok_h, why_h = may_send_in_health(adapter.health(), reduce_only)
    if not ok_h:
        return False, why_h, None
    cid = adapter.client_id(cycle_id, coin, leg)
    ok_j, why_j = journal.can_submit(adapter.venue_name, cid)
    if not ok_j:
        return False, why_j, None
    order_args = (cid, coin, side, qty, limit_px, reduce_only)
    order_options = {} if tif is None else {"tif": tif}
    if order_options:
        try:
            signature(adapter.submit).bind(*order_args, **order_options)
        except (TypeError, ValueError):
            return False, "venue_does_not_support_explicit_tif", None
    journal.record_intent(adapter.venue_name, cid, coin, side, qty, reduce_only)
    try:
        res = adapter.submit(*order_args, **order_options)
    except Exception as e:
        journal.record_outcome(adapter.venue_name, cid, "unknown", detail=f"{type(e).__name__}: {e}")
        return False, f"submit_uncertain_{type(e).__name__}", None
    journal.record_outcome(adapter.venue_name, cid, res.status, filled_qty=res.filled_qty, avg_px=res.avg_px, detail=res.detail)
    return res.status in ("filled", "open"), res.status, res


def reconcile_unknown(adapter: MultiVenueAdapter, journal: SentJournal) -> List[OrderLookup]:
    """Resolve every pending/unknown client ID for this venue via adapter.lookup() before any retry."""
    resolved: List[OrderLookup] = []
    for rec in journal.pending_unknown(adapter.venue_name):
        cid = str(rec["client_id"])
        lk = adapter.lookup(cid)
        if (
            lk.status not in journal.PENDING
            or lk.status == "partially_filled_unknown" and lk.status != rec.get("status")
            or lk.filled_qty > rec.get("filled_qty", 0.0)
            or lk.avg_px is not None and lk.avg_px != rec.get("avg_px")
            or lk.venue_order_id and lk.venue_order_id != rec.get("venue_order_id")
            or lk.trade_fills and lk.trade_fills != rec.get("trade_fills")
        ):
            journal.record_outcome(
                adapter.venue_name, cid, lk.status, filled_qty=lk.filled_qty, avg_px=lk.avg_px,
                detail=lk.detail, venue_order_id=lk.venue_order_id, trade_fills=lk.trade_fills,
            )
        resolved.append(lk)
    return resolved


@dataclass
class VenueSnapshot:
    venue: str
    equity_usd: float
    margin_used_usd: float
    positions_usd: Dict[str, float] = field(default_factory=dict)  # signed notional USD by base asset
    health: VenueHealth = VenueHealth.UP


class CrossVenueRiskBook:
    """Aggregates per-venue margin (no cross-venue margin netting) and cross-venue net exposure + global kill fan-out."""

    def __init__(self, max_venue_share: float = 0.70, max_venue_margin_use: float = 0.80):
        self.max_venue_share = float(max_venue_share)
        self.max_venue_margin_use = float(max_venue_margin_use)

    def summarize(self, snapshots: Sequence[VenueSnapshot]) -> Dict[str, Any]:
        total_eq = sum(max(0.0, float(s.equity_usd)) for s in snapshots)
        net_by_asset: Dict[str, float] = {}
        gross_by_asset: Dict[str, float] = {}
        per_venue: Dict[str, Dict[str, Any]] = {}
        breaches: List[str] = []

        for s in snapshots:
            eq = float(s.equity_usd)
            gross_v = sum(abs(float(v)) for v in s.positions_usd.values())
            net_v = sum(float(v) for v in s.positions_usd.values())
            margin_use = (float(s.margin_used_usd) / eq) if eq > 0 else (1.0 if s.margin_used_usd > 0 else 0.0)
            share = (max(0.0, eq) / total_eq) if total_eq > 0 else 0.0
            per_venue[s.venue] = {
                "equity_usd": round(eq, 2),
                "margin_used_usd": round(float(s.margin_used_usd), 2),
                "margin_use": round(margin_use, 4),
                "gross_usd": round(gross_v, 2),
                "net_usd": round(net_v, 2),
                "capital_share": round(share, 4),
                "health": s.health.value,
            }
            if margin_use > self.max_venue_margin_use:
                breaches.append(f"{s.venue}: margin_use {margin_use:.1%} exceeds {self.max_venue_margin_use:.0%}")
            if len(snapshots) > 1 and share > self.max_venue_share:
                breaches.append(f"{s.venue}: capital share {share:.1%} exceeds concentration cap {self.max_venue_share:.0%}")
            if s.health != VenueHealth.UP:
                breaches.append(f"{s.venue}: health={s.health.value} (openings blocked)")
            for asset, ntl in s.positions_usd.items():
                net_by_asset[asset] = net_by_asset.get(asset, 0.0) + float(ntl)
                gross_by_asset[asset] = gross_by_asset.get(asset, 0.0) + abs(float(ntl))

        return {
            "total_equity_usd": round(total_eq, 2),
            "total_gross_usd": round(sum(gross_by_asset.values()), 2),
            "net_by_asset_usd": {k: round(v, 2) for k, v in sorted(net_by_asset.items()) if abs(v) > 1e-6},
            "gross_by_asset_usd": {k: round(v, 2) for k, v in sorted(gross_by_asset.items()) if abs(v) > 1e-6},
            "per_venue": per_venue,
            "breaches": breaches,
            "ok": len(breaches) == 0,
        }

    @staticmethod
    def fanout_halt(adapters: Sequence[MultiVenueAdapter], reason: str) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for ad in adapters:
            try:
                results[ad.venue_name] = {"ok": True, "result": ad.halt(reason)}
            except Exception as e:
                results[ad.venue_name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return results

    @staticmethod
    def fanout_flatten(adapters: Sequence[MultiVenueAdapter], reason: str) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for ad in adapters:
            try:
                results[ad.venue_name] = {"ok": True, "result": ad.flatten(reason)}
            except Exception as e:
                results[ad.venue_name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return results
