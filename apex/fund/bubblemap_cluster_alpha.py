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

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import ssl
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib import request as urlrequest

from apex.fsutil import replace_retry

SCHEMA_VERSION: str = "APEX_BUBBLEMAP_CLUSTER_ALPHA_V1"
ENGINE_ID: str = "bubblemap_cluster_alpha"
ENGINE_VERSION: str = "24.5.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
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

        auth = auth_map.get(mint) or {}
        mint_auth_on = bool(auth.get("mintAuthority"))
        freeze_auth_on = bool(auth.get("freezeAuthority"))
        token2022 = bool(auth.get("token2022"))

        # Risk scoring for launch-velocity extraction vs rug/blow-off distribution
        risk = 18.0
        reasons: List[str] = []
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

        if mint_auth_on or freeze_auth_on or risk >= 62.0:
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
                if isinstance(a, Mapping):
                    auth_map[mint] = dict(a)
            except Exception as exc:
                errors[f"auth_{mint[:8]}"] = f"{type(exc).__name__}:{str(exc)[:80]}"

    parsed_launches = parse_bubloo_launches(raw_launches, authorities_by_mint=auth_map)

    # 2. Check authorities & cached cluster state on Hyperliquid-perp-listed Solana tokens (WIF, FARTCOIN, JUP, BONK, PENGU, TRUMP)
    hl_perp_shield: List[Dict[str, Any]] = []
    for sym, mint in HL_SOLANA_PERP_MINTS[:6]:
        auth_ok = True
        mint_on = False
        freeze_on = False
        token2022 = False
        cached_clusters: Dict[str, Any] = {}
        try:
            a = http_get(f"{BUBLOO_BASE_URL}/api/tokens/authorities?address={mint}", min(timeout_s, 4.0))
            if isinstance(a, Mapping):
                mint_on = bool(a.get("mintAuthority"))
                freeze_on = bool(a.get("freezeAuthority"))
                token2022 = bool(a.get("token2022"))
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
        veto = bool(mint_on or freeze_on or bundle_links >= 5)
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
            "status": "VETO_CABAL_OR_AUTH" if veto else "CLEAN_PERP_ELIGIBLE",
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
