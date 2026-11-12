"""Would maker-first execution beat the taker orders the stack runners send? Research only: reads the tape and the journals, places nothing.

python -m apex.maker_exec       writes reports/maker_exec_251.md and .json

Policies, registered before any result was seen:
  A  taker now (baseline): cross at the decision, walking the recorded book for the order's size.
  B  post-only at the best bid (buy) or ask (sell); re-quote each minute to the then best price; whatever is unfilled after 5 min is crossed with a taker order.
  C  as B, crossing after 15 min.
  D  post-only one tick inside the spread when the spread is wider than 2 ticks (at the touch otherwise); re-quote each minute; cross after 5 min.

Fill rules, chosen to be conservative:
  - A quote at an existing level joins the back of the displayed queue. The queue ahead shrinks only by trades at that price from the side that
    hits us (cancellations ahead are never credited). A re-quote that keeps the price keeps the place; one that moves resets to the back.
  - A quote inside the spread has no queue but is filled only by hitting volume printed at or through its price (size-limited: a 1-lot sale
    does not fill a 100-lot bid).
  - Volume printed through our price counts only up to its own size, since in reality our order would have stopped the sweep.
  - Same-side volume never fills a resting order. Partial fills carry over; the rest is crossed at the deadline.
  - Cost per order, bp, against the mainnet tape mid at the decision: side * (avg px - mid) / mid + fees (maker 1.5, taker 4.5 for base tier perps).
    The drift while waiting is charged in full, so a passive fill just before the price runs away costs what it should.
  - Adverse selection: markout of the mid 5, 15 and 60 min after the (last) fill, side * (mid_later - fill px) / mid, bp. Negative = picked off.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.tape_io import hour_path, read_path

from .hl_maker import MAX_BBO_AGE_MS, PERP_MAKER_BP, PERP_TAKER_BP
from .hl_recorder import ROOT

REQUOTE_MS = 60_000
MARKOUTS_MIN = (5, 15, 60)
BOOK_MAX_AGE_MS = 15_000
POLICIES = {"A": {"taker": True, "cross_ms": 0, "inside": False},
            "B": {"taker": False, "cross_ms": 5 * 60_000, "inside": False},
            "C": {"taker": False, "cross_ms": 15 * 60_000, "inside": False},
            "D": {"taker": False, "cross_ms": 5 * 60_000, "inside": True}}
JOURNAL = Path("state/hl_core_exec/stack_max/journal.jsonl")
TESTNET = Path("state/hl_core_exec/stack_max/testnet_fills.jsonl")
LOCAL_UTC_OFFSET_H = 0          # the journal's "ran" is naive but UTC: the tape mid matches its order mids to <1 bp at offset 0, not at +8


@dataclass
class Market:
    """One coin's tape over a window: bbo (time, bid, bid_sz, ask, ask_sz), trades (time, px, sz, side) and book snapshots."""
    bbo: pd.DataFrame
    trades: pd.DataFrame
    book: Optional[pd.DataFrame] = None
    tick: float = 0.0

    def __post_init__(self):
        self.bbo = self.bbo.dropna(subset=["bid", "ask"]).sort_values("time").reset_index(drop=True)
        self.trades = self.trades.sort_values("time", kind="stable").reset_index(drop=True)
        self._bt = self.bbo["time"].to_numpy()
        self._tt = self.trades["time"].to_numpy()
        if self.book is not None and len(self.book):
            self.book = self.book.sort_values(["time", "side", "level"]).reset_index(drop=True)
            self._kt = np.unique(self.book["time"].to_numpy())
        else:
            self._kt = np.array([], dtype=np.int64)
        if not self.tick:
            self.tick = infer_tick(self.bbo, self.book)

    def quote(self, t: int) -> Optional[pd.Series]:
        i = int(np.searchsorted(self._bt, t, side="right")) - 1
        if i < 0 or t - self._bt[i] > MAX_BBO_AGE_MS:
            return None
        q = self.bbo.iloc[i]
        return q if (q["bid"] > 0 and q["ask"] > q["bid"]) else None

    def mid(self, t: int) -> Optional[float]:
        q = self.quote(t)
        return None if q is None else float((q["bid"] + q["ask"]) / 2)

    def prints(self, t0: int, t1: int) -> pd.DataFrame:
        a, b = np.searchsorted(self._tt, t0, side="right"), np.searchsorted(self._tt, t1, side="right")
        return self.trades.iloc[a:b]

    def levels(self, t: int, side: int) -> Optional[List[Tuple[float, float]]]:
        """Levels a taker of this side would eat (asks for a buy), from the newest snapshot no older than BOOK_MAX_AGE_MS."""
        if not len(self._kt):
            return None
        i = int(np.searchsorted(self._kt, t, side="right")) - 1
        if i < 0 or t - self._kt[i] > BOOK_MAX_AGE_MS:
            return None
        snap = self.book[(self.book["time"] == self._kt[i]) & (self.book["side"] == ("A" if side > 0 else "B"))].sort_values("level")
        return list(zip(snap["px"].astype(float), snap["sz"].astype(float))) or None


