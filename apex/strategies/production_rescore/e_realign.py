"""Track E production re-score: HL vs Binance dislocations re-aligned on the venues' own clocks.

Input: the raw JSONL written by E_sampler.mjs on 2026-11-26 (research_data/E_cross_venue/raw, read-only,
not in git). Output: one JSON file of simulated captures plus coverage/clock diagnostics.

Clocks (GROUND_TRUTH: never mix exchange, receipt and PC clocks in one difference):
* ``venue`` mode puts both venues on one venue clock. HL states carry HL block time ``T``. Binance
  REST polls carry no venue time, so their venue time is estimated as the request midpoint
  (ts + tr) / 2 mapped onto the Binance server clock with the measured offset theta (min-RTT quintile
  of the /api/v3/time probes). That estimate is uncertain by +-RTT/2 (~64 ms) and the polls are 2 Hz,
  which bounds what this data can say about the Binance leg (RESCORE.md section 3.2).
  HL block time and Binance server time are both treated as true time; their mutual offset is not
  measurable from this data.
* ``pc`` mode reproduces the PC's information set (HL receipt ``t``, Binance receipt ``tr``) under the
  same strict fill rules, as the like-for-like baseline.

Decision model (venue mode): at decision time t the trader sees the Binance state in force at t (a
co-located WebSocket client sees Binance within ~1-5 ms, folded into L) and the HL state of the last
block with T <= t - pi_hl, where pi_hl is the HL data-publication delay for a co-located reader
(0 = upper bound; the PC measured >= 222 ms through the public API including ~60 ms of network).
An order decided at t reaches both venues at t + L.
Fills (apex.strategies.production_rescore.fill_model): HL fills on the post-block book of the first HL block with
T >= t + L that is newer than the block the decision saw, worst of burst over the next ``burst_ms``.
Binance fill variants: ``hold`` = state in force at t + L minus a 1-sigma adverse move over L
(modelled; on a trigger coming from a Binance state this is the trigger tick plus the penalty),
``next`` = worst of the in-force state and the first Binance state strictly newer than the one the
decision saw and at/after t + L (strict, pessimistic because of the 2 Hz polling).
Accounting: inventory toggle (one taker fill per venue per event), as in E's headline; the transient
is measured against a causal trailing 5-minute median of the perceived mid gap.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from typing import Iterable

import numpy as np
import pandas as pd

from apex.strategies.production_rescore.fill_model import (
    LATENCIES_MS,
    burst_end,
    fill_index,
    run_starts,
    worst_over_window,
)

try:  # orjson is much faster on the 120 MB of raw JSONL, but json works too
    import orjson as _json

    def _loads(b: bytes):
        return _json.loads(b)
except ImportError:  # pragma: no cover - depends on the environment
    def _loads(b: bytes):
        return json.loads(b)

SIZES_USD = (1000.0, 10000.0, 50000.0)
MAX_HL_AGE, MAX_BN_AGE, MAX_DEPTH_AGE, MAX_HL_DEEP_AGE = 2000.0, 1500.0, 30000.0, 20000.0
BASIS_WINDOW = "300s"
SPOT_BASE = {"UBTC": "BTC", "UETH": "ETH", "HYPE": "HYPE", "USOL": "SOL", "UZEC": "ZEC"}
FEE_GRID_BP = (0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 14.5)


def read_jsonl(path: str) -> list:
    out = []
    if not os.path.exists(path):
        return out
    with open(path, "rb") as f:
        for line in f:
            try:
                out.append(_loads(line))
            except Exception:  # a torn last line if the sampler was stopped mid-write
                pass
    return out


def vwap(levels: list, qty: float) -> float:
    """VWAP price to fill base quantity ``qty`` through ``levels`` [(px, sz), ...]; NaN if too thin."""
    rem, cost = qty, 0.0
    for px, sz in levels:
        take = sz if sz < rem else rem
        cost += take * px
        rem -= take
        if rem <= 1e-12:
            return cost / qty
    return math.nan


def binance_offset_ms(bn_time: list) -> dict:
    rtt = np.array([x["tr"] - x["ts"] for x in bn_time], dtype=float)
    off = np.array([x["st"] - (x["ts"] + x["tr"]) / 2 for x in bn_time], dtype=float)
    best = off[rtt <= np.quantile(rtt, 0.2)]
    return {"theta_ms": float(np.median(best)), "rtt_p50_ms": float(np.median(rtt)),
            "rtt_p5_ms": float(np.quantile(rtt, 0.05)), "theta_all_p50_ms": float(np.median(off))}


class Raw:
    """The sampler's raw files, parsed once."""

    def __init__(self, raw_dir: str):
        rd = lambda n: read_jsonl(os.path.join(raw_dir, f"E_{n}.jsonl"))  # noqa: E731
        meta = rd("meta")
        start = next(m for m in meta if m.get("k") == "start")
        self.spots = start["spots"]
        self.perps = start["perps"]
        self.hl_l2 = defaultdict(list)
        for r in rd("hl_l2"):
            b = [(float(p), float(s)) for p, s, _n in r["b"]]
            a = [(float(p), float(s)) for p, s, _n in r["a"]]
            self.hl_l2[r["c"]].append((r["t"], r["T"], b, a, len(r["b"]) > 5 or len(r["a"]) > 5))
        self.hl_bbo = defaultdict(list)
        for r in rd("hl_bbo"):
            b, a = r["b"], r["a"]
            self.hl_bbo[r["c"]].append((r["t"], r["T"], float(b[0]) if b else math.nan, float(b[1]) if b else 0.0,
                                        float(a[0]) if a else math.nan, float(a[1]) if a else 0.0))
        self.bn_bt = [(r["ts"], r["tr"], {s: (float(b), float(bq), float(a), float(aq)) for s, b, bq, a, aq in r["d"]})
                      for r in rd("bn_bt")]
        self.bn_depth = defaultdict(list)
        for r in rd("bn_depth"):
            self.bn_depth[r["s"]].append((r["ts"], r["tr"], r["u"], [(float(p), float(q)) for p, q in r["b"]],
                                          [(float(p), float(q)) for p, q in r["a"]]))
        self.bn_time = rd("bn_time")
        self.clock = binance_offset_ms(self.bn_time)


