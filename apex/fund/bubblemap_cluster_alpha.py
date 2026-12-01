"""APEX Wave 24.5 — On-Chain Bubblemap Holder-Cluster, Cabal/Bundle Rug-Shield & Launch Extraction Engine.

Formal Specification (`docs/GROUND_TRUTH.md` §0, §1, §2, §4, §6):
================================================================================
1. Strictly Read-Only Intelligence Engine (`EXECUTION_MODE = "PAPER_SHADOW_ONLY"`, `ENGINE_ROLE = "READ_ONLY_CLUSTER_INTELLIGENCE"`,
   `LIVE_ORDER_CAPABLE = False`, `API_KEYS_USED = False`):
   - Connects read-only to the owner's Bubloo Solana Cluster & Launch Engine
     (`APEX_BUBLOO_URL`, default `https://164.92.253.117`) and public Hyperliquid / DexScreener
     telemetry. All external text is sanitized strictly as untrusted data (never executed).
   - Never signs transactions, never holds private keys, never writes to `state/mainnet/*`.
2. Pure Deterministic Graph Clustering (`compute_wallet_clusters`):
   - Exact Union-Find (Disjoint Set Union) community detector over any wallet holder set
     `[(address, supply_pct), ...]` and transfer / funding / bundle / relay edges `[(src, dst, kind), ...]`.
   - Computes exact:
       * `max_cluster_pct`      — largest connected wallet cluster % of total supply
       * `total_clustered_pct`  — sum of supply across all multi-wallet clusters (`size >= 2`)
       * `top10_supply_pct`     — raw top-10 wallet share
       * `hhi_index`            — Herfindahl-Hirschman Index `sum((s_i)^2)` on `[0, 10_000]`
       * `cabal_risk_score`     — bounded `[0, 100]` composite risk combining clustered supply,
                                  active mint/freeze authorities, bundle links, and thin liquidity
3. Actionable Extraction & Rug-Shield Signals:
   - `RUG_SHIELD_VETO`: Active `mintAuthority` or `freezeAuthority`, OR `max_cluster_pct >= 25%`,
     OR `cabal_risk_score >= 65` -> blocks ALL longs across the APEX execution book.
   - `CABAL_CLUSTER_DUMP_SHORT`: High insider/cluster concentration (`cabal_risk_score >= 55`
     or extreme blow-off `change1h >= +25%` / `change24h >= +80%` on thin liquidity) on a
     Hyperliquid-perp-listed Solana token -> short distribution top on HL Perp.
   - `LAUNCH_VELOCITY_EXTRACTION`: Verified renounced authorities (`mintAuthority=None`,
     `freezeAuthority=None`), deep liquidity (`>= $15,000`), high organic volume velocity
     (`vol / liq >= 2.5x`), low cabal risk (`< 45`) -> tactical velocity extraction with
     50% scale-out & Chandelier trailing profit-take.
4. Strict RFC-8259 JSON (`allow_nan=False`, `-0.0 -> 0.0`) written atomically to
   `state/paper/bubblemap_alpha/latest.json`.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib import request as urlrequest

from apex.fsutil import replace_retry

SCHEMA_VERSION: str = "APEX_BUBBLEMAP_CLUSTER_ALPHA_V1"
ENGINE_ID: str = "bubblemap_cluster_alpha"
ENGINE_VERSION: str = "24.5.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
# What this engine does inside the paper/shadow tier (it never sends orders).
ENGINE_ROLE: str = "READ_ONLY_CLUSTER_INTELLIGENCE"
PROVENANCE_TIER: str = "LIVE_ONCHAIN_BUBBLEMAP_SCAN"
LIVE_ORDER_CAPABLE: bool = False
API_KEYS_USED: bool = False
DEFAULT_SUBDIR: str = "state/paper/bubblemap_alpha"
USER_AGENT: str = "APEX-BubbleClusterAlpha/1.0"
BUBLOO_BASE_URL: str = os.environ.get("APEX_BUBLOO_URL", "https://164.92.253.117").rstrip("/")

# Major Solana-native tokens that also have live Hyperliquid Perpetuals (allowing real SHORTING of cabal dumps!)
HL_SOLANA_PERP_MINTS: Tuple[Tuple[str, str], ...] = (
    ("WIF", "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"),
    ("FARTCOIN", "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"),
    ("JUP", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"),
    ("BONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"),
    ("POPCAT", "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"),
    ("PENGU", "2zMMhcVQEXDtdE4vsFS7S7D5oUodfJHE8vd1gnBouauv"),
    ("TRUMP", "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN"),
    ("PNUT", "2qEHjDLDLbuBgRYvsxhc5D6uDWAivNFZGan56P1tpump"),
    ("SPX", "J3NKxxXZcnNiMjKw9hYb2K4LUxgwB6t1FtPtQVsv3KFr"),
)

_SAFE_STR_RE = re.compile(r"[^A-Za-z0-9 _.\-/:()+%$#]")


def _clean_text(val: Any, max_len: int = 40) -> str:
    s = _SAFE_STR_RE.sub("", str(val or "").strip())
    return s[:max_len]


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


def _bubloo_get_json(url: str, timeout_s: float = 8.0) -> Any:
    ctx = ssl.create_default_context()
    # Owner's self-hosted IP endpoint uses a direct IP TLS certificate
    if BUBLOO_BASE_URL and url.startswith(BUBLOO_BASE_URL):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    req = urlrequest.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Connection": "close"},
        method="GET",
    )
    with urlrequest.urlopen(req, timeout=timeout_s, context=ctx if url.startswith("https") else None) as resp:
        return json.loads(resp.read(4_000_000).decode("utf-8", errors="replace"))


# ---------------------------------------------------------------------------
# Pure Deterministic Wallet-Cluster Graph Engine (Union-Find + HHI + Cabal Score)
# ---------------------------------------------------------------------------
def compute_wallet_clusters(
    holders: Sequence[Mapping[str, Any]],
    edges: Sequence[Mapping[str, Any]],
    *,
    mint_authority_active: bool = False,
    freeze_authority_active: bool = False,
    liquidity_usd: float = 100_000.0,
) -> Dict[str, Any]:
    """Deterministic Union-Find connected-components cluster & cabal risk analyzer.

    Input:
      - `holders`: `[{"address": str, "pct": float, "label"?: str}, ...]`
      - `edges`: `[{"src": str, "dst": str, "kind": "transfer"|"bundle"|"funding"|"relay"}, ...]`
    """
    pct_by_addr: Dict[str, float] = {}
    label_by_addr: Dict[str, str] = {}
    for h in holders:
        if not isinstance(h, Mapping):
            continue
        addr = _clean_text(h.get("address") or h.get("owner") or h.get("wallet"), 64)
        pct = _fnum(h.get("pct") if h.get("pct") is not None else h.get("sharePct"), 4)
        if not addr or pct is None or pct < 0.0:
            continue
        pct_by_addr[addr] = min(100.0, pct)
        lbl = _clean_text(h.get("label") or "", 24)
        if lbl:
            label_by_addr[addr] = lbl

    parent: Dict[str, str] = {a: a for a in pct_by_addr}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    valid_edges: List[Dict[str, str]] = []
    bundle_edges = 0
    relay_edges = 0
    for e in edges:
        if not isinstance(e, Mapping):
            continue
        src = _clean_text(e.get("src") or e.get("from") or e.get("source"), 64)
        dst = _clean_text(e.get("dst") or e.get("to") or e.get("target"), 64)
        kind = _clean_text(e.get("kind") or e.get("type") or "transfer", 16).lower()
        if not src or not dst or src == dst:
            continue
        if src not in parent:
            parent[src] = src
            pct_by_addr.setdefault(src, 0.0)
        if dst not in parent:
            parent[dst] = dst
            pct_by_addr.setdefault(dst, 0.0)
        union(src, dst)
        valid_edges.append({"src": src, "dst": dst, "kind": kind})
        if "bundle" in kind:
            bundle_edges += 1
        elif "relay" in kind or "seed" in kind or "fund" in kind:
            relay_edges += 1

    groups: Dict[str, List[str]] = {}
    for addr in sorted(pct_by_addr):
        groups.setdefault(find(addr), []).append(addr)

    clusters: List[Dict[str, Any]] = []
    for root_addr, members in groups.items():
        if len(members) < 2:
            continue
        tot_pct = round(sum(pct_by_addr.get(m, 0.0) for m in members), 3)
        clusters.append({
            "cluster_id": f"CL_{root_addr[:8]}",
            "wallet_count": len(members),
            "supply_pct": tot_pct,
            "members": members[:12],
        })
    clusters.sort(key=lambda c: (-c["supply_pct"], -c["wallet_count"], c["cluster_id"]))

    sorted_shares = sorted(pct_by_addr.values(), reverse=True)
    top10_pct = round(sum(sorted_shares[:10]), 3)
    hhi = round(sum(s * s for s in sorted_shares), 1)
    max_cluster_pct = clusters[0]["supply_pct"] if clusters else 0.0
    total_clustered_pct = round(sum(c["supply_pct"] for c in clusters), 3)

    # Composite Cabal / Rug Risk Score [0..100]
    risk = 0.0
    risk += min(45.0, max_cluster_pct * 1.5)
    risk += min(20.0, max(0.0, top10_pct - 20.0) * 0.6)
    if mint_authority_active:
        risk += 35.0
    if freeze_authority_active:
        risk += 35.0
    if bundle_edges >= 1:
        risk += min(18.0, bundle_edges * 5.0)
    if relay_edges >= 1:
        risk += min(14.0, relay_edges * 4.0)
    if liquidity_usd < 15_000.0:
        risk += 15.0
    cabal_risk_score = round(min(100.0, max(0.0, risk)), 1)

    if mint_authority_active or freeze_authority_active or max_cluster_pct >= 25.0 or cabal_risk_score >= 65.0:
        verdict = "RUG_SHIELD_VETO"
    elif max_cluster_pct >= 14.0 or cabal_risk_score >= 45.0:
        verdict = "ELEVATED_CABAL_WATCH"
    else:
        verdict = "CLEAN_ORGANIC_SUPPLY"

    # Build top 24 nodes for native HTML5 canvas Bubblemap visualization
    cluster_of_addr: Dict[str, int] = {}
    for idx, cl in enumerate(clusters, start=1):
        for m in cl["members"]:
            cluster_of_addr[m] = idx
    top_addrs = sorted(pct_by_addr.keys(), key=lambda a: (-pct_by_addr[a], a))[:24]
    nodes = [
        {
            "id": a,
            "short": f"{a[:4]}..{a[-4:]}" if len(a) > 10 else a,
            "pct": round(pct_by_addr[a], 3),
            "cluster": cluster_of_addr.get(a, 0),
            "label": label_by_addr.get(a, ""),
        }
        for a in top_addrs
    ]
    top_set = set(top_addrs)
    vis_edges = [e for e in valid_edges if e["src"] in top_set and e["dst"] in top_set][:40]

    return {
        "holders_analyzed": len(pct_by_addr),
        "edges_analyzed": len(valid_edges),
        "bundle_edges": bundle_edges,
        "relay_edges": relay_edges,
        "cluster_count": len(clusters),
        "max_cluster_pct": max_cluster_pct,
        "total_clustered_pct": total_clustered_pct,
        "top10_supply_pct": top10_pct,
        "hhi_index": hhi,
        "cabal_risk_score": cabal_risk_score,
        "verdict": verdict,
        "clusters": clusters[:8],
        "graph": {"nodes": nodes, "edges": vis_edges},
    }


def _is_valid_authority_payload(payload: Any) -> bool:
    """Return True only when an authority RPC response explicitly verifies mint & freeze authorities."""
    return (
        isinstance(payload, Mapping)
        and not payload.get("error")
        and "mintAuthority" in payload
        and "freezeAuthority" in payload
    )


def parse_bubloo_launches(
    raw_payload: Any,
    authorities_by_mint: Optional[Mapping[str, Mapping[str, Any]]] = None,
    *,
    min_vol_usd: float = 15_000.0,
    min_liq_usd: float = 10_000.0,
) -> Dict[str, Any]:
    """Screen live Bubloo Solana launches for clean high-velocity extractions vs rug/cabal traps."""
    launches = raw_payload.get("launches") if isinstance(raw_payload, Mapping) else (raw_payload if isinstance(raw_payload, list) else [])
    if not isinstance(launches, list):
        return {"ok": False, "launches_scanned": 0, "liquid_count": 0, "extraction_targets": [], "rug_vetoes": []}

    auth_map = authorities_by_mint or {}
    extraction_targets: List[Dict[str, Any]] = []
    rug_vetoes: List[Dict[str, Any]] = []
    liquid_count = 0

    for row in launches:
        if not isinstance(row, Mapping):
            continue
        mint = _clean_text(row.get("mint"), 64)
        sym = _clean_text(row.get("symbol") or row.get("name"), 20).upper()
        dex = _clean_text(row.get("dex"), 24)
        vol = _fnum(row.get("volume"), 2) or 0.0
        liq = _fnum(row.get("liquidity"), 2) or 0.0
        mcap = _fnum(row.get("marketCap"), 2) or 0.0
        px = _fnum(row.get("priceUsd"), 10) or 0.0
        ch5m = _fnum(row.get("change5m"), 2)
        ch1h = _fnum(row.get("change1h"), 2)
        ch24h = _fnum(row.get("change24h"), 2)
        tx24 = int(row.get("transactions24h") or 0) if not isinstance(row.get("transactions24h"), bool) else 0
        if not mint or not sym or px <= 0.0:
            continue
        if vol < min_vol_usd or liq < min_liq_usd:
            continue
        liquid_count += 1

        vol_liq_ratio = round(vol / max(1.0, liq), 2)
        liq_mcap_pct = round((liq / mcap) * 100.0, 2) if mcap > 0.0 else None

        auth_raw = auth_map.get(mint)
        authorities_checked = _is_valid_authority_payload(auth_raw)
        auth = auth_raw if authorities_checked and isinstance(auth_raw, Mapping) else {}
        mint_auth_on = bool(auth.get("mintAuthority"))
        freeze_auth_on = bool(auth.get("freezeAuthority"))
        token2022 = bool(auth.get("token2022"))

        # Risk scoring for launch-velocity extraction vs rug/blow-off distribution (fail closed on unverified authorities!)
        risk = 18.0
        reasons: List[str] = []
        if not authorities_checked:
            risk += 45.0
            reasons.append("AUTHORITIES_UNVERIFIED")
        if mint_auth_on:
            risk += 45.0
            reasons.append("MINT_AUTH_ACTIVE")
        if freeze_auth_on:
            risk += 45.0
            reasons.append("FREEZE_AUTH_ACTIVE")
        if token2022:
            risk += 12.0
            reasons.append("TOKEN_2022_HOOKS")
        if liq < 20_000.0:
            risk += 16.0
            reasons.append("THIN_LIQ")
        if ch24h is not None and ch24h >= 250.0:
            risk += 24.0
            reasons.append("PARABOLIC_BLOWOFF")
        if liq_mcap_pct is not None and liq_mcap_pct < 5.0:
            risk += 20.0
            reasons.append("LOW_LIQ_MCAP_RATIO")
        risk = round(min(100.0, max(0.0, risk)), 1)

        if (not authorities_checked) or mint_auth_on or freeze_auth_on or risk >= 62.0:
            signal = "RUG_SHIELD_VETO"
        elif vol_liq_ratio >= 3.0 and liq >= 20_000.0 and risk < 42.0:
            signal = "LAUNCH_VELOCITY_EXTRACTION"
        elif ch1h is not None and ch1h >= 30.0 and risk >= 42.0:
            signal = "BLOWOFF_DISTRIBUTION_FADE"
        else:
            signal = "CLUSTER_MONITOR"

        rec = {
            "mint": mint,
            "symbol": sym,
            "dex": dex,
            "price_usd": px,
            "volume_usd": vol,
            "liquidity_usd": liq,
            "market_cap_usd": mcap,
            "vol_liq_ratio": vol_liq_ratio,
            "liq_mcap_pct": liq_mcap_pct,
            "change_5m_pct": ch5m,
            "change_1h_pct": ch1h,
            "change_24h_pct": ch24h,
            "tx_24h": tx24,
            "authorities_checked": authorities_checked,
            "mint_authority_active": mint_auth_on,
            "freeze_authority_active": freeze_auth_on,
            "token2022": token2022,
            "cabal_risk_score": risk,
            "risk_flags": reasons,
            "signal": signal,
            "extraction_plan": (
                "VETO_NO_LONG"
                if signal == "RUG_SHIELD_VETO"
                else (
                    "SCALE_OUT_50PCT_AT_+15%_TRAIL_5%"
                    if signal == "LAUNCH_VELOCITY_EXTRACTION"
                    else "FADE_DISTRIBUTION_ON_PERP_OR_AVOID"
                )
            ),
            "provenance": PROVENANCE_TIER,
        }
        if signal == "RUG_SHIELD_VETO":
            rug_vetoes.append(rec)
        else:
            extraction_targets.append(rec)

    extraction_targets.sort(key=lambda r: (0 if r["signal"] == "LAUNCH_VELOCITY_EXTRACTION" else 1, -r["volume_usd"], r["cabal_risk_score"]))
    rug_vetoes.sort(key=lambda r: (-r["cabal_risk_score"], -r["volume_usd"]))
    return {
        "ok": True,
        "launches_scanned": len(launches),
        "liquid_count": liquid_count,
        "extraction_targets": extraction_targets[:14],
        "rug_vetoes": rug_vetoes[:10],
    }


def run_bubblemap_cluster_scan(
    root: Path,
    *,
    write: bool = True,
    live: bool = False,
    timeout_s: float = 8.0,
    http_get: Callable[[str, float], Any] = _bubloo_get_json,
) -> Dict[str, Any]:
    """Run read-only live scan of Bubloo Solana launches, authorities, and HL-perp Solana token rug/cabal shields."""
    if live:
        raise PermissionError("CONSTITUTIONAL_GUARD: bubblemap_cluster_alpha is READ_ONLY (LIVE_ORDER_CAPABLE=False).")

    now_dt = datetime.now(timezone.utc)
    as_of_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    errors: Dict[str, str] = {}

    # 1. Fetch live Bubloo Solana launches feed
    raw_launches: Any = None
    try:
        raw_launches = http_get(f"{BUBLOO_BASE_URL}/api/tokens/launches", timeout_s)
    except Exception as exc:
        errors["bubloo_launches"] = f"{type(exc).__name__}:{str(exc)[:120]}"

    # Pre-select top 6 liquid launches to probe live mint/freeze authorities (instant <0.5s each)
    auth_map: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_launches, Mapping) and isinstance(raw_launches.get("launches"), list):
        liquid_cands = sorted(
            [
                x for x in raw_launches["launches"]
                if isinstance(x, Mapping) and (float(x.get("volume") or 0) >= 20_000.0) and (float(x.get("liquidity") or 0) >= 12_000.0)
            ],
            key=lambda x: float(x.get("volume") or 0.0),
            reverse=True,
        )[:6]
        for row in liquid_cands:
            mint = _clean_text(row.get("mint"), 64)
            if not mint:
                continue
            try:
                a = http_get(f"{BUBLOO_BASE_URL}/api/tokens/authorities?address={mint}", min(timeout_s, 5.0))
                if _is_valid_authority_payload(a):
                    auth_map[mint] = dict(a)
                else:
                    errors[f"auth_{mint[:8]}"] = "INVALID_AUTHORITY_PAYLOAD"
            except Exception as exc:
                errors[f"auth_{mint[:8]}"] = f"{type(exc).__name__}:{str(exc)[:80]}"

    parsed_launches = parse_bubloo_launches(raw_launches, authorities_by_mint=auth_map)

    # 2. Check authorities & cached cluster state on Hyperliquid-perp-listed Solana tokens (WIF, FARTCOIN, JUP, BONK, PENGU, TRUMP)
    hl_perp_shield: List[Dict[str, Any]] = []
    for sym, mint in HL_SOLANA_PERP_MINTS[:6]:
        auth_ok = False
        mint_on = False
        freeze_on = False
        token2022 = False
        cached_clusters: Dict[str, Any] = {}
        try:
            a = http_get(f"{BUBLOO_BASE_URL}/api/tokens/authorities?address={mint}", min(timeout_s, 4.0))
            if _is_valid_authority_payload(a):
                auth_ok = True
                mint_on = bool(a.get("mintAuthority"))
                freeze_on = bool(a.get("freezeAuthority"))
                token2022 = bool(a.get("token2022"))
            else:
                errors[f"hl_auth_{sym}"] = "INVALID_AUTHORITY_PAYLOAD"
        except Exception as exc:
            auth_ok = False
            errors[f"hl_auth_{sym}"] = f"{type(exc).__name__}:{str(exc)[:80]}"
        try:
            cl = http_get(f"{BUBLOO_BASE_URL}/api/tokens/{mint}/clusters", min(timeout_s, 4.0))
            if isinstance(cl, Mapping):
                cached_clusters = dict(cl)
        except Exception:
            pass
        bundle_links = len(((cached_clusters.get("bundles") or {}).get("links") or [])) if isinstance(cached_clusters.get("bundles"), Mapping) else 0
        transfer_links = len(((cached_clusters.get("transfers") or {}).get("links") or [])) if isinstance(cached_clusters.get("transfers"), Mapping) else 0
        relay_routes = len(((cached_clusters.get("relays") or {}).get("routes") or [])) if isinstance(cached_clusters.get("relays"), Mapping) else 0
        cabal_or_auth_veto = bool(mint_on or freeze_on or bundle_links >= 5)
        # Fail CLOSED: if Solana authority RPC verification failed, veto the symbol (never CLEAN_PERP_ELIGIBLE!)
        veto = bool((not auth_ok) or cabal_or_auth_veto)
        status = (
            "AUTHORITIES_UNVERIFIED"
            if not auth_ok
            else ("VETO_CABAL_OR_AUTH" if cabal_or_auth_veto else "CLEAN_PERP_ELIGIBLE")
        )
        hl_perp_shield.append({
            "symbol": sym,
            "mint": mint,
            "authorities_checked": auth_ok,
            "mint_authority_active": mint_on,
            "freeze_authority_active": freeze_on,
            "token2022": token2022,
            "cached_bundle_links": bundle_links,
            "cached_transfer_links": transfer_links,
            "cached_relay_routes": relay_routes,
            "rug_shield_veto": veto,
            "status": status,
        })

    vetoed_symbols = sorted({r["symbol"] for r in hl_perp_shield if r["rug_shield_veto"]})

    # Build a live visual cluster-risk overview graph from top liquid launches & HL-perp tokens for UI canvas
    vis_holders: List[Dict[str, Any]] = []
    vis_edges: List[Dict[str, str]] = []
    all_targets = (parsed_launches.get("extraction_targets") or [])[:10] + (parsed_launches.get("rug_vetoes") or [])[:6]
    tot_vol = sum(float(x.get("volume_usd") or 0.0) for x in all_targets) or 1.0
    by_dex_anchor: Dict[str, str] = {}
    for x in all_targets:
        sym_lbl = f"{x['symbol']}_{x['mint'][:4]}"
        share = round(max(1.0, (float(x.get("volume_usd") or 0.0) / tot_vol) * 100.0), 2)
        vis_holders.append({"address": sym_lbl, "pct": share, "label": x["signal"]})
        dex_k = str(x.get("dex") or "DEX")
        if dex_k in by_dex_anchor:
            ekind = "bundle" if x["signal"] == "RUG_SHIELD_VETO" else "transfer"
            vis_edges.append({"src": by_dex_anchor[dex_k], "dst": sym_lbl, "kind": ekind})
        else:
            by_dex_anchor[dex_k] = sym_lbl
    market_cluster_graph = compute_wallet_clusters(vis_holders, vis_edges)

    out: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "engine_role": ENGINE_ROLE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": False,
        "api_keys_used": False,
        "as_of_utc": as_of_utc,
        "source_ok": bool(parsed_launches.get("ok")),
        "counts": {
            "launches_scanned": int(parsed_launches.get("launches_scanned") or 0),
            "liquid_launches": int(parsed_launches.get("liquid_count") or 0),
            "extraction_targets": len(parsed_launches.get("extraction_targets") or []),
            "rug_vetoes": len(parsed_launches.get("rug_vetoes") or []),
            "hl_perp_solana_checked": len(hl_perp_shield),
            "hl_perp_vetoed": len(vetoed_symbols),
        },
        "extraction_targets": parsed_launches.get("extraction_targets") or [],
        "rug_vetoes": parsed_launches.get("rug_vetoes") or [],
        "hl_perp_solana_shield": hl_perp_shield,
        "vetoed_hl_symbols": vetoed_symbols,
        "visual_cluster_graph": market_cluster_graph["graph"],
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


# ---------------------------------------------------------------------------
# Wave 29-A Opt-In: Bubblemap x MemeShield x G2 On-Chain Thermal Cross-Fusion
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_BLOCKED_DRIFT_IDS: frozenset[str] = frozenset(
    {
        "drift",
        "drift_v2",
        "driftv2",
        "drift-v2",
        "drift_protocol",
        "driftprotocol",
        DRIFT_PROGRAM_ID.lower(),
    }
)

FUSION_CLUSTER_SHARE_TRIGGER_PCT: Decimal = Decimal("30")
FUSION_DEPLOYER_FACTORY_MIN_LAUNCHES: int = 20
FUSION_SUPPLY_HANDOFF_WINDOW_S: Decimal = Decimal("120")
FUSION_SUPPLY_HANDOFF_MIN_PCT: Decimal = Decimal("25")
FUSION_G2_INFLOW_MIN_USD: Decimal = Decimal("250000")
FUSION_G2_INFLOW_VOL_RATIO_MIN: Decimal = Decimal("0.05")
FUSION_G2_UNLOCK_SUPPLY_MIN: Decimal = Decimal("0.02")
FUSION_G2_UNLOCK_NEAR_HOURS: Decimal = Decimal("72")
FUSION_G2_COLD_ROOF_PUMP_MIN: Decimal = Decimal("0.20")
FUSION_G2_COLD_ROOF_FEE_DROP_MAX: Decimal = Decimal("-0.35")


def _w29_is_drift(value: Any) -> bool:
    if value is None or not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _BLOCKED_DRIFT_IDS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    toks = re.findall(r"[a-z0-9]+", norm)
    return any(t in ("drift", "driftv2", "driftprotocol") for t in toks)


def _w29_parse_decimal(
    value: Any,
    name: str,
    *,
    min_val: Optional[Decimal] = None,
    max_val: Optional[Decimal] = None,
    strictly_positive: bool = False,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(repr(value))
    else:
        raise ValueError(f"{name} has unsupported numeric type: {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and dec <= Decimal(0):
        raise ValueError(f"{name} must be > 0, got {value!r}")
    if min_val is not None and dec < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {value!r}")
    if max_val is not None and dec > max_val:
        raise ValueError(f"{name} must be <= {max_val}, got {value!r}")
    return Decimal(0) if dec == Decimal(0) else dec


def _w29_require_int(value: Any, name: str, *, min_value: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a strict int, got {value!r}")
    if value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _w29_dec_str(val: Decimal, places: int = 4) -> str:
    with localcontext() as ctx:
        ctx.prec = 40
        q = Decimal(10) ** (-places)
        rounded = val.quantize(q, rounding=ROUND_HALF_EVEN)
        if rounded == Decimal(0):
            return "0"
        rendered = format(rounded.normalize(), "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered


@dataclass(frozen=True)
class BubblemapMemeShieldG2Input:
    """Normalized point-in-time inputs for Bubblemap x MemeShield x G2 On-Chain Thermal fusion."""

    symbol: str
    mint: str
    decision_ts_ms: int
    cluster_share_pct: Any
    deployer_prior_launches_30d: int = 0
    deployer_in_factory_network: bool = False
    supply_handoff_pct: Any = Decimal("0")
    supply_handoff_elapsed_s: Optional[Any] = None
    team_vc_cex_inflow_usd: Any = Decimal("0")
    daily_volume_usd: Any = Decimal("1")
    upcoming_unlock_pct_supply: Any = Decimal("0")
    hours_to_unlock: Optional[Any] = None
    defi_fee_change_pct: Optional[Any] = None
    price_7d_return_pct: Optional[Any] = None
    mint_authority_active: bool = False
    freeze_authority_active: bool = False
    perp_listed: bool = False
    venue: str = "hyperliquid"
    observation_ts_ms: Optional[int] = None


def score_bubblemap_memeshield_g2_fusion(
    inp: Union[BubblemapMemeShieldG2Input, Mapping[str, Any]],
    *,
    cluster_share_threshold_pct: Any = FUSION_CLUSTER_SHARE_TRIGGER_PCT,
    factory_min_launches: int = FUSION_DEPLOYER_FACTORY_MIN_LAUNCHES,
    handoff_window_s: Any = FUSION_SUPPLY_HANDOFF_WINDOW_S,
    handoff_min_pct: Any = FUSION_SUPPLY_HANDOFF_MIN_PCT,
    g2_min_inflow_usd: Any = FUSION_G2_INFLOW_MIN_USD,
    g2_min_inflow_vol_ratio: Any = FUSION_G2_INFLOW_VOL_RATIO_MIN,
) -> Dict[str, Any]:
    """Opt-in Wave 29 **Bubblemap x MemeShield x G2 On-Chain Thermal** cross-fusion scorer.

    Fuses four exact-Decimal on-chain intelligence pillars strictly causally:
      1. Bubblemap holder-cluster share ``> 30%`` (`cluster_over_30pct`).
      2. MemeShield deployer factory history (`deployer_prior_launches_30d >= 20` or
         known factory network membership).
      3. MemeShield rapid supply hand-off within ``120s`` (`supply_handoff_elapsed_s <= 120`
         with `supply_handoff_pct > 25%`).
      4. G2 On-Chain Thermal Team/VC CEX inflows (`>= $250k` with `inflow/vol >= 5%` or
         near-term unlock `>= 2%` within `72h`) plus optional G2 DeFi cold-roof divergence.

    Emits deterministic high-conviction exit triggers and M5 (rot-short) / M10 (unlock-short)
    signals for perp-listed tokens, with fail-closed validation on NaN/Inf, lookahead, and Drift.
    """
    if isinstance(inp, Mapping):
        try:
            rec = BubblemapMemeShieldG2Input(**inp)
        except TypeError as exc:
            raise ValueError(f"invalid BubblemapMemeShieldG2Input mapping: {exc}") from exc
    elif isinstance(inp, BubblemapMemeShieldG2Input):
        rec = inp
    else:
        raise TypeError("inp must be BubblemapMemeShieldG2Input or Mapping")

    sym = _clean_text(rec.symbol, 24).upper()
    mint = _clean_text(rec.mint, 64)
    if not sym or not mint:
        raise ValueError("symbol and mint must be non-empty")
    if _w29_is_drift(sym) or _w29_is_drift(mint) or _w29_is_drift(rec.venue):
        raise ValueError(f"DRIFT_PROTOCOL_BLOCKED: refused Drift reference ({sym!r}, {rec.venue!r})")

    dec_ts = _w29_require_int(rec.decision_ts_ms, "decision_ts_ms", min_value=1)
    if rec.observation_ts_ms is not None:
        obs_ts = _w29_require_int(rec.observation_ts_ms, "observation_ts_ms", min_value=0)
        if obs_ts > dec_ts:
            raise ValueError(
                f"CAUSAL_LOOKAHEAD_VIOLATION: observation_ts_ms ({obs_ts}) > decision_ts_ms ({dec_ts})"
            )

    for bname, bval in (
        ("deployer_in_factory_network", rec.deployer_in_factory_network),
        ("mint_authority_active", rec.mint_authority_active),
        ("freeze_authority_active", rec.freeze_authority_active),
        ("perp_listed", rec.perp_listed),
    ):
        if not isinstance(bval, bool):
            raise ValueError(f"{bname} must be a bool, got {bval!r}")

    cluster_pct = _w29_parse_decimal(
        rec.cluster_share_pct, "cluster_share_pct", min_val=Decimal("0"), max_val=Decimal("100")
    )
    cluster_thresh = _w29_parse_decimal(
        cluster_share_threshold_pct, "cluster_share_threshold_pct", min_val=Decimal("0"), max_val=Decimal("100")
    )
    prior_launches = _w29_require_int(rec.deployer_prior_launches_30d, "deployer_prior_launches_30d", min_value=0)
    min_launches = _w29_require_int(factory_min_launches, "factory_min_launches", min_value=1)

    handoff_pct = _w29_parse_decimal(
        rec.supply_handoff_pct, "supply_handoff_pct", min_val=Decimal("0"), max_val=Decimal("100")
    )
    handoff_win = _w29_parse_decimal(handoff_window_s, "handoff_window_s", strictly_positive=True)
    handoff_min = _w29_parse_decimal(
        handoff_min_pct, "handoff_min_pct", min_val=Decimal("0"), max_val=Decimal("100")
    )
    handoff_elapsed: Optional[Decimal] = (
        None
        if rec.supply_handoff_elapsed_s is None
        else _w29_parse_decimal(rec.supply_handoff_elapsed_s, "supply_handoff_elapsed_s", min_val=Decimal("0"))
    )

    inflow_usd = _w29_parse_decimal(rec.team_vc_cex_inflow_usd, "team_vc_cex_inflow_usd", min_val=Decimal("0"))
    daily_vol = _w29_parse_decimal(rec.daily_volume_usd, "daily_volume_usd", strictly_positive=True)
    unlock_pct = _w29_parse_decimal(
        rec.upcoming_unlock_pct_supply, "upcoming_unlock_pct_supply", min_val=Decimal("0"), max_val=Decimal("1")
    )
    hrs_unlock: Optional[Decimal] = (
        None
        if rec.hours_to_unlock is None
        else _w29_parse_decimal(rec.hours_to_unlock, "hours_to_unlock", min_val=Decimal("0"))
    )
    fee_chg: Optional[Decimal] = (
        None
        if rec.defi_fee_change_pct is None
        else _w29_parse_decimal(rec.defi_fee_change_pct, "defi_fee_change_pct")
    )
    px_7d: Optional[Decimal] = (
        None
        if rec.price_7d_return_pct is None
        else _w29_parse_decimal(rec.price_7d_return_pct, "price_7d_return_pct")
    )
    min_inflow = _w29_parse_decimal(g2_min_inflow_usd, "g2_min_inflow_usd", min_val=Decimal("0"))
    min_ratio = _w29_parse_decimal(g2_min_inflow_vol_ratio, "g2_min_inflow_vol_ratio", min_val=Decimal("0"))

    with localcontext() as ctx:
        ctx.prec = 40
        inflow_to_vol = inflow_usd / daily_vol

        # 4 core pillars + optional cold-roof + authority veto
        cluster_over_30 = cluster_pct > cluster_thresh
        deployer_factory_flag = (prior_launches >= min_launches) or rec.deployer_in_factory_network
        supply_handoff_120s_flag = (
            handoff_elapsed is not None
            and handoff_elapsed <= handoff_win
            and handoff_pct > handoff_min
        )
        g2_team_vc_inflow_flag = (inflow_usd >= min_inflow) and (
            inflow_to_vol >= min_ratio
            or (
                unlock_pct >= FUSION_G2_UNLOCK_SUPPLY_MIN
                and hrs_unlock is not None
                and hrs_unlock <= FUSION_G2_UNLOCK_NEAR_HOURS
            )
        )
        g2_cold_roof_flag = (
            px_7d is not None
            and fee_chg is not None
            and px_7d >= FUSION_G2_COLD_ROOF_PUMP_MIN
            and fee_chg <= FUSION_G2_COLD_ROOF_FEE_DROP_MAX
        )
        authority_veto = rec.mint_authority_active or rec.freeze_authority_active

        triggered_pillars: List[str] = []
        if cluster_over_30:
            triggered_pillars.append("BUBBLEMAP_CLUSTER_OVER_30PCT")
        if deployer_factory_flag:
            triggered_pillars.append("MEMESHIELD_DEPLOYER_FACTORY_HISTORY")
        if supply_handoff_120s_flag:
            triggered_pillars.append("MEMESHIELD_SUPPLY_HANDOFF_WITHIN_120S")
        if g2_team_vc_inflow_flag:
            triggered_pillars.append("G2_TEAM_VC_CEX_INFLOW")
        if g2_cold_roof_flag:
            triggered_pillars.append("G2_DEFI_COLD_ROOF_COLLAPSE")
        if authority_veto:
            triggered_pillars.append("ACTIVE_MINT_OR_FREEZE_AUTHORITY")

        # Composite exact Decimal risk score [0, 100]
        score = Decimal("0")
        if cluster_over_30:
            score += min(Decimal("35"), Decimal("30") + (cluster_pct - cluster_thresh) * Decimal("0.5"))
        else:
            score += min(Decimal("20"), cluster_pct * Decimal("0.5"))
        if deployer_factory_flag:
            score += Decimal("25")
        if supply_handoff_120s_flag:
            score += Decimal("25")
        if g2_team_vc_inflow_flag:
            score += Decimal("25")
        if g2_cold_roof_flag:
            score += Decimal("15")
        if authority_veto:
            score += Decimal("30")
        fusion_score = min(Decimal("100"), score)

        core_pillar_count = sum(
            1
            for flag in (
                cluster_over_30,
                deployer_factory_flag,
                supply_handoff_120s_flag,
                g2_team_vc_inflow_flag,
            )
            if flag
        )
        long_veto = bool(triggered_pillars)
        high_conviction_exit_trigger = bool(
            cluster_over_30
            or supply_handoff_120s_flag
            or authority_veto
            or core_pillar_count >= 2
        )

        # M5 Rot-Short & M10 Unlock-Short confluence (requires perp_listed=True)
        m5_rot_short_signal = bool(
            rec.perp_listed
            and (cluster_over_30 or supply_handoff_120s_flag or deployer_factory_flag or g2_cold_roof_flag)
            and (core_pillar_count >= 2 or g2_cold_roof_flag or fusion_score >= Decimal("55"))
        )
        m10_unlock_short_signal = bool(
            rec.perp_listed
            and g2_team_vc_inflow_flag
            and (
                core_pillar_count >= 2
                or unlock_pct >= FUSION_G2_UNLOCK_SUPPLY_MIN
                or inflow_to_vol >= min_ratio
            )
        )

        if m5_rot_short_signal and m10_unlock_short_signal:
            action = "EXIT_AND_M5_M10_ROT_SHORT"
        elif m5_rot_short_signal:
            action = "EXIT_AND_M5_ROT_SHORT"
        elif m10_unlock_short_signal:
            action = "EXIT_AND_M10_UNLOCK_SHORT"
        elif high_conviction_exit_trigger:
            action = "HIGH_CONVICTION_EXIT_TRIGGER"
        elif long_veto:
            action = "LONG_VETO_WATCH"
        else:
            action = "CLEAN_PASS"

        if core_pillar_count >= 3:
            conviction_tier = "EXTREME_MULTI_PILLAR"
        elif core_pillar_count == 2:
            conviction_tier = "HIGH_CONFLUENCE"
        elif len(triggered_pillars) >= 1:
            conviction_tier = "SINGLE_PILLAR_EXIT_ONLY"
        else:
            conviction_tier = "CLEAN"

    payload: Dict[str, Any] = {
        "symbol": sym,
        "mint": mint,
        "decision_ts_ms": int(dec_ts),
        "perp_listed": bool(rec.perp_listed),
        "cluster_share_pct_dec": _w29_dec_str(cluster_pct, 4),
        "deployer_prior_launches_30d": int(prior_launches),
        "supply_handoff_pct_dec": _w29_dec_str(handoff_pct, 4),
        "supply_handoff_elapsed_s_dec": None if handoff_elapsed is None else _w29_dec_str(handoff_elapsed, 2),
        "team_vc_cex_inflow_usd_dec": _w29_dec_str(inflow_usd, 2),
        "inflow_to_daily_vol_ratio_dec": _w29_dec_str(inflow_to_vol, 6),
        "pillars": {
            "bubblemap_cluster_over_30pct": bool(cluster_over_30),
            "memeshield_deployer_factory": bool(deployer_factory_flag),
            "memeshield_supply_handoff_120s": bool(supply_handoff_120s_flag),
            "g2_team_vc_cex_inflow": bool(g2_team_vc_inflow_flag),
            "g2_defi_cold_roof": bool(g2_cold_roof_flag),
            "authority_veto": bool(authority_veto),
        },
        "triggered_pillars": triggered_pillars,
        "core_pillars_triggered": int(core_pillar_count),
        "fusion_risk_score_dec": _w29_dec_str(fusion_score, 2),
        "fusion_risk_score": float(fusion_score),
        "long_veto": long_veto,
        "high_conviction_exit_trigger": high_conviction_exit_trigger,
        "m5_rot_short_signal": m5_rot_short_signal,
        "m10_unlock_short_signal": m10_unlock_short_signal,
        "conviction_tier": conviction_tier,
        "action": action,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }
    payload["fusion_sha256_16"] = hashlib.sha256(dumps_strict_json(payload).encode("utf-8")).hexdigest()[:16]
    return payload
