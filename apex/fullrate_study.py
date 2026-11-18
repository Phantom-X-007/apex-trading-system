"""Reads the full-rate recording (apex.fullrate) and measures the gap between Hyperliquid and Binance USD-M futures, market by market.

python -m apex.fullrate_study                                   every recorded day, the defaults below
python -m apex.fullrate_study --days 7 --binance-taker-bp 4.5 --rtt-ms 5 --out reports/fullrate_study.md

A measurement, not a strategy. It trades nothing and decides nothing. It answers three questions (docs/ARCHITECTURE_REVIEW.md,
"Beyond today's strategies", tier 3): how often is the gap between the venues larger than what a round trip costs, how long does such
a gap last, and what share is still there after a reaction delay plus one Hyperliquid block.

The arithmetic, per market and per direction:
  x_long  = Binance bid / Hyperliquid ask - 1     what buying on Hyperliquid and selling on Binance locks in, at prices that can be hit
  x_short = Hyperliquid bid / Binance ask - 1     the other way round
  net_long = x_long + (the usual x_short) - cost  a round trip gets in at x_long and gets out, later, at x_short
  the usual x_short is its median over the previous BASIS_S seconds, sampled once a second. That takes out the standing difference
  between the two perps (funding keeps them some bp apart for hours: a basis, not a lag) and both spreads on the way out.
  cost = 2 x (Hyperliquid taker + Binance taker) + priority fee: four taker fills. Hyperliquid's 4.5 bp is its base tier; Binance's
  is a parameter (5 bp is its base tier as this repo has always charged it, apex/broad.py).
A gap is a stretch during which one net stays above zero. "Still there" means that net is above zero at the moment start + delay + block.

Clocks. Everything is ordered and timed by mono_us, the recorder's own steady clock at receipt: the only clock both venues share.
The exchanges' stamps are shown in one table (how late each feed arrives) and used for nothing else: Hyperliquid stamps the block,
Binance the transaction, and neither clock is tied to the other or to the recorder's.
Because the stamp is at receipt, the quote an order meets is the one the recording shows one round trip after the decision: the order
takes the way out and the quote it met takes the way back. So "delay" is the recorder's round trip plus thinking time. From Bali that is
126 ms and no less (measured 2026-11-17), so in a Bali recording the 5 and 50 ms columns describe nobody: no order sent from there
arrives that fast, and from that far the two feeds arrive late by different amounts, which can invent or hide a gap shorter than the
difference. Those columns mean something only in a recording made in Tokyo. A Tokyo recording answers all four; its 126 ms column
is a fair stand-in for a trader in Bali.

One block (an ASSUMPTION, not a measurement): Hyperliquid runs post-only orders first, cancels second and takers last inside each
block, so a taker meets the book left after the cancels of the block it lands in. The order is taken to wait one whole block (70 ms,
the review's figure) and to meet the quote the recording shows after it. A gap a maker cancelled within that block is counted as gone.

What it cannot say: that an order would have filled. It sees the best price, not how much was there, who else was racing for it,
what the Binance leg would have slipped, or the two legs landing at different times.
"""
from __future__ import annotations

import argparse
import io
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .fullrate import ROOT, VENUES

HL_TAKER_BP = 4.5
BINANCE_TAKER_BP = 5.0
DELAYS_MS = (5.0, 50.0, 126.0, 250.0)
BLOCK_MS = 70.0
BASIS_S = 300
LOOKAHEAD_S = 60             # how far into the next hour a gap is followed; must exceed fullrate.QUIET_S, so a feed that died at the hour's end is seen to have died
RTT_MS = 126.0
US = 1_000_000
FAR = np.iinfo(np.int64).max
LAG_SAMPLES = 2_000          # receive-minus-exchange times kept per venue per hour: enough for percentiles, bounded for 21 days
FILE_RE = re.compile(r"bbo-(\d{2})\.csv\.gz$")
Quotes = Tuple[np.ndarray, np.ndarray, np.ndarray]             # times in mono_us, bid, ask; NaN where the quote is not known