def infer_tick(bbo: pd.DataFrame, book: Optional[pd.DataFrame]) -> float:
    """Smallest gap between distinct prices seen. Hyperliquid ticks follow 5 significant figures, so this is the tick at the window's price."""
    px = np.concatenate([bbo["bid"].to_numpy(float), bbo["ask"].to_numpy(float)] + ([book["px"].to_numpy(float)] if book is not None and len(book) else []))
    u = np.unique(np.round(px[np.isfinite(px) & (px > 0)], 10))
    if len(u) < 2:
        return 0.0
    d = np.diff(u)
    d = d[d > 0]
    return float(np.round(d.min(), 10)) if len(d) else 0.0


def walk(levels: Optional[List[Tuple[float, float]]], top_px: float, qty: float) -> Tuple[float, bool]:
    """Average price for qty eating levels in order. Falls back to the top price when there is no snapshot; the flag says the book ran out or was missing."""
    if not levels:
        return top_px, False
    left, cost = qty, 0.0
    for px, sz in levels:
        take = min(left, sz)
        cost += take * px
        left -= take
        if left <= 1e-12:
            return cost / qty, True
    cost += left * levels[-1][0]
    return cost / qty, False


def taker(m: Market, t: int, side: int, qty: float) -> Optional[Tuple[float, int]]:
    q = m.quote(t)
    if q is None:
        return None
    top = float(q["ask"] if side > 0 else q["bid"])
    px, _ = walk(m.levels(t, side), top, qty)
    return px, t