def hl_states(raw: Raw, coin: str, mode: str, sizes_q: Iterable[float]):
    """Merged HL book states for one coin, ordered on the chosen clock.

    Returns (time, mid, vwap_bid[n,k], vwap_ask[n,k]). venue mode: time = HL block time T; pc mode:
    time = PC receipt t. Top of book is replaced by bbo when bbo is newer in HL time; levels beyond
    the fast top 5 come from the last 20-level book if it is <= 20 s old (as in E_analyze.py).
    """
    L2, BB = raw.hl_l2.get(coin, []), raw.hl_bbo.get(coin, [])
    if not L2 or not BB:
        return None
    ti = 1 if mode == "venue" else 0
    ev = [(x[1], 0, i) for i, x in enumerate(BB)] + [(x[1], 1, i) for i, x in enumerate(L2)]
    ev.sort()  # HL time T orders the two HL feeds (same clock)
    sizes_q = list(sizes_q)
    bbo = snap = deep = None
    out_t, out_mid, out_vb, out_va = [], [], [], []
    for _T, kd, i in ev:
        if kd == 0:
            bbo = BB[i]
        else:
            snap = L2[i]
            if snap[4]:
                deep = snap
        if bbo is None or snap is None:
            continue
        bids, asks = snap[2], snap[3]
        if bbo[1] >= snap[1]:
            if bbo[2] == bbo[2]:
                bids = [(bbo[2], bbo[3])] + [lv for lv in bids if lv[0] < bbo[2]]
            if bbo[4] == bbo[4]:
                asks = [(bbo[4], bbo[5])] + [lv for lv in asks if lv[0] > bbo[4]]
        if deep is not None and deep is not snap and not snap[4] and snap[1] - deep[1] <= MAX_HL_DEEP_AGE:
            if bids:
                bids = bids + [lv for lv in deep[2] if lv[0] < bids[-1][0]]
            if asks:
                asks = asks + [lv for lv in deep[3] if lv[0] > asks[-1][0]]
        if not bids or not asks:
            continue
        tt = max(bbo[ti], snap[ti]) if mode == "pc" else max(bbo[1], snap[1])
        out_t.append(tt)
        out_mid.append((bids[0][0] + asks[0][0]) / 2)
        out_vb.append([vwap(bids, q) for q in sizes_q])
        out_va.append([vwap(asks, q) for q in sizes_q])
    t = np.array(out_t, dtype=float)
    order = np.argsort(t, kind="stable")
    return t[order], np.array(out_mid)[order], np.array(out_vb)[order], np.array(out_va)[order]


