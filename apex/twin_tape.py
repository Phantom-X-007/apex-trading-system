"""Clusters 258 to 260 (docs/HL_EDGE.md section 75): one asset listed twice, traded on the recorded order book at real prices.

python -m apex.twin_tape            first read on the whole tape, writes reports/twin_tape_258.json and .md

Research and paper only: reads the recorder's tape and the builder bars, places nothing.

The gap is log(mid a / mid b) less the median of the same ratio over the last 180 closed 4-hour bars (twin_gap's baseline).
Decisions every 5 minutes. Fills reuse apex.maker_exec unchanged: a taker walks the newest recorded book; a resting order joins the
back of the displayed queue, is filled only by opposite-side prints at or through its price, re-quotes each minute and crosses what is
left at its deadline. Fees are trade.xyz's (growth mode maker 0.3, taker 0.9 bp; standard 3 and 9).

`Book` is resumable: it carries open positions and the last decision time in a dict, so the forward run processes only new hours.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .trials import REGISTRY_TRIALS
from . import hl_xyz as x
from .maker_exec import Market, simulate
from .tape_io import hour_path, read_path

TAPE = Path("data/hl/tape")
CACHE = Path("state/research/twin_tape/cache")
PAIRS: Tuple[Tuple[str, str], ...] = tuple(x.TWINS)
COINS = tuple(c for p in PAIRS for c in p)
STEP_MS = 5 * 60_000
BOOK_USD = 10_000.0
LEG_USD = BOOK_USD / 5 / 1.5               # twin_gap's sizing: five pairs at 1.5x capital per pair
MAX_HOLD_MS = 5 * 86_400_000
GATE = 3.0                                  # |gap| must pay this many round trips at the touch
BASE_BARS, BASE_MIN = 180, 60
MAKER_BP = {True: 0.3, False: 3.0}          # growth mode or not
TAKER_BP = {True: 0.9, False: 9.0}
RULES = {
    "twin_tape": {"cluster": 258, "enter": 0.01, "leave": 0.0025, "policy": "A",
                  "what": "SK Hynix, Korea and Japan each listed twice: short the rich listing, buy the cheap one when their gap is 1 % off its 30-day norm, out at 0.25 %. Both legs cross the real spread."},
    "twin_maker": {"cluster": 259, "enter": 0.01, "leave": 0.0025, "policy": "B",
                   "what": "twin_tape's trades with resting limit orders at the best price on both legs, crossing whatever is unfilled after 5 minutes."},
    "twin_tight": {"cluster": 260, "enter": 0.003, "leave": 0.001, "policy": "B",
                   "what": "twin_maker at a third of the gap: in at 0.30 %, out at 0.10 %, since the real cost is a few basis points."},
}
CONTROLS = 30
TRIALS = REGISTRY_TRIALS                 # HL_EDGE 95: the registry's count (apex/trials.py); was 252


# ------------------------------------------------------------------------------------------------ data
def hours(start: pd.Timestamp, end: pd.Timestamp) -> List[pd.Timestamp]:
    return list(pd.date_range(start.floor("h"), end.floor("h"), freq="h"))


COVER_MIN = 5                     # lane F: an hour's bbo must start within this many minutes of the hour and end within it of the next


def covers_hour(d: pd.DataFrame, h: pd.Timestamp) -> bool:
    """Whether a recorded hour runs from near its start to near its end (the bbo ticks every few seconds while the recorder runs)."""
    if not len(d) or "time" not in d:
        return False
    t = pd.to_datetime(d["time"], unit="ms") if np.issubdtype(d["time"].dtype, np.number) else pd.to_datetime(d["time"])
    return t.min() <= h + pd.Timedelta(minutes=COVER_MIN) and t.max() >= h + pd.Timedelta(minutes=60 - COVER_MIN)


def _cached(kind: str, h: pd.Timestamp, root: Path, cache: Path, coins: Sequence[str]) -> Optional[pd.DataFrame]:
    """One hour of one kind, filtered to our coins. A finished hour is cached; the hour still being written is read fresh."""
    src = hour_path(root, kind, h.strftime("%Y-%m-%d"), h.strftime("%H"))
    if not src.exists():
        return None
    finished = h + pd.Timedelta(hours=1, minutes=5) < pd.Timestamp.now(tz="UTC").tz_localize(None)
    c = Path(cache) / kind / h.strftime("%Y-%m-%d") / f"{h:%H}.parquet"
    if finished and c.exists() and c.stat().st_mtime >= src.stat().st_mtime:      # lane F: a source written after the cache was made is read again
        try:
            return pd.read_parquet(c)
        except Exception:                                      # a torn cache file: read the source again
            pass
    try:
        d = read_path(src, low_memory=False)
    except Exception:                                          # a file cut by a reboot: the hour counts as missing
        return None
    d = d[d["coin"].isin(coins)].reset_index(drop=True)
    if kind == "trades" and len(d):
        d = d.drop_duplicates(subset=["coin", "tid"], keep="first")      # each connection replays recent trades
    if finished and kind == "bbo" and not covers_hour(d, h):
        finished = False                                       # lane F: a partly recorded hour is not cached as complete; it is read fresh each time
    if finished:
        c.parent.mkdir(parents=True, exist_ok=True)
        tmp = c.with_suffix(".tmp")
        d.to_parquet(tmp)
        tmp.replace(c)
    return d


def load_markets(start: pd.Timestamp, end: pd.Timestamp, root: Path = TAPE, cache: Path = CACHE, coins: Sequence[str] = COINS) -> Dict[str, Market]:
    parts: Dict[str, List[pd.DataFrame]] = {"bbo": [], "trades": [], "book": []}
    for h in hours(start, end):
        for kind in parts:
            d = _cached(kind, h, root, cache, coins)
            if d is not None and len(d):
                parts[kind].append(d)
    cat = {k: (pd.concat(v, ignore_index=True) if v else pd.DataFrame()) for k, v in parts.items()}
    out = {}
    for c in coins:
        b = cat["bbo"][cat["bbo"]["coin"] == c] if len(cat["bbo"]) else pd.DataFrame()
        if not len(b):
            continue
        t = cat["trades"][cat["trades"]["coin"] == c] if len(cat["trades"]) else pd.DataFrame(columns=["time", "px", "sz", "side"])
        k = cat["book"][cat["book"]["coin"] == c] if len(cat["book"]) else None
        out[c] = Market(b.copy(), t.copy(), k.copy() if k is not None and len(k) else None)
    return out


def baselines(h4: pd.DataFrame) -> Dict[Tuple[str, str], pd.Series]:
    """Median log ratio of the last 180 closed bars, indexed by the time the newest of them closed."""
    out = {}
    for a, b in PAIRS:
        if a in h4 and b in h4:
            g = np.log(h4[a] / h4[b])
            med = g.rolling(BASE_BARS, min_periods=BASE_MIN).median()
            med.index = med.index + pd.Timedelta(hours=4)
            out[(a, b)] = med.dropna()
    return out


def funding_rates(H: pd.DataFrame) -> pd.DataFrame:
    """Hourly funding per coin, ours only."""
    return H.reindex(columns=[c for c in COINS if c in H.columns]) if len(H) else pd.DataFrame()


def held_funding(F: pd.DataFrame, coin: str, side: int, usd: float, t0: int, t1: int) -> float:
    """USD received by one leg between t0 and t1 (ms): longs pay a positive rate. The last known rate is carried past the download."""
    if coin not in F or not usd:
        return 0.0
    a, b = pd.Timestamp(t0, unit="ms"), pd.Timestamp(t1, unit="ms")
    hrs = pd.date_range(a.floor("h") + pd.Timedelta(hours=1), b.floor("h"), freq="h")
    if not len(hrs):
        return 0.0
    r = F[coin].dropna()
    if not len(r):
        return 0.0
    rates = r.reindex(r.index.union(hrs)).ffill().reindex(hrs).fillna(0.0)
    return float(-side * usd * rates.sum())


# ------------------------------------------------------------------------------------------------ the book
class Book:
    """One rule over the three pairs. state: {"last_t": ms of the next decision, "open": {pair: position}, "trades": [...]}."""

    def __init__(self, rule: str, growth: Dict[str, bool], state: Optional[dict] = None, delay_ms: int = 0):
        self.rule, self.cfg, self.growth, self.delay = rule, RULES[rule], growth, delay_ms
        self.state = state or {"last_t": None, "open": {}, "trades": []}

    def _fee_bp(self, coin: str, passive: float) -> float:
        g = bool(self.growth.get(coin, True))
        return passive * MAKER_BP[g] + (1 - passive) * TAKER_BP[g]

    def _leg(self, m: Market, t: int, side: int, qty: float) -> Optional[dict]:
        r = simulate(m, t, side, qty, self.cfg["policy"])
        if r is None:
            return None
        return {"px": float(r["avg_px"]), "mid": float(r["mid0"]), "passive": float(r["passive_share"]), "wait_s": float(r["wait_s"]),
                "fee_usd": self._fee_bp(m_coin(m), float(r["passive_share"])) * 1e-4 * qty * float(r["avg_px"])}

    def run(self, M: Dict[str, Market], base: Dict[Tuple[str, str], pd.Series], F: pd.DataFrame, t0: int, t1: int) -> None:
        """Decisions from max(last_t, t0) up to t1 (ms)."""
        start = self.state["last_t"] if self.state["last_t"] is not None else t0
        start = int(math.ceil(start / STEP_MS) * STEP_MS)
        for t in range(start, t1, STEP_MS):
            for a, b in PAIRS:
                self._step(M, base, F, t, a, b)
        self.state["last_t"] = int(math.ceil(t1 / STEP_MS) * STEP_MS) if t1 > start else start      # the next decision not yet taken

    def _step(self, M, base, F, t: int, a: str, b: str) -> None:
        key = f"{a}|{b}"
        ma, mb = M.get(a), M.get(b)
        if ma is None or mb is None or (a, b) not in base:
            return
        qa, qb = ma.quote(t), mb.quote(t)
        if qa is None or qb is None:
            return
        bs = base[(a, b)]
        i = int(bs.index.searchsorted(pd.Timestamp(t, unit="ms"), side="right")) - 1
        if i < 0:
            return
        mid_a, mid_b = (qa["bid"] + qa["ask"]) / 2, (qb["bid"] + qb["ask"]) / 2
        gap = math.log(mid_a / mid_b) - float(bs.iloc[i])
        pos = self.state["open"].get(key)
        if pos is None:
            if abs(gap) < self.cfg["enter"]:
                return
            hs = lambda q: (q["ask"] - q["bid"]) / ((q["ask"] + q["bid"]) / 2) * 1e4 / 2
            rt = 2 * (hs(qa) + hs(qb)) + 2 * (TAKER_BP[bool(self.growth.get(a, True))] + TAKER_BP[bool(self.growth.get(b, True))])
            if abs(gap) * 1e4 < GATE * rt:
                return
            sign = 1 if gap > 0 else -1
            te = t + self.delay
            qty_a, qty_b = LEG_USD / mid_a, LEG_USD / mid_b
            la, lb = self._leg(ma, te, -sign, qty_a), self._leg(mb, te, sign, qty_b)
            if la is None or lb is None:
                return
            self.state["open"][key] = {"sign": sign, "t": te, "gap": gap, "qty": [qty_a, qty_b], "in": [la, lb]}
            return
        if pos["sign"] * gap > self.cfg["leave"] and t - pos["t"] < MAX_HOLD_MS:
            return
        te = t + self.delay
        sa, sb = -pos["sign"], pos["sign"]
        xa, xb = self._leg(ma, te, -sa, pos["qty"][0]), self._leg(mb, te, -sb, pos["qty"][1])
        if xa is None or xb is None:
            return                                         # no fresh quote: try again at the next decision
        legs = [(a, sa, pos["qty"][0], pos["in"][0], xa), (b, sb, pos["qty"][1], pos["in"][1], xb)]
        price = sum(s * (o["px"] - i_["px"]) * q for _, s, q, i_, o in legs)
        mid = sum(s * (o["mid"] - i_["mid"]) * q for _, s, q, i_, o in legs)
        fees = sum(i_["fee_usd"] + o["fee_usd"] for *_, i_, o in legs)
        fund = sum(held_funding(F, c, s, q * i_["mid"], pos["t"], te) for c, s, q, i_, _ in legs)
        self.state["trades"].append({
            "pair": key, "sign": pos["sign"], "open": pos["t"], "close": te, "gap_in": round(pos["gap"], 6), "gap_out": round(gap, 6),
            "mid_usd": mid, "spread_usd": mid - price, "fee_usd": fees, "funding_usd": fund, "net_usd": price - fees + fund,
            "passive": float(np.mean([l[3]["passive"] for l in legs] + [l[4]["passive"] for l in legs])),
            "legging_s": float(abs(pos["in"][0]["wait_s"] - pos["in"][1]["wait_s"]) + abs(xa["wait_s"] - xb["wait_s"])),
        })
        del self.state["open"][key]


def m_coin(m: Market) -> str:
    return str(m.bbo["coin"].iloc[0]) if "coin" in m.bbo and len(m.bbo) else ""


# ------------------------------------------------------------------------------------------------ scoring
def daily(trades: List[dict], start: pd.Timestamp, end: pd.Timestamp, field: str = "net_usd", sides: Optional[np.ndarray] = None) -> pd.Series:
    idx = pd.date_range(start.floor("D"), end.floor("D"), freq="D")
    r = pd.Series(0.0, index=idx)
    for k, tr in enumerate(trades):
        d = pd.Timestamp(tr["close"], unit="ms").floor("D")
        if field == "control":
            s = sides[k]
            v = s * tr["mid_usd"] - tr["spread_usd"] - tr["fee_usd"] + s * tr["funding_usd"]
        elif field == "double":
            v = tr["net_usd"] - tr["spread_usd"] - tr["fee_usd"]
        elif field == "before":
            v = tr["mid_usd"] + tr["funding_usd"]
        else:
            v = tr[field]
        if d in r.index:
            r[d] += v / BOOK_USD
    return r


def sharpe(r: pd.Series) -> float:
    return float(r.mean() / r.std() * math.sqrt(365)) if len(r) > 1 and r.std() > 0 else 0.0


def evaluate(start: pd.Timestamp, end: pd.Timestamp, root: Path = TAPE, cache: Path = CACHE, xyz_root: Path = x.ROOT, seed: int = 258) -> dict:
    d = x.load(end, xyz_root)
    base = baselines(d["H4"])
    F = funding_rates(d["H"])
    growth = {c: bool(d["growth"].get(c, True)) for c in COINS}
    M = load_markets(start - pd.Timedelta(hours=1), end + pd.Timedelta(minutes=30), root, cache)
    t0, t1 = int(start.value // 1_000_000), int((end - pd.Timedelta(minutes=10)).value // 1_000_000)
    rng = np.random.default_rng(seed)
    out = {"start": str(start), "end": str(end), "coins_taped": sorted(M), "rules": {}}
    for name in RULES:
        b = Book(name, growth)
        b.run(M, base, F, t0, t1)
        late = Book(name, growth, delay_ms=STEP_MS)
        late.run(M, base, F, t0, t1 - STEP_MS)
        tr = b.state["trades"]
        net = daily(tr, start, end)
        ctrl = [sharpe(daily(tr, start, end, "control", rng.choice([-1, 1], size=len(tr)))) for _ in range(CONTROLS)] if tr else [0.0]
        res = {
            "cluster": RULES[name]["cluster"], "what": RULES[name]["what"], "trades": len(tr), "open_at_end": len(b.state["open"]),
            "sharpe": round(sharpe(net), 2), "before_cost": round(sharpe(daily(tr, start, end, "before")), 2),
            "late": round(sharpe(daily(late.state["trades"], start, end)), 2), "double_cost": round(sharpe(daily(tr, start, end, "double")), 2),
            "control_mean": round(float(np.mean(ctrl)), 2), "control_p95": round(float(np.percentile(ctrl, 95)), 2),
            "total": round(float(net.sum()), 5), "days": int(len(net)),
            "mean_net_bp": round(float(np.mean([t["net_usd"] / LEG_USD / 2 * 1e4 for t in tr])), 2) if tr else None,
            "mean_cost_bp": round(float(np.mean([(t["spread_usd"] + t["fee_usd"]) / LEG_USD / 2 * 1e4 for t in tr])), 2) if tr else None,
            "passive_share": round(float(np.mean([t["passive"] for t in tr])), 3) if tr else None,
            "by_pair": {p: sum(1 for t in tr if t["pair"] == p) for p in sorted({t["pair"] for t in tr})},
        }
        res["read"] = read(res)
        res["trade_list"] = tr
        out["rules"][name] = res
    return out


def read(r: dict) -> str:
    if r["trades"] < 10:
        return "too few trades to read"
    ok = r["sharpe"] > 0.75 and r["late"] > 0 and r["double_cost"] > 0 and r["sharpe"] > r["control_mean"]
    return "promising" if ok else "not promising"


def tape_start(root: Path = TAPE) -> pd.Timestamp:
    days = sorted(p.name for p in (Path(root) / "bbo").iterdir() if p.is_dir())
    return pd.Timestamp(days[0]) + pd.Timedelta(days=1)          # the first day is partial


def write_report(res: dict, path: Path = Path("reports/twin_tape_258")) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    slim = {**res, "rules": {k: {kk: vv for kk, vv in v.items() if kk != "trade_list"} for k, v in res["rules"].items()}}
    path.with_suffix(".json").write_text(json.dumps(res, indent=1, default=float), encoding="utf-8")
    rows = ["| Rule | Trades | Sharpe | Before cost | 5 min late | Double cost | Control mean / 95th | Total | Net bp per leg | Cost bp per leg | Resting share | Read |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, v in slim["rules"].items():
        rows.append(f"| `{k}` | {v['trades']} | {v['sharpe']} | {v['before_cost']} | {v['late']} | {v['double_cost']} | {v['control_mean']} / {v['control_p95']} | "
                    f"{v['total']:+.2%} | {v['mean_net_bp']} | {v['mean_cost_bp']} | {v['passive_share']} | {v['read']} |")
    path.with_suffix(".md").write_text(f"# Twin gaps on the tape, {res['start']} to {res['end']}\n\n" + "\n".join(rows) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    a = ap.parse_args()
    start = pd.Timestamp(a.start) if a.start else tape_start()
    end = pd.Timestamp(a.end) if a.end else pd.Timestamp.now(tz="UTC").tz_localize(None).floor("h")
    res = evaluate(start, end)
    write_report(res)
    for k, v in res["rules"].items():
        print(k, {kk: vv for kk, vv in v.items() if kk not in ("trade_list", "what")}, flush=True)


if __name__ == "__main__":
    main()
