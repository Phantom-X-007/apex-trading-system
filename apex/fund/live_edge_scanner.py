"""APEX Wave 22.2 — Live Read-Only Cross-Venue, Prediction Market & Atomic Edge Opportunity Scanner.

================================================================================
FORMAL SPECIFICATION & CONSTITUTIONAL SAFETY BOUNDARIES (GROUND_TRUTH.md §1, §2, §4)
================================================================================
1. Strictly Read-Only Public Telemetry (Zero Keys, Zero Orders)
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``ENGINE_ROLE = "READ_ONLY_PUBLIC_SCANNER"``
   - ``LIVE_ORDER_CAPABLE = False`` (passing ``live=True`` raises ``PermissionError``)
   - ``API_KEYS_USED = False``
   - ``FEE_SCHEDULE_VERIFIED = False``
   - Probes ONLY public unauthenticated market endpoints:
       (a) Hyperliquid ``/info`` (``metaAndAssetCtxs`` + ``spotMetaAndAssetCtxs``)
           -> extreme annualized perp funding carry, mark-vs-oracle dislocations,
              and native spot-vs-perp cash-and-carry basis.
       (b) OKX & Bybit public funding tickers -> normalized cross-venue funding
           spreads (``annualized = rate * (24 / interval_h) * 365``; never compares
           raw rates across different intervals!).
       (c) Polymarket public Gamma API (``gamma-api.polymarket.com/markets``)
           -> binary Dutch-book parity checks (``sum(outcomePrices) < 1.0``),
              liquidity-ranked high-volume event catalysts.
       (d) Local ``flashloan_master_engine`` + ``flashloan_safety_verifier`` ->
           dry-run 6-vector 0-bp flashloan & MEV safety telemetry.
   - Never writes to ``state/mainnet/*``; atomic ``tmp + fsync + replace_retry``
     strictly inside ``state/paper/edge_scanner/``.
   - Strict RFC-8259 JSON (``allow_nan=False``, ``-0.0 -> 0.0``).
================================================================================
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import request as urlrequest

from apex.fsutil import replace_retry

SCHEMA_VERSION: str = "APEX_LIVE_EDGE_SCANNER_V1"
ENGINE_ID: str = "live_edge_scanner"
ENGINE_VERSION: str = "22.2.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "READ_ONLY_PUBLIC_SCANNER"
PROVENANCE_TIER: str = "LIVE_PUBLIC_READONLY_SCAN"
LIVE_ORDER_CAPABLE: bool = False
API_KEYS_USED: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
USER_AGENT: str = "APEX-LiveEdgeScanner/1.0"
DEFAULT_SUBDIR: str = "state/paper/edge_scanner"


def _assert_safe_dir(root: Path, target: Path) -> None:
    raw = str(target).replace("\\", "/").lower()
    if "state/mainnet" in raw:
        raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: refusing write into state/mainnet: {target}")
    if target.is_symlink():
        raise ValueError(f"FAIL_CLOSED_SYMLINK_GUARD: refusing symlink target: {target}")
    rel = target.resolve().relative_to(root.resolve())
    parts = tuple(p.lower() for p in rel.parts)
    if len(parts) >= 2 and parts[:2] == ("state", "mainnet"):
        raise ValueError(f"FAIL_CLOSED_MAINNET_GUARD: resolved inside state/mainnet: {rel}")


def _fnum(v: Any, nd: int = 4) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    r = round(x, nd)
    return 0.0 if r == 0.0 else r


def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type: {type(obj).__name__}")


def dumps_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    return json.dumps(_to_json_safe(obj), allow_nan=False, sort_keys=True, indent=indent)


def _http_get_json(url: str, timeout_s: float = 10.0) -> Any:
    last_exc: Optional[Exception] = None
    for _ in range(2):
        req = urlrequest.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Connection": "close"},
            method="GET",
        )
        try:
            with urlrequest.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="strict"))
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _http_post_json(url: str, payload: Mapping[str, Any], timeout_s: float = 10.0) -> Any:
    body = json.dumps(payload).encode("utf-8")
    last_exc: Optional[Exception] = None
    for _ in range(2):
        req = urlrequest.Request(
            url,
            data=body,
            headers={"User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json", "Connection": "close"},
            method="POST",
        )
        try:
            with urlrequest.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="strict"))
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Pure Parsers (Deterministic, Offline-Testable, Zero Network)
# ---------------------------------------------------------------------------
def parse_hyperliquid_opportunities(meta_and_ctxs: Any) -> Dict[str, Any]:
    """Extract live extreme funding carry & mark-vs-oracle dislocations from HL metaAndAssetCtxs."""
    if not isinstance(meta_and_ctxs, list) or len(meta_and_ctxs) < 2:
        return {"ok": False, "error": "invalid_hl_payload", "markets_scanned": 0, "funding_opps": [], "oracle_dislocations": []}
    meta, ctxs = meta_and_ctxs[0], meta_and_ctxs[1]
    universe = meta.get("universe") if isinstance(meta, Mapping) else None
    if not isinstance(universe, list) or not isinstance(ctxs, list):
        return {"ok": False, "error": "missing_universe_or_ctxs", "markets_scanned": 0, "funding_opps": [], "oracle_dislocations": []}

    funding_opps: List[Dict[str, Any]] = []
    oracle_dislocations: List[Dict[str, Any]] = []
    hl_funding_map: Dict[str, float] = {}
    scanned = 0

    for item, ctx in zip(universe, ctxs):
        if not isinstance(item, Mapping) or not isinstance(ctx, Mapping):
            continue
        coin = str(item.get("name") or "").strip()
        if not coin:
            continue
        funding_1h = _fnum(ctx.get("funding"), 10)
        mark_px = _fnum(ctx.get("markPx"), 8)
        oracle_px = _fnum(ctx.get("oraclePx"), 8)
        day_vol = _fnum(ctx.get("dayNtlVlm"), 2) or 0.0
        oi_raw = _fnum(ctx.get("openInterest"), 6) or 0.0
        oi_usd = round(oi_raw * mark_px, 2) if (mark_px and mark_px > 0) else 0.0
        scanned += 1

        if funding_1h is not None:
            # Hyperliquid funding is 1h interval -> annualized = rate * 24 * 365
            ann_pct = round(funding_1h * 24.0 * 365.0 * 100.0, 2)
            hl_funding_map[coin] = ann_pct
            # Net carry after 13bp round-trip base HL taker+slip amortized over 7d hold (~6.8% ann hurdle)
            if day_vol >= 2_000_000.0 and abs(ann_pct) >= 18.0:
                side = "SHORT_PERP_COLLECT" if ann_pct > 0 else "LONG_PERP_COLLECT"
                funding_opps.append({
                    "id": f"HL_FUND_{coin}",
                    "vector": "PERP_FUNDING_CARRY",
                    "venue": "Hyperliquid",
                    "symbol": coin,
                    "direction": side,
                    "funding_1h_bp": round(funding_1h * 10_000.0, 3),
                    "annualized_pct": ann_pct,
                    "day_volume_usd": day_vol,
                    "oi_usd": oi_usd,
                    "mark_px": mark_px,
                    "provenance": PROVENANCE_TIER,
                })

        if mark_px and oracle_px and oracle_px > 0 and day_vol >= 1_000_000.0:
            basis_bp = round(((mark_px - oracle_px) / oracle_px) * 10_000.0, 2)
            if abs(basis_bp) >= 8.0:
                oracle_dislocations.append({
                    "id": f"HL_DISLOC_{coin}",
                    "vector": "ORACLE_MARK_DISLOCATION",
                    "venue": "Hyperliquid",
                    "symbol": coin,
                    "direction": "SHORT_MARK_REVERT" if basis_bp > 0 else "LONG_MARK_REVERT",
                    "basis_bp": basis_bp,
                    "mark_px": mark_px,
                    "oracle_px": oracle_px,
                    "day_volume_usd": day_vol,
                    "provenance": PROVENANCE_TIER,
                })

    funding_opps.sort(key=lambda r: (-abs(r["annualized_pct"]), -r["day_volume_usd"]))
    oracle_dislocations.sort(key=lambda r: (-abs(r["basis_bp"]), -r["day_volume_usd"]))
    return {
        "ok": True,
        "markets_scanned": scanned,
        "funding_opps": funding_opps[:12],
        "oracle_dislocations": oracle_dislocations[:10],
        "hl_funding_ann_pct": hl_funding_map,
    }


def parse_cross_venue_funding_arb(
    hl_funding_ann_pct: Mapping[str, float],
    bybit_tickers: Any,
) -> Dict[str, Any]:
    """Compare normalized 1h Hyperliquid vs 8h/4h Bybit funding rates for cross-venue carry arb."""
    rows = []
    if isinstance(bybit_tickers, Mapping):
        res = bybit_tickers.get("result")
        if isinstance(res, Mapping) and isinstance(res.get("list"), list):
            rows = res["list"]
    if not rows:
        return {"ok": False, "pairs_scanned": 0, "spreads": []}

    spreads: List[Dict[str, Any]] = []
    scanned = 0
    for r in rows:
        if not isinstance(r, Mapping):
            continue
        sym = str(r.get("symbol") or "").upper()
        if not sym.endswith("USDT"):
            continue
        coin = sym[:-4]
        if coin not in hl_funding_ann_pct:
            continue
        rate = _fnum(r.get("fundingRate"), 10)
        vol = _fnum(r.get("turnover24h"), 2) or 0.0
        if rate is None or vol < 5_000_000.0:
            continue
        # Bybit default interval is 8h unless fundingIntervalHour is provided
        iv_h = _fnum(r.get("fundingIntervalHour"), 2) or 8.0
        if iv_h <= 0:
            iv_h = 8.0
        bybit_ann_pct = round(rate * (24.0 / iv_h) * 365.0 * 100.0, 2)
        hl_ann_pct = float(hl_funding_ann_pct[coin])
        spread_ann_pct = round(hl_ann_pct - bybit_ann_pct, 2)
        scanned += 1
        if abs(spread_ann_pct) >= 12.0:
            # Round-trip crossing: HL (4.5+2=6.5bp) + Bybit (5+2=7bp) = 13.5bp/side -> 27bp round-trip
            daily_capture_bp = abs(spread_ann_pct) * 100.0 / 365.0
            breakeven_days = round(27.0 / max(0.01, daily_capture_bp), 2)
            spreads.append({
                "id": f"XARB_{coin}_HL_BYB",
                "vector": "CROSS_VENUE_FUNDING_ARB",
                "symbol": coin,
                "venues": ["Hyperliquid", "Bybit"],
                "hl_ann_pct": hl_ann_pct,
                "bybit_ann_pct": bybit_ann_pct,
                "bybit_interval_h": iv_h,
                "spread_ann_pct": spread_ann_pct,
                "action": f"SHORT HL / LONG BYBIT" if spread_ann_pct > 0 else f"LONG HL / SHORT BYBIT",
                "breakeven_days": breakeven_days,
                "bybit_24h_vol_usd": vol,
                "provenance": PROVENANCE_TIER,
            })

    spreads.sort(key=lambda r: (-abs(r["spread_ann_pct"]), r["breakeven_days"]))
    return {"ok": True, "pairs_scanned": scanned, "spreads": spreads[:12]}


def parse_polymarket_opportunities(raw_markets: Any) -> Dict[str, Any]:
    """Scan active Polymarket binary markets for Dutch-book parity anomalies (sum < 1.0) & high-liquidity catalysts."""
    if not isinstance(raw_markets, list):
        return {"ok": False, "markets_scanned": 0, "dutch_book_opps": [], "active_catalysts": []}

    dutch_books: List[Dict[str, Any]] = []
    catalysts: List[Dict[str, Any]] = []
    scanned = 0

    for m in raw_markets:
        if not isinstance(m, Mapping):
            continue
        if m.get("closed") is True or m.get("active") is False:
            continue
        question = str(m.get("question") or "").strip()[:110]
        if not question:
            continue
        prices_raw = m.get("outcomePrices")
        if isinstance(prices_raw, str):
            try:
                prices_raw = json.loads(prices_raw)
            except ValueError:
                prices_raw = None
        if not isinstance(prices_raw, list) or len(prices_raw) != 2:
            continue
        p_yes = _fnum(prices_raw[0], 5)
        p_no = _fnum(prices_raw[1], 5)
        if p_yes is None or p_no is None or p_yes <= 0 or p_no <= 0:
            continue
        liq = _fnum(m.get("liquidityNum") if m.get("liquidityNum") is not None else m.get("liquidity"), 2) or 0.0
        vol24 = _fnum(m.get("volume24hr"), 2) or 0.0
        scanned += 1
        prob_sum = round(p_yes + p_no, 5)
        edge_bp = round((1.0 - prob_sum) * 10_000.0, 1)

        if prob_sum < 0.996 and liq >= 5_000.0:
            dutch_books.append({
                "id": f"POLY_DB_{str(m.get('id') or scanned)}",
                "vector": "PREDICTION_DUTCH_BOOK",
                "venue": "Polymarket",
                "question": question,
                "yes_px": p_yes,
                "no_px": p_no,
                "sum_px": prob_sum,
                "gross_arb_bp": edge_bp,
                "liquidity_usd": liq,
                "volume_24h_usd": vol24,
                "provenance": PROVENANCE_TIER,
            })
        elif liq >= 25_000.0 and vol24 >= 20_000.0:
            catalysts.append({
                "id": f"POLY_CAT_{str(m.get('id') or scanned)}",
                "vector": "PREDICTION_CATALYST",
                "venue": "Polymarket",
                "question": question,
                "yes_px": p_yes,
                "no_px": p_no,
                "sum_px": prob_sum,
                "liquidity_usd": liq,
                "volume_24h_usd": vol24,
                "provenance": PROVENANCE_TIER,
            })

    dutch_books.sort(key=lambda r: (-r["gross_arb_bp"], -r["liquidity_usd"]))
    catalysts.sort(key=lambda r: (-r["volume_24h_usd"], -r["liquidity_usd"]))
    return {
        "ok": True,
        "markets_scanned": scanned,
        "dutch_book_opps": dutch_books[:8],
        "active_catalysts": catalysts[:8],
    }


def parse_hl_predicted_cross_venue(raw_pred: Any) -> Dict[str, Any]:
    """Parse Hyperliquid public `predictedFundings` (HL 1h vs BinPerp 8h vs BybitPerp 8h) with exact interval normalization."""
    if not isinstance(raw_pred, list):
        return {"ok": False, "pairs_scanned": 0, "spreads": []}
    spreads: List[Dict[str, Any]] = []
    scanned = 0
    for row in raw_pred:
        if not isinstance(row, list) or len(row) < 2:
            continue
        coin = str(row[0] or "").strip()
        venues_list = row[1]
        if not coin or not isinstance(venues_list, list):
            continue
        ann_by_venue: Dict[str, float] = {}
        iv_by_venue: Dict[str, float] = {}
        for v_item in venues_list:
            if not isinstance(v_item, list) or len(v_item) < 2:
                continue
            vname = str(v_item[0] or "").strip()
            vdata = v_item[1]
            if not isinstance(vdata, Mapping):
                continue
            rate = _fnum(vdata.get("fundingRate"), 10)
            iv_h = _fnum(vdata.get("fundingIntervalHours"), 2)
            if rate is None:
                continue
            if iv_h is None or iv_h <= 0:
                iv_h = 1.0 if vname == "HlPerp" else 8.0
            ann_by_venue[vname] = round(rate * (24.0 / iv_h) * 365.0 * 100.0, 2)
            iv_by_venue[vname] = iv_h
        if "HlPerp" not in ann_by_venue:
            continue
        hl_ann = ann_by_venue["HlPerp"]
        for ext_key, ext_lbl in (("BinPerp", "Binance"), ("BybitPerp", "Bybit")):
            if ext_key not in ann_by_venue:
                continue
            scanned += 1
            ext_ann = ann_by_venue[ext_key]
            spread = round(hl_ann - ext_ann, 2)
            if abs(spread) >= 12.0:
                daily_bp = abs(spread) * 100.0 / 365.0
                be_days = round(27.0 / max(0.01, daily_bp), 2)
                spreads.append({
                    "id": f"XARB_{coin}_HL_{ext_lbl.upper()}",
                    "vector": "CROSS_VENUE_FUNDING_ARB",
                    "symbol": coin,
                    "venues": ["Hyperliquid", ext_lbl],
                    "hl_ann_pct": hl_ann,
                    "ext_venue": ext_lbl,
                    "ext_ann_pct": ext_ann,
                    "ext_interval_h": iv_by_venue[ext_key],
                    "spread_ann_pct": spread,
                    "action": f"SHORT HL / LONG {ext_lbl.upper()}" if spread > 0 else f"LONG HL / SHORT {ext_lbl.upper()}",
                    "breakeven_days": be_days,
                    "provenance": PROVENANCE_TIER,
                })
    spreads.sort(key=lambda r: (-abs(r["spread_ann_pct"]), r["breakeven_days"]))
    return {"ok": True, "pairs_scanned": scanned, "spreads": spreads[:12]}


def parse_hl_spot_perp_basis(spot_meta_and_ctxs: Any, perp_meta_and_ctxs: Any) -> Dict[str, Any]:
    """Compare live Hyperliquid native spot mid vs perp mark for cash-and-carry basis spreads."""
    if not isinstance(spot_meta_and_ctxs, list) or len(spot_meta_and_ctxs) < 2:
        return {"ok": False, "pairs_scanned": 0, "basis_opps": []}
    if not isinstance(perp_meta_and_ctxs, list) or len(perp_meta_and_ctxs) < 2:
        return {"ok": False, "pairs_scanned": 0, "basis_opps": []}

    perp_map: Dict[str, Tuple[float, float]] = {}
    p_univ = perp_meta_and_ctxs[0].get("universe") if isinstance(perp_meta_and_ctxs[0], Mapping) else []
    p_ctxs = perp_meta_and_ctxs[1] if isinstance(perp_meta_and_ctxs[1], list) else []
    for item, ctx in zip(p_univ or [], p_ctxs):
        if not isinstance(item, Mapping) or not isinstance(ctx, Mapping):
            continue
        coin = str(item.get("name") or "").strip().upper()
        mpx = _fnum(ctx.get("markPx"), 8)
        f1h = _fnum(ctx.get("funding"), 10) or 0.0
        if coin and mpx and mpx > 0:
            perp_map[coin] = (mpx, f1h)

    s_meta = spot_meta_and_ctxs[0] if isinstance(spot_meta_and_ctxs[0], Mapping) else {}
    s_ctxs = spot_meta_and_ctxs[1] if isinstance(spot_meta_and_ctxs[1], list) else []
    tokens_by_idx: Dict[int, str] = {}
    for tok in (s_meta.get("tokens") or []):
        if isinstance(tok, Mapping) and isinstance(tok.get("index"), int):
            tokens_by_idx[tok["index"]] = str(tok.get("name") or "").strip().upper()

    # Map wrapped spot tickers (UBTC->BTC, UETH->ETH, USOL->SOL, etc.) to native perp
    alias = {"UBTC": "BTC", "UETH": "ETH", "USOL": "SOL", "UFART": "FARTCOIN"}
    opps: List[Dict[str, Any]] = []
    scanned = 0
    for item, ctx in zip((s_meta.get("universe") or []), s_ctxs):
        if not isinstance(item, Mapping) or not isinstance(ctx, Mapping):
            continue
        toks = item.get("tokens")
        if not isinstance(toks, list) or len(toks) < 2:
            continue
        base_raw = tokens_by_idx.get(toks[0], "")
        quote_raw = tokens_by_idx.get(toks[1], "")
        if quote_raw != "USDC":
            continue
        perp_coin = alias.get(base_raw, base_raw)
        if perp_coin not in perp_map:
            continue
        spot_px = _fnum(ctx.get("markPx") if ctx.get("markPx") is not None else ctx.get("midPx"), 8)
        vol = _fnum(ctx.get("dayNtlVlm"), 2) or 0.0
        if not spot_px or spot_px <= 0 or vol < 250_000.0:
            continue
        perp_px, f1h = perp_map[perp_coin]
        basis_bp = round(((perp_px - spot_px) / spot_px) * 10_000.0, 2)
        ann_fund = round(f1h * 24.0 * 365.0 * 100.0, 2)
        scanned += 1
        if abs(basis_bp) >= 6.0 or abs(ann_fund) >= 15.0:
            opps.append({
                "id": f"HL_SPOT_PERP_{perp_coin}",
                "vector": "HL_SPOT_PERP_BASIS",
                "venue": "Hyperliquid",
                "symbol": perp_coin,
                "spot_symbol": base_raw,
                "spot_px": spot_px,
                "perp_px": perp_px,
                "basis_bp": basis_bp,
                "funding_ann_pct": ann_fund,
                "direction": "LONG SPOT / SHORT PERP" if (basis_bp >= 0 and ann_fund >= 0) else "SHORT SPOT / LONG PERP",
                "day_volume_usd": vol,
                "provenance": PROVENANCE_TIER,
            })
    opps.sort(key=lambda r: (-abs(r["basis_bp"]), -r["day_volume_usd"]))
    return {"ok": True, "pairs_scanned": scanned, "basis_opps": opps[:10]}


def parse_hyperevm_rpc_health(block_resp: Any, gas_resp: Any) -> Dict[str, Any]:
    """Parse HyperEVM public JSON-RPC block height & gas price (read-only, zero keys)."""
    def _hex_int(resp: Any) -> Optional[int]:
        if isinstance(resp, Mapping) and isinstance(resp.get("result"), str) and resp["result"].startswith("0x"):
            try:
                return int(resp["result"], 16)
            except ValueError:
                return None
        return None
    blk = _hex_int(block_resp)
    gas_wei = _hex_int(gas_resp)
    if blk is None:
        return {"ok": False, "block_number": None, "gas_gwei": None}
    gas_gwei = round(gas_wei / 1e9, 4) if gas_wei is not None else None
    return {"ok": True, "chain": "HyperEVM", "block_number": blk, "gas_gwei": gas_gwei, "provenance": PROVENANCE_TIER}


def parse_solana_dex_dispersion(raw_dex: Any) -> Dict[str, Any]:
    """Scan public Solana DEX pools (Raydium / Orca / Meteora / PumpSwap) for cross-AMM atomic spread bps."""
    pairs = raw_dex.get("pairs") if isinstance(raw_dex, Mapping) else None
    if not isinstance(pairs, list):
        return {"ok": False, "pools_scanned": 0, "arb_opps": []}

    by_token: Dict[str, List[Dict[str, Any]]] = {}
    scanned = 0
    for p in pairs:
        if not isinstance(p, Mapping) or str(p.get("chainId") or "").lower() != "solana":
            continue
        base = p.get("baseToken") if isinstance(p.get("baseToken"), Mapping) else {}
        sym = str(base.get("symbol") or "").strip().upper()
        dex = str(p.get("dexId") or "").strip().lower()
        px = _fnum(p.get("priceUsd"), 8)
        liq_d = p.get("liquidity") if isinstance(p.get("liquidity"), Mapping) else {}
        liq = _fnum(liq_d.get("usd"), 2) or 0.0
        vol_d = p.get("volume") if isinstance(p.get("volume"), Mapping) else {}
        vol24 = _fnum(vol_d.get("h24"), 2) or 0.0
        if not sym or not dex or not px or px <= 0 or liq < 250_000.0:
            continue
        scanned += 1
        by_token.setdefault(sym, []).append({"dex": dex, "px": px, "liq": liq, "vol24": vol24})

    opps: List[Dict[str, Any]] = []
    for sym, pools in by_token.items():
        if len(pools) < 2:
            continue
        pools.sort(key=lambda x: x["px"])
        lo, hi = pools[0], pools[-1]
        if lo["dex"] == hi["dex"] or lo["px"] <= 0:
            continue
        spread_bp = round(((hi["px"] - lo["px"]) / lo["px"]) * 10_000.0, 2)
        # Filter obvious stale/outlier pools (>500bp) and require >8bp gross spread for atomic Kamino+Jito hurdle
        if 8.0 <= spread_bp <= 500.0:
            opps.append({
                "id": f"SOL_ARB_{sym}_{lo['dex']}_{hi['dex']}",
                "vector": "SOLANA_ATOMIC_DEX_ARB",
                "venue": "Solana Jito",
                "symbol": sym,
                "buy_dex": lo["dex"],
                "sell_dex": hi["dex"],
                "buy_px": lo["px"],
                "sell_px": hi["px"],
                "spread_bp": spread_bp,
                "min_pool_liq_usd": min(lo["liq"], hi["liq"]),
                "direction": f"BUY {lo['dex'].upper()} / SELL {hi['dex'].upper()}",
                "provenance": PROVENANCE_TIER,
            })
    opps.sort(key=lambda r: (-r["spread_bp"], -r["min_pool_liq_usd"]))
    return {"ok": True, "pools_scanned": scanned, "arb_opps": opps[:8]}


def run_live_edge_scan(
    root: Path,
    *,
    write: bool = True,
    live: bool = False,
    timeout_s: float = 10.0,
    http_get: Callable[[str, float], Any] = _http_get_json,
    http_post: Callable[[str, Mapping[str, Any], float], Any] = _http_post_json,
) -> Dict[str, Any]:
    """Execute read-only public live edge scan across Hyperliquid, HyperEVM, Binance/Bybit, Solana DEX & Polymarket."""
    if live:
        raise PermissionError("CONSTITUTIONAL_GUARD: live_edge_scanner is READ_ONLY (LIVE_ORDER_CAPABLE=False).")

    now_dt = datetime.now(timezone.utc)
    as_of_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    errors: Dict[str, str] = {}

    # 1. Hyperliquid public metaAndAssetCtxs + spotMetaAndAssetCtxs
    raw_hl: Any = None
    hl_res: Dict[str, Any] = {"ok": False, "markets_scanned": 0, "funding_opps": [], "oracle_dislocations": [], "hl_funding_ann_pct": {}}
    try:
        raw_hl = http_post("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"}, timeout_s)
        hl_res = parse_hyperliquid_opportunities(raw_hl)
    except Exception as exc:
        errors["hyperliquid"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    hl_spot_res: Dict[str, Any] = {"ok": False, "pairs_scanned": 0, "basis_opps": []}
    if hl_res.get("ok"):
        try:
            raw_spot = http_post("https://api.hyperliquid.xyz/info", {"type": "spotMetaAndAssetCtxs"}, timeout_s)
            hl_spot_res = parse_hl_spot_perp_basis(raw_spot, raw_hl)
        except Exception as exc:
            errors["hl_spot_basis"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # 2. Cross-Venue Funding Arb: HL predictedFundings (HL vs BinPerp vs BybitPerp), fallback Bybit REST
    xarb_res: Dict[str, Any] = {"ok": False, "pairs_scanned": 0, "spreads": []}
    try:
        raw_pred = http_post("https://api.hyperliquid.xyz/info", {"type": "predictedFundings"}, timeout_s)
        xarb_res = parse_hl_predicted_cross_venue(raw_pred)
    except Exception as exc:
        errors["hl_predicted_cross_arb"] = f"{type(exc).__name__}:{str(exc)[:120]}"
    if (not xarb_res.get("ok") or not xarb_res.get("spreads")) and hl_res.get("ok"):
        try:
            raw_byb = http_get("https://api.bybit.com/v5/market/tickers?category=linear", timeout_s)
            byb_parsed = parse_cross_venue_funding_arb(hl_res.get("hl_funding_ann_pct", {}), raw_byb)
            if byb_parsed.get("ok"):
                xarb_res = byb_parsed
        except Exception as exc:
            errors["bybit_cross_arb"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # 3. HyperEVM Public JSON-RPC health (block height + gas gwei, zero keys)
    hevm_res: Dict[str, Any] = {"ok": False, "block_number": None, "gas_gwei": None}
    try:
        blk_r = http_post("https://rpc.hyperliquid.xyz/evm", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}, timeout_s)
        gas_r = http_post("https://rpc.hyperliquid.xyz/evm", {"jsonrpc": "2.0", "id": 2, "method": "eth_gasPrice", "params": []}, timeout_s)
        hevm_res = parse_hyperevm_rpc_health(blk_r, gas_r)
    except Exception as exc:
        errors["hyperevm_rpc"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # 4. Solana Public DEX Cross-AMM Dispersion (SOL, JUP, BONK, WIF, RAY)
    sol_res: Dict[str, Any] = {"ok": False, "pools_scanned": 0, "arb_opps": []}
    sol_mints = (
        "So11111111111111111111111111111111111111112,"
        "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN,"
        "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263,"
        "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"
    )
    try:
        raw_sol = http_get(f"https://api.dexscreener.com/latest/dex/tokens/{sol_mints}", timeout_s)
        sol_res = parse_solana_dex_dispersion(raw_sol)
    except Exception as exc:
        errors["solana_dex_arb"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # 5. Polymarket public Gamma markets -> Dutch-book & high-volume catalysts
    poly_res: Dict[str, Any] = {"ok": False, "markets_scanned": 0, "dutch_book_opps": [], "active_catalysts": []}
    try:
        raw_poly = http_get(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false&limit=60&order=volume24hr&ascending=false",
            timeout_s,
        )
        poly_res = parse_polymarket_opportunities(raw_poly)
    except Exception as exc:
        errors["polymarket"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # 6. On-Chain HyperEVM / Base / Arbitrum / Solana Flashloan & MEV Scanner (read-only public RPC/REST)
    onchain_mev: Dict[str, Any] = {"available": False, "top_atomic_opportunities": [], "hyperevm_vs_hypercore_arbs": [], "defi_liquidation_oev_radar": [], "counts": {}}
    bubblemap_alpha: Dict[str, Any] = {"available": False, "extraction_targets": [], "rug_vetoes": [], "vetoed_hl_symbols": [], "counts": {}}
    if http_get is _http_get_json and http_post is _http_post_json:
        try:
            from apex.fund.onchain_mev_scanner import run_onchain_mev_scan
            _mev = run_onchain_mev_scan(root, write=write, live=False, timeout_s=min(timeout_s, 8.0))
            onchain_mev = {
                "available": True,
                "as_of_utc": _mev.get("as_of_utc"),
                "hyperevm_chain": _mev.get("hyperevm_chain") or {},
                "counts": _mev.get("counts") or {},
                "top_atomic_opportunities": (_mev.get("top_atomic_opportunities") or [])[:12],
                "hyperevm_vs_hypercore_arbs": (_mev.get("hyperevm_vs_hypercore_arbs") or [])[:8],
                "defi_liquidation_oev_radar": _mev.get("defi_liquidation_oev_radar") or [],
            }
        except Exception as exc:
            errors["onchain_mev"] = f"{type(exc).__name__}:{str(exc)[:120]}"
        try:
            from apex.fund.bubblemap_cluster_alpha import run_bubblemap_cluster_scan
            _bm = run_bubblemap_cluster_scan(root, write=write, live=False, timeout_s=min(timeout_s, 8.0))
            bubblemap_alpha = {
                "available": bool(_bm.get("source_ok")),
                "as_of_utc": _bm.get("as_of_utc"),
                "counts": _bm.get("counts") or {},
                "extraction_targets": (_bm.get("extraction_targets") or [])[:10],
                "rug_vetoes": (_bm.get("rug_vetoes") or [])[:8],
                "vetoed_hl_symbols": _bm.get("vetoed_hl_symbols") or [],
            }
        except Exception as exc:
            errors["bubblemap_alpha"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    total_live_signals = (
        len(hl_res.get("funding_opps", []))
        + len(hl_res.get("oracle_dislocations", []))
        + len(hl_spot_res.get("basis_opps", []))
        + len(xarb_res.get("spreads", []))
        + len(sol_res.get("arb_opps", []))
        + len(poly_res.get("dutch_book_opps", []))
        + len(poly_res.get("active_catalysts", []))
        + len(onchain_mev.get("top_atomic_opportunities", []))
        + len(bubblemap_alpha.get("extraction_targets", []))
    )

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "engine_role": ENGINE_ROLE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": False,
        "api_keys_used": False,
        "fee_schedule_verified": False,
        "as_of_utc": as_of_utc,
        "total_live_signals": total_live_signals,
        "sources_ok": {
            "hyperliquid": bool(hl_res.get("ok")),
            "hl_spot_basis": bool(hl_spot_res.get("ok")),
            "bybit_cross_arb": bool(xarb_res.get("ok")),
            "hyperevm_rpc": bool(hevm_res.get("ok")),
            "solana_dex_arb": bool(sol_res.get("ok")),
            "polymarket": bool(poly_res.get("ok")),
            "onchain_mev": bool(onchain_mev.get("available")),
        },
        "counts": {
            "hl_markets_scanned": int(hl_res.get("markets_scanned") or 0),
            "hl_funding_opps": len(hl_res.get("funding_opps", [])),
            "hl_oracle_dislocations": len(hl_res.get("oracle_dislocations", [])),
            "hl_spot_perp_pairs": int(hl_spot_res.get("pairs_scanned") or 0),
            "hl_spot_perp_basis_opps": len(hl_spot_res.get("basis_opps", [])),
            "cross_venue_pairs_scanned": int(xarb_res.get("pairs_scanned") or 0),
            "cross_venue_spreads": len(xarb_res.get("spreads", [])),
            "solana_pools_scanned": int(sol_res.get("pools_scanned") or 0),
            "solana_dex_arbs": len(sol_res.get("arb_opps", [])),
            "polymarket_scanned": int(poly_res.get("markets_scanned") or 0),
            "polymarket_dutch_book": len(poly_res.get("dutch_book_opps", [])),
            "polymarket_catalysts": len(poly_res.get("active_catalysts", [])),
            "onchain_mev_candidates": int((onchain_mev.get("counts") or {}).get("total_candidates") or 0),
            "onchain_mev_executable_now": int((onchain_mev.get("counts") or {}).get("executable_atomic_now") or 0),
        },
        "hyperevm_rpc": hevm_res,
        "hyperliquid_funding_opps": hl_res.get("funding_opps", []),
        "hyperliquid_oracle_dislocations": hl_res.get("oracle_dislocations", []),
        "hyperliquid_spot_perp_basis": hl_spot_res.get("basis_opps", []),
        "cross_venue_funding_spreads": xarb_res.get("spreads", []),
        "solana_dex_arbs": sol_res.get("arb_opps", []),
        "polymarket_dutch_book": poly_res.get("dutch_book_opps", []),
        "polymarket_catalysts": poly_res.get("active_catalysts", []),
        "onchain_mev": onchain_mev,
        "bubblemap_alpha": bubblemap_alpha,
        "errors": errors,
    }
    out["payload_sha256_16"] = hashlib.sha256(dumps_strict_json(out).encode("utf-8")).hexdigest()[:16]

    if write:
        root_p = Path(root).resolve()
        out_dir = root_p / DEFAULT_SUBDIR
        _assert_safe_dir(root_p, out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        latest_p = out_dir / "latest.json"
        _assert_safe_dir(root_p, latest_p)
        tmp = latest_p.with_name(f".latest.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            data = dumps_strict_json(out, indent=2) + "\n"
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            replace_retry(tmp, latest_p)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return out