def bn_states(raw: Raw, sym: str, mode: str, sizes_q: Iterable[float]):
    """Binance book states (USDC value) for one symbol on the chosen clock.

    venue mode: time = (ts + tr) / 2 + theta (Binance server clock estimate); pc mode: time = tr.
    Depth beyond the top comes from the latest depth snapshot <= 30 s old; a newer depth snapshot
    replaces the whole book. Older polls that arrive late never overwrite newer ones.
    """
    th = raw.clock["theta_ms"]
    usdt = sym.endswith("USDT")
    tfun = (lambda ts, tr: (ts + tr) / 2 + th) if mode == "venue" else (lambda ts, tr: tr)  # noqa: E731
    ev = [(tfun(x[0], x[1]), 0, i) for i, x in enumerate(raw.bn_bt) if sym in x[2]]
    DP = raw.bn_depth.get(sym, [])
    ev += [(tfun(x[0], x[1]), 1, i) for i, x in enumerate(DP)]
    ev.sort()
    sizes_q = list(sizes_q)
    bt = dp = None
    out = []
    for tt, kd, i in ev:
        if kd == 0:
            if bt is not None and raw.bn_bt[i][0] <= bt[0]:
                continue
            bt = raw.bn_bt[i]
        else:
            if dp is not None and DP[i][2] <= dp[2]:
                continue
            dp = DP[i]
        if bt is None:
            continue
        q = bt[2][sym]
        fxq = bt[2].get("USDCUSDT")
        fxm = (fxq[0] + fxq[2]) / 2 if (usdt and fxq) else 1.0
        if dp is not None and dp[0] >= bt[0]:
            bids, asks = dp[3], dp[4]
        else:
            bids, asks = [(q[0], q[1])], [(q[2], q[3])]
            if dp is not None and tt - tfun(dp[0], dp[1]) <= MAX_DEPTH_AGE:
                bids = bids + [lv for lv in dp[3] if lv[0] < q[0]]
                asks = asks + [lv for lv in dp[4] if lv[0] > q[2]]
        out.append((tt, (bids[0][0] + asks[0][0]) / 2 / fxm, [vwap(bids, x) / fxm for x in sizes_q],
                    [vwap(asks, x) / fxm for x in sizes_q], fxm))
    if not out:
        return None
    t = np.array([o[0] for o in out])
    return (t, np.array([o[1] for o in out]), np.array([o[2] for o in out]), np.array([o[3] for o in out]),
            np.array([o[4] for o in out]))


def sigma_bp_per_sqrt_ms(bn_t: np.ndarray, bn_mid: np.ndarray) -> float:
    """Binance mid volatility per sqrt(ms) from consecutive polls (random-walk scaling)."""
    if len(bn_t) < 10:
        return math.nan
    dt = np.diff(bn_t)
    r = np.diff(np.log(bn_mid)) * 1e4
    ok = (dt > 50) & (dt < 2000)
    if ok.sum() < 10:
        return math.nan
    return float(np.sqrt(np.mean(r[ok] ** 2 / dt[ok])))