def simulate(m: Market, t0: int, side: int, qty: float, policy: str) -> Optional[dict]:
    """One order under one policy. None when the tape has no fresh quote at the decision or at the deadline."""
    p = POLICIES[policy]
    q0 = m.quote(t0)
    if q0 is None or qty <= 0:
        return None
    mid0 = float((q0["bid"] + q0["ask"]) / 2)
    if p["taker"]:
        r = taker(m, t0, side, qty)
        if r is None:
            return None
        px, tf = r
        return _row(m, policy, side, qty, mid0, t0, [(qty, px, PERP_TAKER_BP)], tf, passive_qty=0.0, crossed=True)
    deadline = t0 + p["cross_ms"]
    left = qty
    parts: List[Tuple[float, float, float]] = []
    t, px, queue, last_fill = t0, None, 0.0, None
    while t < deadline and left > 1e-12:
        q = m.quote(t)
        if q is not None:
            bid, ask = float(q["bid"]), float(q["ask"])
            inside = p["inside"] and m.tick > 0 and (ask - bid) > 2 * m.tick + 1e-12
            want = (bid + m.tick if side > 0 else ask - m.tick) if inside else (bid if side > 0 else ask)
            want = round(want, 10)
            if px is None or want != px:
                px = want
                queue = 0.0 if inside else float(q["bid_sz"] if side > 0 else q["ask_sz"])
        seg_end = min(t + REQUOTE_MS, deadline)
        if px is not None:
            tr = m.prints(t, seg_end)
            hit = tr[tr["side"] == ("A" if side > 0 else "B")]     # a seller crossing is what reaches a resting bid
            for tt, tpx, tsz in zip(hit["time"].to_numpy(), hit["px"].to_numpy(float), hit["sz"].to_numpy(float)):
                if side * (tpx - px) > 1e-12:       # printed on the far side of our price: never reaches us
                    continue
                vol = tsz
                if abs(tpx - px) <= 1e-12:          # at our price: the queue ahead goes first
                    eat = min(queue, vol)
                    queue -= eat
                    vol -= eat
                if vol <= 0:
                    continue
                take = min(left, vol)
                parts.append((take, px, PERP_MAKER_BP))
                left -= take
                last_fill = int(tt)
                if left <= 1e-12:
                    break
        t = seg_end
    passive = qty - max(left, 0.0)
    crossed = left > 1e-12
    if crossed:
        r = taker(m, deadline, side, left)
        if r is None:
            return None
        parts.append((left, r[0], PERP_TAKER_BP))
        last_fill = deadline
    return _row(m, policy, side, qty, mid0, t0, parts, last_fill, passive_qty=passive, crossed=crossed)


def _row(m: Market, policy: str, side: int, qty: float, mid0: float, t0: int, parts, t_fill: int, passive_qty: float, crossed: bool) -> dict:
    avg = sum(a * b for a, b, _ in parts) / qty
    fee = sum(a * f for a, _, f in parts) / qty
    out = {"policy": policy, "cost_bp": side * (avg - mid0) / mid0 * 1e4 + fee, "price_bp": side * (avg - mid0) / mid0 * 1e4, "fee_bp": fee,
           "passive_share": passive_qty / qty, "full_passive": not crossed, "crossed": crossed, "wait_s": (t_fill - t0) / 1000, "mid0": mid0, "avg_px": avg}
    for h in MARKOUTS_MIN:
        later = m.mid(t_fill + h * 60_000)
        out[f"markout_{h}m"] = side * (later - avg) / mid0 * 1e4 if later is not None else np.nan
    return out


# ---------- data ----------

def _hour_files(kind: str, t0: int, t1: int, root: Path) -> List[Path]:
    hrs = pd.date_range(pd.Timestamp(t0, unit="ms").floor("h"), pd.Timestamp(t1, unit="ms").floor("h"), freq="h")
    return [p for p in (hour_path(root, kind, h.strftime("%Y-%m-%d"), h.strftime("%H")) for h in hrs) if p.exists()]


class Tape:
    """Reads hour files on demand, keeping only the coins asked for. Trades are de-duplicated on tid like hl_recorder.read_tape."""

    def __init__(self, coins: Sequence[str], root: Path = ROOT):
        self.coins, self.root, self.cache = set(coins), Path(root), {}

    def _load(self, p: Path) -> pd.DataFrame:
        if p not in self.cache:
            d = read_path(p, low_memory=False)
            self.cache[p] = d[d["coin"].isin(self.coins)]
        return self.cache[p]

    def market(self, coin: str, t0: int, t1: int) -> Optional[Market]:
        def get(kind):
            fs = _hour_files(kind, t0 - 60_000, t1, self.root)
            if not fs:
                return pd.DataFrame()
            d = pd.concat([self._load(f) for f in fs], ignore_index=True)
            d = d[(d["coin"] == coin) & (d["time"] >= t0 - 60_000) & (d["time"] <= t1)]
            return d
        bbo, tr, bk = get("bbo"), get("trades"), get("book")
        if not len(bbo):
            return None
        if len(tr):
            tr = tr.drop_duplicates(subset=["coin", "tid"], keep="first")
        else:
            tr = pd.DataFrame(columns=["time", "px", "sz", "side"])
        return Market(bbo, tr, bk if len(bk) else None)

    def drop_before(self, t: int) -> None:
        cut = pd.Timestamp(t, unit="ms").floor("h") - pd.Timedelta(hours=1)
        for p in [p for p in self.cache if pd.Timestamp(f"{p.parent.name} {p.stem.split('.')[0]}:00") < cut]:
            del self.cache[p]