@dataclass(frozen=True)
class Params:
    hl_taker_bp: float = HL_TAKER_BP
    binance_taker_bp: float = BINANCE_TAKER_BP
    priority_bp: float = 0.0
    delays_ms: Tuple[float, ...] = DELAYS_MS
    block_ms: float = BLOCK_MS
    basis_s: int = BASIS_S
    rtt_ms: float = RTT_MS

    @property
    def cost_bp(self) -> float:
        """In and out on both venues, every fill a taker's. The priority fee is paid once, on the Hyperliquid order that races."""
        return 2 * (self.hl_taker_bp + self.binance_taker_bp) + self.priority_bp


def step(t: np.ndarray, v: np.ndarray, at: np.ndarray) -> np.ndarray:
    """A quote stands until the next one: the last v whose time is at or before each `at`, NaN before the first."""
    if not len(t):
        return np.full(len(at), np.nan)
    i = np.searchsorted(t, at, side="right") - 1
    return np.where(i >= 0, v[np.maximum(i, 0)], np.nan)


def usable(bid: np.ndarray, ask: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """One-sided, empty and crossed books are not quotes anyone can trade against: unknown."""
    ok = (bid > 0) & (ask > bid)
    return np.where(ok, bid, np.nan), np.where(ok, ask, np.nan)


def blank(q: Quotes, venue_t: np.ndarray, marks: np.ndarray) -> Quotes:
    """Makes a venue's quote unknown across each break in its feed. Hyperliquid sends a bbo only when it changes, so nothing arriving
    is normal; nothing arriving because the socket was down is not, and a quote left standing over that hole would show as a gap the moment
    the other venue moved. From just after the venue's last recorded quote before each conn row, until this market's next quote."""
    if not len(marks):
        return q
    i = np.searchsorted(venue_t, marks, side="left") - 1
    since = np.unique(np.where(i >= 0, venue_t[np.maximum(i, 0)] + 1, marks) if len(venue_t) else marks)
    t = np.concatenate([since, q[0]])                          # the hole first, so a quote stamped the same microsecond stands
    order = np.argsort(t, kind="stable")
    hole = np.full(len(since), np.nan)
    return t[order], np.concatenate([hole, q[1]])[order], np.concatenate([hole, q[2]])[order]


def gaps(hl: Quotes, bn: Quotes) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(times, x_long, x_short) in bp at every moment either venue's quote changed."""
    t = np.unique(np.concatenate([hl[0], bn[0]]))
    return t, (step(bn[0], bn[1], t) / step(hl[0], hl[2], t) - 1) * 1e4, (step(hl[0], hl[1], t) / step(bn[0], bn[2], t) - 1) * 1e4


def baseline(t: np.ndarray, x: np.ndarray, basis_s: int) -> np.ndarray:
    """The usual level of x at each time: its median over the last basis_s whole seconds, known only once half of them have a value.
    Each time uses the seconds at or before it, never one after. basis_s 0 takes nothing out: the way out is taken to be at no gap
    and no spread, which is the plain "gap against cost" and counts a standing basis as a gap."""
    if basis_s <= 0:
        return np.where(np.isnan(x), np.nan, 0.0)
    if not len(t) or t[-1] // US <= t[0] // US:
        return np.full(len(t), np.nan)
    first = t[0] // US + 1
    seconds = np.arange(first, t[-1] // US + 1)
    usual = pd.Series(step(t, x, seconds * US)).rolling(basis_s, min_periods=max(basis_s // 2, 1)).median().to_numpy()
    k = t // US - first
    return np.where(k >= 0, usual[np.maximum(k, 0)], np.nan)


def net_gaps(t: np.ndarray, x_long: np.ndarray, x_short: np.ndarray, cost_bp: float, basis_s: int) -> Tuple[np.ndarray, np.ndarray]:
    """What a round trip keeps: in at this moment's price, out at the other direction's usual price, less the cost."""
    return x_long + baseline(t, x_short, basis_s) - cost_bp, x_short + baseline(t, x_long, basis_s) - cost_bp


def exposure(t: np.ndarray, net_long: np.ndarray, net_short: np.ndarray, lo: int, hi: int) -> Tuple[float, float]:
    """(seconds in which both venues and the baseline were known, seconds of those with either net above zero), inside [lo, hi)."""
    dt = np.clip(np.append(t[1:], t[-1:]), lo, hi) - np.clip(t, lo, hi)
    known = ~np.isnan(net_long) & ~np.isnan(net_short)
    return float(dt[known].sum()) / US, float(dt[known & ((net_long > 0) | (net_short > 0))].sum()) / US


def episodes(t: np.ndarray, net: np.ndarray, lo: int, hi: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(start, length in microseconds, cut short) of each stretch above zero that starts inside [lo, hi). Cut short: the quotes
    became unknown or the data ended before the gap did, so its length is a lower bound."""
    above = net > 0
    was = np.concatenate([[False], above])[:-1]
    on, off = np.flatnonzero(above & ~was), np.flatnonzero(~above & was)
    end = np.full(len(on), t[-1] if len(t) else 0)
    end[:len(off)] = t[off]
    cut = np.ones(len(on), dtype=bool)
    cut[:len(off)] = np.isnan(net[off])
    keep = (t[on] >= lo) & (t[on] < hi)
    return t[on][keep], (end - t[on])[keep], cut[keep]


def still_there(t: np.ndarray, net: np.ndarray, starts: np.ndarray, delay_us: int) -> Tuple[np.ndarray, np.ndarray]:
    """(above zero at start + delay, could be judged). Not judged when the quotes are unknown then, or the data ends first."""
    at = starts + delay_us
    v = step(t, net, at)
    judged = (at <= (t[-1] if len(t) else 0)) & ~np.isnan(v)
    return judged & (v > 0), judged


@dataclass
class Tally:
    known_s: float = 0.0
    above_s: float = 0.0
    lengths: List[np.ndarray] = field(default_factory=list)
    cut: int = 0
    still: Dict[float, int] = field(default_factory=dict)
    judged: Dict[float, int] = field(default_factory=dict)

    def add(self, hl: Quotes, bn: Quotes, lo: int, hi: int, p: Params) -> None:
        t, x_long, x_short = gaps(hl, bn)
        if not len(t):
            return
        nets = net_gaps(t, x_long, x_short, p.cost_bp, p.basis_s)
        known, above = exposure(t, nets[0], nets[1], lo, hi)
        self.known_s += known
        self.above_s += above
        for net in nets:
            starts, lengths, cut = episodes(t, net, lo, hi)
            self.lengths.append(lengths)
            self.cut += int(cut.sum())
            for d in p.delays_ms:
                yes, judged = still_there(t, net, starts, int(round((d + p.block_ms) * 1000)))
                self.still[d] = self.still.get(d, 0) + int(yes.sum())
                self.judged[d] = self.judged.get(d, 0) + int(judged.sum())


def read_gz(path: Path) -> Tuple[bytes, bool]:
    """(the CSV, whether the file's end was damaged). The recorder appends whole gzip members; a power cut can leave half of one, and
    this PC has those. Every whole member is read and a damaged tail is dropped and counted, where pandas would refuse the file."""
    raw, out = Path(path).read_bytes(), []
    while raw:
        d = zlib.decompressobj(wbits=31)
        try:
            text = d.decompress(raw)
        except zlib.error:
            return b"".join(out), True
        if not d.eof:
            return b"".join(out), True
        out.append(text)
        raw = d.unused_data
    return b"".join(out), False


@dataclass
class Hour:
    bbo: Dict[str, pd.DataFrame]                               # per venue: mono_us, recv_ms, exch_ms, coin, bid, ask, in receive order
    marks: Dict[str, np.ndarray]                               # per venue: mono_us of every break in its bbo feed
    damaged: int = 0


EMPTY = pd.DataFrame({"mono_us": pd.Series(dtype="int64"), "recv_ms": pd.Series(dtype="int64"), "exch_ms": pd.Series(dtype="float64"),
                      "coin": pd.Series(dtype="object"), "bid": pd.Series(dtype="float64"), "ask": pd.Series(dtype="float64")})


def read_hour(root: Path, day: str, hh: str) -> Hour:
    out = Hour({}, {})
    for v in VENUES:
        frame, marks = EMPTY, np.array([], dtype=np.int64)
        path = Path(root) / v / day / f"bbo-{hh}.csv.gz"
        if path.exists():
            text, bad = read_gz(path)
            out.damaged += bad
            if text:
                d = pd.read_csv(io.BytesIO(text), usecols=list(EMPTY.columns), dtype={"coin": str})
                for c in ("bid", "ask", "exch_ms"):
                    d[c] = pd.to_numeric(d[c], errors="coerce")
                frame = d[list(EMPTY.columns)].sort_values("mono_us", kind="stable", ignore_index=True)
        path = Path(root) / v / day / f"conn-{hh}.csv.gz"
        if path.exists():
            text, bad = read_gz(path)
            out.damaged += bad
            if text:
                d = pd.read_csv(io.BytesIO(text), usecols=["mono_us", "kinds"], dtype={"kinds": str})
                marks = np.sort(d.loc[d["kinds"].fillna("").str.split().map(lambda k: "bbo" in k), "mono_us"].to_numpy(dtype=np.int64))
        out.bbo[v], out.marks[v] = frame, marks
    return out


def hour_keys(root: Path, days: Optional[int] = None) -> List[Tuple[str, str]]:
    """(day, hour) of every hour either venue has a bbo file for, in order; the last `days` recorded days if given."""
    found = set()
    for v in VENUES:
        for p in (Path(root) / v).glob("*/bbo-*.csv.gz"):
            m = FILE_RE.match(p.name)
            if m:
                found.add((p.parent.name, m.group(1)))
    keys = sorted(found)
    if days:
        keep = sorted({d for d, _ in keys})[-days:]
        keys = [k for k in keys if k[0] in keep]
    return keys


def quotes(frame: pd.DataFrame, coin: str, marks: np.ndarray) -> Quotes:
    g = frame[frame["coin"] == coin]
    bid, ask = usable(g["bid"].to_numpy(), g["ask"].to_numpy())
    return blank((g["mono_us"].to_numpy(), bid, ask), frame["mono_us"].to_numpy(), marks)


@dataclass
class Result:
    params: Params
    tallies: Dict[str, Tally] = field(default_factory=dict)
    lags: Dict[str, List[np.ndarray]] = field(default_factory=lambda: {v: [] for v in VENUES})
    hours: int = 0
    rows: int = 0
    damaged: int = 0
    first: str = ""
    last: str = ""


def study(root: Path = ROOT, p: Params = Params(), days: Optional[int] = None) -> Result:
    """One recorded hour at a time, so 21 days never have to fit in memory. Each hour is measured with the end of the hour before it
    (for the baseline and the standing quotes) and the first minute of the hour after it (to follow a gap that starts near the end)."""
    keys = hour_keys(root, days)
    res = Result(p)
    if not keys:
        return res
    res.first, res.last = f"{keys[0][0]} {keys[0][1]}:00", f"{keys[-1][0]} {keys[-1][1]}:59"
    tail = {v: EMPTY for v in VENUES}
    tail_marks = {v: np.array([], dtype=np.int64) for v in VENUES}
    nxt = read_hour(root, *keys[0])
    for i in range(len(keys)):
        cur = nxt
        nxt = read_hour(root, *keys[i + 1]) if i + 1 < len(keys) else Hour({v: EMPTY for v in VENUES}, {v: np.array([], dtype=np.int64) for v in VENUES})
        res.damaged += cur.damaged
        res.hours += 1
        res.rows += sum(len(cur.bbo[v]) for v in VENUES)
        starts = [int(cur.bbo[v]["mono_us"].iloc[0]) for v in VENUES if len(cur.bbo[v])]
        ends = [int(nxt.bbo[v]["mono_us"].iloc[0]) for v in VENUES if len(nxt.bbo[v])]
        lo, hi = min(starts, default=FAR), min(ends, default=FAR)                 # the hour is its own rows, by the steady clock, not the label on the file
        frames, marks = {}, {}
        for v in VENUES:
            head = nxt.bbo[v][nxt.bbo[v]["mono_us"] < hi + LOOKAHEAD_S * US] if hi != FAR else EMPTY
            frames[v] = pd.concat([tail[v], cur.bbo[v], head], ignore_index=True).sort_values("mono_us", kind="stable", ignore_index=True)
            marks[v] = np.sort(np.concatenate([tail_marks[v], cur.marks[v], nxt.marks[v]]))
            lag = (cur.bbo[v]["recv_ms"] - cur.bbo[v]["exch_ms"]).dropna().to_numpy()
            res.lags[v].append(lag[::max(len(lag) // LAG_SAMPLES, 1)])
        for coin in sorted(set(frames["hl"]["coin"]) & set(frames["binance"]["coin"])):
            res.tallies.setdefault(coin, Tally()).add(quotes(frames["hl"], coin, marks["hl"]), quotes(frames["binance"], coin, marks["binance"]), lo, hi, p)
        for v in VENUES:                                                           # carried on: the last basis window, and each market's quote standing at its start
            both = pd.concat([tail[v], cur.bbo[v]], ignore_index=True)
            cut = (hi if hi != FAR else lo) - (p.basis_s + 1) * US
            old = both[both["mono_us"] < cut]
            tail[v] = pd.concat([old.groupby("coin").tail(1), both[both["mono_us"] >= cut]], ignore_index=True).sort_values("mono_us", kind="stable", ignore_index=True)
            kept = np.concatenate([tail_marks[v], cur.marks[v]])
            tail_marks[v] = kept[kept >= (tail[v]["mono_us"].iloc[0] if len(tail[v]) else FAR)]
    return res


def _ms(us: float) -> str:
    return f"{us / 1000:,.0f} ms" if us < 10_000_000 else f"{us / US:,.0f} s"


def report(res: Result) -> str:
    p = res.params
    if not res.tallies:
        return "Nothing to measure yet: no hour under data/fullrate has quotes from both venues. Start the recorder with `python -m apex.fullrate --loop`.\n"
    star = {d: "*" if d < p.rtt_ms else "" for d in p.delays_ms}
    out = ["# Cross-venue gaps at full rate: Hyperliquid against Binance USD-M futures", "",
           "A measurement, not a strategy: it trades nothing and decides nothing.", "",
           f"Recorded {res.first} to {res.last} UTC: {res.hours} hours of files, {res.rows:,} quotes." + (f" {res.damaged} files had a damaged end (a power cut); the whole part of each was read." if res.damaged else ""),
           f"Cost of a round trip: {p.cost_bp:g} bp = 2 x ({p.hl_taker_bp:g} bp Hyperliquid taker + {p.binance_taker_bp:g} bp Binance taker) + {p.priority_bp:g} bp priority fee.",
           (f"A gap is measured over the two perps' usual difference of the last {p.basis_s} seconds" if p.basis_s > 0 else "A gap is the raw difference, with no standing basis taken out and no spread charged on the way out") + ", in prices that can be hit (bid against ask).",
           f"Still there: the gap is above cost at start + delay + one block of {p.block_ms:g} ms (an assumption: cancels run before takers inside a block).", "",
           "| Market | Hours measured | Time above cost | Gaps | Gaps a day | Median length | 90th pct length | Cut short | " + " | ".join(f"Still there, {d:g} ms{star[d]}" for d in p.delays_ms) + " |",
           "|---|---|---|---|---|---|---|---|" + "---|" * len(p.delays_ms)]
    for coin, t in sorted(res.tallies.items()):
        lengths = np.concatenate(t.lengths) if t.lengths else np.array([])
        n = len(lengths)
        cells = [coin, f"{t.known_s / 3600:.1f}", f"{100 * t.above_s / t.known_s:.4f} %" if t.known_s else "n/a", f"{n:,}",
                 f"{n / (t.known_s / 86400):,.1f}" if t.known_s else "n/a", _ms(float(np.median(lengths))) if n else "n/a", _ms(float(np.percentile(lengths, 90))) if n else "n/a", f"{t.cut:,}"]
        cells += [f"{100 * t.still[d] / t.judged[d]:.1f} % of {t.judged[d]:,}" if t.judged.get(d) else "n/a" for d in p.delays_ms]
        out.append("| " + " | ".join(cells) + " |")
    out += ["", "Hours measured: both venues' quotes and the baseline known. Cut short: the feed broke or the data ended before the gap did, so its length is a lower bound.",
            f"Gaps are followed {LOOKAHEAD_S} seconds past the end of their hour, so longer ones show as cut short."]
    if any(star.values()):
        out += ["", f"\\* Faster than this recorder's own round trip to Hyperliquid ({p.rtt_ms:g} ms). No order sent from where this was recorded arrives that fast, and from that far "
                "the two feeds arrive late by different amounts, which can invent or hide gaps shorter than the difference. Read these columns only in a recording made in Tokyo "
                "(run the study there with --rtt-ms set to that server's round trip)."]
    out += ["", "## How late each feed arrives", "",
            "Receive time on the recorder's wall clock less the exchange's own stamp. It mixes the network delay with the error of the recorder's clock, and the two cannot be told apart here. "
            "Shown for reference; no result above uses an exchange's stamp.", "",
            "| Venue | Its stamp | 5th pct | Median | 95th pct |", "|---|---|---|---|---|"]
    for v, what in (("hl", "block time"), ("binance", "transaction time")):
        lag = np.concatenate(res.lags[v]) if res.lags[v] else np.array([])
        out.append(f"| {v} | {what} | " + (" | ".join(f"{x:,.0f} ms" for x in np.percentile(lag, [5, 50, 95])) if len(lag) else "n/a | n/a | n/a") + " |")
    out += ["", "## What this can and cannot say", "",
            "- It shows whether gaps above cost exist, how long they last, and whether they outlast a reaction delay. It cannot show that an order would have filled: "
            "it sees the best price, not the size there, the other takers racing for it, or what the Binance leg would have slipped.",
            "- Every time is the recorder's own receive time, the only clock both venues share. A delay is therefore the round trip from the recorder plus thinking time: "
            "the order takes the way out, and the quote it meets takes the way back to be seen.",
            f"- The same delay is used for both venues. The block wait is a fixed {p.block_ms:g} ms; real blocks vary.",
            "- The quote seen after that block already includes what other takers did in it, so a gap they took counts as gone: this leans against the trade.",
            "- Cost is four taker fills at the fees above. No funding, no slippage beyond the best price, no cost of holding inventory on two exchanges.",
            "- The stamp is taken when the recorder's Python reads a message. A burst on one feed can delay the stamps on the other by the time it takes to handle it.", ""]
    return "\n".join(out)


def main(argv: Optional[Sequence[str]] = None) -> int:
    a = argparse.ArgumentParser(description="How often, how long and how capturable the Hyperliquid/Binance gap is. A measurement: it trades nothing.")
    a.add_argument("--root", type=Path, default=ROOT)
    a.add_argument("--days", type=int, help="the last N recorded days (default all)")
    a.add_argument("--hl-taker-bp", type=float, default=HL_TAKER_BP)
    a.add_argument("--binance-taker-bp", type=float, default=BINANCE_TAKER_BP)
    a.add_argument("--priority-bp", type=float, default=0.0, help="a priority fee on the Hyperliquid order, paid once a round trip")
    a.add_argument("--delays-ms", default=",".join(f"{d:g}" for d in DELAYS_MS))
    a.add_argument("--block-ms", type=float, default=BLOCK_MS)
    a.add_argument("--basis-s", type=int, default=BASIS_S, help="seconds of history that set the two perps' usual difference; 0 compares the raw gap with the cost")
    a.add_argument("--rtt-ms", type=float, default=RTT_MS, help="the recorder's round trip to Hyperliquid: 126 from Bali, about 5 from Tokyo")
    a.add_argument("--out", type=Path, help="also write the report here")
    x = a.parse_args(argv)
    p = Params(x.hl_taker_bp, x.binance_taker_bp, x.priority_bp, tuple(float(d) for d in x.delays_ms.split(",")), x.block_ms, x.basis_s, x.rtt_ms)
    text = report(study(x.root, p, x.days))
    print(text)
    if x.out:
        x.out.parent.mkdir(parents=True, exist_ok=True)
        x.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