def simulate_pair(raw: Raw, hl_id: str, bn_sym: str, mode: str, pi_hl_ms: float, fees_bp: Iterable[float],
                  latencies: Iterable[int] = LATENCIES_MS, burst_ms: float = 100.0) -> dict | None:
    """Strict-fill capture simulation for one (HL instrument, Binance pair) on one clock."""
    hl0 = raw.hl_bbo.get(hl_id)
    if not hl0:
        return None
    ref = (hl0[0][2] + hl0[0][4]) / 2
    q = [s / ref for s in SIZES_USD]
    H = hl_states(raw, hl_id, mode, q)
    B = bn_states(raw, bn_sym, mode, q)
    if H is None or B is None:
        return None
    ht, hmid, hvb, hva = H
    bt, bmid, bvb, bva, _fx = B
    pi = float(pi_hl_ms) if mode == "venue" else 0.0
    # decision grid: whenever the trader's view changes
    tdec = np.unique(np.concatenate([ht + pi, bt]))
    h = np.searchsorted(ht + pi, tdec, side="right") - 1
    b = np.searchsorted(bt, tdec, side="right") - 1
    ok = (h >= 0) & (b >= 0)
    tdec, h, b = tdec[ok], h[ok], b[ok]
    ok = (tdec - pi - ht[h] <= MAX_HL_AGE) & (tdec - bt[b] <= MAX_BN_AGE)
    tdec, h, b = tdec[ok], h[ok], b[ok]
    if len(tdec) < 100:
        return None
    mid_gap = (hmid[h] / bmid[b] - 1) * 1e4
    s = pd.Series(mid_gap, index=pd.to_datetime(tdec, unit="ms"))
    basis = s.rolling(BASIS_WINDOW).median().to_numpy()
    eA = (hvb[h] / bva[b] - 1) * 1e4 - basis[:, None]  # sell HL / buy Binance, per size
    eB = (bvb[b] / hva[h] - 1) * 1e4 + basis[:, None]  # buy HL / sell Binance
    sig = sigma_bp_per_sqrt_ms(bt, bmid)
    hours = (tdec[-1] - tdec[0]) / 3.6e6
    out = {"hl": hl_id, "bn": bn_sym, "mode": mode, "pi_hl_ms": pi, "rows": int(len(tdec)), "hours": hours,
           "bn_sigma_bp_per_sqrt_ms": sig, "perceived_feefree": {}, "sims": []}
    # fee-free perceived transient (break-even view, venue clock): share of time > X and run durations
    e_best = np.fmax(np.nanmax(eA[:, :1], axis=1), np.nanmax(eB[:, :1], axis=1))
    dt = np.diff(tdec, append=tdec[-1])
    for thr in (2.0, 4.0, 6.0):
        m = e_best > thr
        st = run_starts(m)
        ends = []
        for i in st:
            j = i
            while j + 1 < len(m) and m[j + 1]:
                j += 1
            ends.append(tdec[min(j + 1, len(tdec) - 1)] - tdec[i])
        out["perceived_feefree"][f">{thr:g}bp"] = {
            "time_share": float(dt[m].sum() / max(dt.sum(), 1.0)), "runs_per_h": float(len(st) / max(hours, 1e-9)),
            "dur_p50_ms": float(np.median(ends)) if ends else None, "dur_p90_ms": float(np.quantile(ends, 0.9)) if ends else None}
    sizes = np.array(SIZES_USD)
    for L in latencies:
        j0 = fill_index(ht, tdec, L, h)
        j1 = burst_end(ht, j0, burst_ms)
        bh = np.maximum(np.searchsorted(bt, tdec + L, side="right") - 1, b)
        bn_next = fill_index(bt, tdec, L, b)
        pen = sig * math.sqrt(L) if sig == sig else 0.0
        rA, rB = {}, {}
        for k in range(len(sizes)):
            hl_bid_w = worst_over_window(hvb[:, k], j0, j1, "sell")
            hl_ask_w = worst_over_window(hva[:, k], j0, j1, "buy")
            ba_hold, bb_hold = bva[bh, k], bvb[bh, k]
            nn = np.minimum(bn_next, len(bt) - 1)
            inr = bn_next < len(bt)
            ba_next = np.where(inr, np.fmax(bva[nn, k], ba_hold), np.nan)
            bb_next = np.where(inr, np.fmin(bvb[nn, k], bb_hold), np.nan)
            rA[("hold", k)] = (hl_bid_w / ba_hold - 1) * 1e4 - basis - pen
            rB[("hold", k)] = (bb_hold / hl_ask_w - 1) * 1e4 + basis - pen
            rA[("next", k)] = (hl_bid_w / ba_next - 1) * 1e4 - basis
            rB[("next", k)] = (bb_next / hl_ask_w - 1) * 1e4 + basis
        for f in fees_bp:
            netA = (eA - f) * sizes[None, :]
            netB = (eB - f) * sizes[None, :]
            pA = np.nanmax(np.where(np.isfinite(netA), netA, -np.inf), axis=1)
            pB = np.nanmax(np.where(np.isfinite(netB), netB, -np.inf), axis=1)
            want = np.fmax(pA, pB) > 0
            st = run_starts(want)
            if len(st):
                sideA = pA[st] >= pB[st]
                kA = np.argmax(np.where(np.isfinite(netA[st]), netA[st], -np.inf), axis=1)
                kB = np.argmax(np.where(np.isfinite(netB[st]), netB[st], -np.inf), axis=1)
                kk = np.where(sideA, kA, kB)
            for var in ("hold", "next"):
                if not len(st):
                    v = np.zeros(0)
                else:
                    RA = np.stack([rA[(var, k)] for k in range(len(sizes))], axis=1)
                    RB = np.stack([rB[(var, k)] for k in range(len(sizes))], axis=1)
                    r = np.where(sideA, RA[st, kA], RB[st, kB])
                    v = (r - f) * sizes[kk] / 1e4
                    v = v[np.isfinite(v)]
                pnl = float(v.sum())
                out["sims"].append({"L_ms": L, "fee_bp": f, "bn_fill": var, "events": int(len(st)),
                                    "trades": int(len(v)), "wins": int((v > 0).sum()), "pnl_usd": pnl,
                                    "usd_per_day": pnl * 24 / max(hours, 1e-9)})
    return out