def load_orders(journal: Path = JOURNAL, testnet: Path = TESTNET) -> pd.DataFrame:
    rows = []
    if Path(journal).exists():
        for ln in Path(journal).read_text(encoding="utf-8").splitlines():
            j = json.loads(ln)
            t = pd.Timestamp(j["ran"]) - pd.Timedelta(hours=LOCAL_UTC_OFFSET_H)
            for o in j.get("orders", []):
                rows.append({"src": "paper", "cycle": j["cycle"], "t": int(t.value // 1_000_000), "coin": o["coin"], "side": int(o["side"]), "qty": abs(float(o["qty"])),
                             "usd": abs(float(o["qty"]) * float(o["mid"])), "own_mid": float(o["mid"]), "real_slip_bp": np.nan})
    if Path(testnet).exists():
        for ln in Path(testnet).read_text(encoding="utf-8").splitlines():
            o = json.loads(ln)
            if not o.get("ok") or o.get("kind") != "perp" or not o.get("filled"):
                continue
            t = pd.Timestamp(o["t"]).tz_convert(None)
            rows.append({"src": "testnet", "cycle": o["t"][:13], "t": int(t.value // 1_000_000), "coin": o["coin"], "side": int(o["side"]), "qty": float(o["filled"]),
                         "usd": float(o["filled"]) * float(o["avg_px"]), "own_mid": float(o["mid"]), "real_slip_bp": float(o["slippage_bp"])})
    return pd.DataFrame(rows).sort_values("t").reset_index(drop=True)


def run(orders: pd.DataFrame, root: Path = ROOT) -> pd.DataFrame:
    tape = Tape(orders["coin"].unique(), root)
    span = max(p["cross_ms"] for p in POLICIES.values()) + max(MARKOUTS_MIN) * 60_000 + 2 * 60_000
    out = []
    for i, o in orders.iterrows():
        tape.drop_before(int(o["t"]))
        m = tape.market(o["coin"], int(o["t"]), int(o["t"]) + span)
        base = {"i": i, "src": o["src"], "cycle": o["cycle"], "coin": o["coin"], "usd": o["usd"], "side": o["side"], "own_mid": o["own_mid"], "real_slip_bp": o["real_slip_bp"]}
        if m is None:
            out.append({**base, "policy": None, "on_tape": False})
            continue
        for pol in POLICIES:
            r = simulate(m, int(o["t"]), int(o["side"]), float(o["qty"]), pol)
            out.append({**base, "on_tape": r is not None, **(r or {"policy": pol}), "tick_bp": m.tick / (m.mid(int(o["t"])) or np.nan) * 1e4})
    return pd.DataFrame(out)


# ---------- report ----------

def summarise(res: pd.DataFrame) -> pd.DataFrame:
    ok = res[res["on_tape"] & res["policy"].notna()]
    common = ok.groupby("i")["policy"].nunique()
    ok = ok[ok["i"].isin(common[common == len(POLICIES)].index)]          # only orders every policy could be costed on
    base = ok[ok["policy"] == "A"].set_index("i")["cost_bp"]
    rows = {}
    for pol, g in ok.groupby("policy"):
        g = g.set_index("i")
        diff = base.reindex(g.index) - g["cost_bp"]
        w = g["usd"] / g["usd"].sum()
        cr = g[g["crossed"]]
        fp = g[g["full_passive"]]
        rows[pol] = {"n": len(g), "mean_cost_bp": g["cost_bp"].mean(), "median_cost_bp": g["cost_bp"].median(), "usd_weighted_cost_bp": float((g["cost_bp"] * w).sum()),
                     "se_cost_bp": g["cost_bp"].std(ddof=1) / np.sqrt(len(g)), "saved_vs_A_bp": diff.mean(), "saved_se_bp": diff.std(ddof=1) / np.sqrt(len(g)) if pol != "A" else 0.0,
                     "saved_vs_A_usd_weighted_bp": float((diff * w).sum()), "share_full_passive": g["full_passive"].mean(), "mean_passive_qty_share": g["passive_share"].mean(),
                     "share_crossed": g["crossed"].mean(), "crossed_cost_bp": cr["cost_bp"].mean() if len(cr) else np.nan,
                     "passive_cost_bp": fp["cost_bp"].mean() if len(fp) else np.nan, "median_wait_s_passive": fp["wait_s"].median() if len(fp) else np.nan,
                     **{f"markout_{h}m_passive_bp": fp[f"markout_{h}m"].mean() if len(fp) else np.nan for h in MARKOUTS_MIN},
                     **{f"markout_{h}m_all_bp": g[f"markout_{h}m"].mean() for h in MARKOUTS_MIN}}
    return pd.DataFrame(rows).T


def by_cycle(res: pd.DataFrame) -> dict:
    """Orders in one cycle go out together and share the market's drift, so they are not independent. Cycle means and a cycle-level SE are the honest error bar."""
    ok = res[res["on_tape"] & res["policy"].notna()]
    common = ok.groupby("i")["policy"].nunique()
    ok = ok[ok["i"].isin(common[common == len(POLICIES)].index)]
    base = ok[ok["policy"] == "A"].set_index("i")["cost_bp"]
    out = {}
    for pol in [p for p in POLICIES if p != "A"]:
        g = ok[ok["policy"] == pol].set_index("i").copy()
        g["saved"] = base.reindex(g.index) - g["cost_bp"]
        c = g.groupby(["src", "cycle"]).apply(lambda x: pd.Series({"n": len(x), "usd": x["usd"].sum(), "saved_bp": x["saved"].mean(),
                                                                   "saved_usd_w_bp": (x["saved"] * x["usd"]).sum() / x["usd"].sum(), "full_passive": x["full_passive"].mean()}))
        cyc = {f"{a}|{b}": r.to_dict() for (a, b), r in c.iterrows()}
        summ = {}
        for src in c.index.get_level_values(0).unique():
            cc = c.loc[src]
            reb = cc.iloc[1:] if src == "paper" else cc            # the paper journal's first cycle is the initial build
            summ[src] = {"cycles": len(cc), "cycle_mean_bp": float(cc["saved_bp"].mean()), "cycle_se_bp": float(cc["saved_bp"].std(ddof=1) / np.sqrt(len(cc))) if len(cc) > 1 else np.nan,
                         "cycles_positive": int((cc["saved_bp"] > 0).sum()),
                         "rebalance_usd_weighted_bp": float((reb["saved_usd_w_bp"] * reb["usd"]).sum() / reb["usd"].sum())}
        out[pol] = {"cycles": cyc, "summary": summ}
    return out


def turnover(journal: Path = JOURNAL) -> dict:
    """Notional traded per day from the paper journal, leaving out the first cycle (the initial build)."""
    cyc = []
    for ln in Path(journal).read_text(encoding="utf-8").splitlines():
        j = json.loads(ln)
        cyc.append((pd.Timestamp(j["ran"]), float(j["equity"]), sum(abs(o["qty"] * o["mid"]) for o in j.get("orders", []))))
    if len(cyc) < 2:
        return {}
    days = (cyc[-1][0] - cyc[0][0]).total_seconds() / 86400
    traded = sum(c[2] for c in cyc[1:])
    eq = float(np.mean([c[1] for c in cyc]))
    return {"cycles": len(cyc), "build_usd": cyc[0][2], "rebalance_usd": traded, "days": days, "usd_per_day": traded / days, "equity": eq,
            "annual_turnover_x_equity": traded / days * 365 / eq}


def main() -> None:
    orders = load_orders()
    res = run(orders)
    out = {"orders": len(orders), "by_src": orders["src"].value_counts().to_dict()}
    tv = turnover()
    on = res[res["on_tape"] & (res["policy"] == "A")]
    out["on_tape"] = {s: int(on[on["src"] == s]["i"].nunique()) for s in ("paper", "testnet")}
    out["missing_coins"] = sorted(set(orders["coin"]) - set(res[res["on_tape"]]["coin"]))
    out["turnover"] = tv
    tabs = {}
    for name, part in (("all", res), ("paper", res[res["src"] == "paper"]), ("testnet", res[res["src"] == "testnet"])):
        s = summarise(part)
        tabs[name] = s
        out[name] = json.loads(s.to_json(orient="index"))
    tn = res[(res["src"] == "testnet") & (res["policy"] == "A") & res["on_tape"]]
    out["testnet_real_vs_tape_A"] = {"real_slip_bp": tn["real_slip_bp"].mean(), "tape_A_price_bp": tn["price_bp"].mean(), "n": len(tn)}
    pa = res[(res["src"] == "paper") & (res["policy"] == "A") & res["on_tape"]]
    out["paper_mid_check_bp"] = float(((pa["mid0"] - pa["own_mid"]).abs() / pa["own_mid"] * 1e4).median()) if len(pa) else None
    out["tick_bp_median"] = float(res[res["policy"] == "A"]["tick_bp"].median())
    ann = {}
    for pol in ("B", "C", "D"):
        s = tabs["paper"].loc[pol] if pol in tabs["paper"].index else None
        if s is not None and tv:
            ann[pol] = {"saved_bp": s["saved_vs_A_usd_weighted_bp"], "usd_per_year_at_equity": s["saved_vs_A_usd_weighted_bp"] * 1e-4 * tv["usd_per_day"] * 365,
                        "pct_of_equity_per_year": s["saved_vs_A_usd_weighted_bp"] * 1e-4 * tv["annual_turnover_x_equity"] * 100}
    cy = by_cycle(res)
    out["by_cycle"] = cy
    for pol in ann:
        reb = cy[pol]["summary"]["paper"]["rebalance_usd_weighted_bp"]
        ann[pol].update({"rebalance_only_saved_bp": reb, "rebalance_only_pct_of_equity_per_year": reb * 1e-4 * tv["annual_turnover_x_equity"] * 100})
    a = tabs["paper"].loc["A"]
    out["taker_cost_pct_of_equity_per_year"] = float(a["usd_weighted_cost_bp"]) * 1e-4 * tv["annual_turnover_x_equity"] * 100 if tv else None
    out["annual_saving"] = ann
    Path("reports").mkdir(exist_ok=True)
    Path("reports/maker_exec_251.json").write_text(json.dumps(out, indent=1, default=float), encoding="utf-8")
    res.to_csv(Path("reports/maker_exec_251_orders.csv.gz"), index=False)
    for k, s in tabs.items():
        print(f"\n== {k}\n{s.astype(float).round(2).to_string()}")
    print(json.dumps({p: v["summary"] for p, v in cy.items()}, indent=1, default=float))
    print(json.dumps({k: out[k] for k in ("orders", "on_tape", "missing_coins", "turnover", "testnet_real_vs_tape_A", "paper_mid_check_bp", "tick_bp_median", "taker_cost_pct_of_equity_per_year", "annual_saving")}, indent=1, default=float))


if __name__ == "__main__":
    main()