def pairs_for(raw: Raw) -> list[tuple[str, str, str]]:
    """(name, hl_id, bn_sym) for the 28 comparable pairs of track E."""
    out = []
    bn_syms = {s for x in raw.bn_bt[:5] for s in x[2]}
    for c in raw.perps:
        for q in ("USDT", "USDC"):
            if f"{c}{q}" in bn_syms:
                out.append((f"perp {c} vs {c}{q}", c, f"{c}{q}"))
    for sid, nm in raw.spots.items():
        base = nm.split("/")[0]
        if base in SPOT_BASE:
            for q in ("USDT", "USDC"):
                sym = f"{SPOT_BASE[base]}{q}"
                if sym in bn_syms:
                    out.append((f"spot {nm} vs {sym}", sid, sym))
    return out


def fee_points(name: str, bn_sym: str) -> dict:
    """Base and production-reachable taker+taker crossing costs (bp) for one E pair."""
    usdc = bn_sym.endswith("USDC")
    bn_base = 7.125 if usdc else 7.5      # Binance spot taker, BNB on (USDC pairs 0.095 % x 0.75)
    if name.startswith("perp"):
        return {"base": 4.5 + bn_base, "prod_T1": 3.4 + bn_base, "prod_T3": 2.55 + bn_base,
                "perp_perp_proxy_T1_VIP0": 3.4 + 4.5, "perp_perp_proxy_T3_VIP0": 2.55 + 4.5}
    return {"base": 7.0 + bn_base, "prod_T1": 5.1 + bn_base, "prod_T3": 3.4 + bn_base}


def run(raw_dir: str, out_path: str, pis=(0.0, 100.0, 250.0), only: str | None = None) -> dict:
    raw = Raw(raw_dir)
    res = {"clock": raw.clock, "latencies_ms": list(LATENCIES_MS), "sizes_usd": list(SIZES_USD), "pairs": {}}
    for name, hl_id, sym in pairs_for(raw):
        if only and only not in name:
            continue
        fp = fee_points(name, sym)
        fees = sorted(set(FEE_GRID_BP) | set(round(v, 4) for v in fp.values()))
        entry = {"fee_points": fp, "runs": []}
        r = simulate_pair(raw, hl_id, sym, "pc", 0.0, fees)
        if r:
            entry["runs"].append(r)
        for pi in pis:
            r = simulate_pair(raw, hl_id, sym, "venue", pi, fees)
            if r:
                entry["runs"].append(r)
        res["pairs"][name] = entry
        print(f"done {name}", file=sys.stderr, flush=True)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=1, default=float)
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("raw_dir", help="research_data/E_cross_venue/raw (read-only)")
    ap.add_argument("--out", default=os.path.join("reports", "production", "E_realign.json"))
    ap.add_argument("--only", default=None, help="substring filter on pair names")
    a = ap.parse_args(argv)
    run(a.raw_dir, a.out, only=a.only)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
