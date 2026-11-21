"""Data contracts: for every recorder's and loader's output, its coverage holes, its out-of-order and duplicate timestamps, and the clock domain it is stamped in.

python -m apex.data_contracts                      checks every contract under the current folder, writes reports/data_contracts_<date>.md
python -m apex.data_contracts --days 14 --only hl_tape_trades,wallet_book
python -m apex.data_contracts --list               the registry, one line each, no files read

READ ONLY: it opens files and writes one report. It never changes, moves or deletes data, places no order and reads no key. A research job
(docs/pending/loaders_wiring.md); the Control Center runs it from apex/research_jobs.py.

Why (data-layer review, 2026-11-20). apex/pit_audit.py asks whether a loader's value was known when it is used; scripts/recorder_usage.py asks who reads
a recorder. Neither asks whether the record itself is whole. A recorder that was deaf for 40 minutes writes nothing for them, and a reader that
forward-fills (or diffs) across the hole carries a price through it as if the market had been quiet. This module finds the holes so research can exclude
them, and checks what else goes wrong in a time column:
  holes        a step between consecutive distinct timestamps larger than the contract's `gap_s`, per series (a coin's file, a venue, a symbol), plus
               hour or day files missing between the first and last present. With a connection log (hl_recorder's tape_conn, micro's _conn.jsonl) a hole is
               marked EXPLAINED when a recorded disconnect covers it, and UNEXPLAINED when the recorder simply was not writing (asleep, killed, disk full).
  disorder     a row whose time is earlier than the row before it, in the order the files are read (a replayed trade after a reconnect, a wall clock stepped back)
  duplicates   the same time and key twice (the key is in each contract: a trade is coin and tid, a snapshot row is its time, entity and coin)
  clock        which clock stamps the column: "exchange" (the venue's event or block time), "receipt" (this PC's wall clock when the message was read) or
               "pc" (this PC's clock at a poll or snapshot start); "mixed" is a failure. Where a file carries both a receipt column and an exchange column, the
               median difference is the skew between the clocks: compare across domains only with that allowance (outcome_taker and tape_lab do not yet).
  schema       a required column missing
  implausible  a time before 2020 or after tomorrow: a seconds/milliseconds/microseconds mix-up
A series that never ticks inside `gap_s` by design (a sparse market, a 5-day sample, an event log) has gap_s None and is checked for order and duplicates only.

Bar labels. Every bar loader in APEX labels a bar by its OPEN time (UTC, naive); apex/data/loaders.py says so and Binance's klines, Hyperliquid's candles and
tape_lab's hours all do. A close-labelled series is not registered here. `label` in each contract says "open" or, for a value known only at the period's end
(a day's funding sum, an hourly metric), "open, known at close".

The registry was written from the code on 2026-11-20 (paths and columns are the writers' own). A contract whose files are absent reads NO DATA, never OK.
"""
from __future__ import annotations

import argparse
import gzip
import json
import lzma
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

OUT = Path("reports")
LOOKBACK_DAYS = 30                 # files older than this are not read for the tape-sized contracts; the daily-bar ones are small and read whole
SKEW_FLAG_MS = 1500.0              # |median(receipt - exchange)| above this is a clock problem, not latency
CONN_SLACK_S = 60.0                # a recorded disconnect explains a hole this close to it: the clocks differ by the skew and the silence check by 30 s
MAX_LISTED = 10                    # holes listed per contract in the report, largest first; the counts are of all
PLAUSIBLE = (pd.Timestamp("2020-01-01"), None)         # upper bound is the run's day + 1
OK, FLAG, NO_DATA = "OK", "FLAG", "NO DATA"


@dataclass(frozen=True)
class Contract:
    name: str
    writer: str                                  # module that writes it (docs/DATA_CONTRACTS.md has the cadence and the schema)
    pattern: str                                 # glob under the root; "|" separates alternatives
    time_col: str                                # a column, or "index" (a datetime index)
    unit: str                                    # "ms" | "us" | "iso" | "dt" (already datetimes)
    clock: str                                   # exchange | receipt | pc | mixed
    label: str = ""                              # "open" | "open, known at close" for bars; "" for event or snapshot time
    columns: Tuple[str, ...] = ()                # required columns
    key: Tuple[str, ...] = ()                    # with the time, identifies a row; () skips the duplicate check
    gap_s: Optional[float] = None                # a step larger than this is a hole; None: not checked
    series: Callable[[Path], str] = lambda p: "all"
    file_step: Optional[str] = None              # "h" or "D": one file per hour or day, so a missing file is a hole too
    clock_col: Optional[str] = None              # a column whose value says each row's clock ("exch" | "recv"): more than one value is mixed
    recv_col: Optional[str] = None               # with exch_col: the skew between the clocks
    exch_col: Optional[str] = None
    recv_unit: str = "ms"
    exch_unit: str = "ms"
    conn: Optional[str] = None                   # glob of a connection log (jsonl with event and recv_ms)
    tape: Optional[str] = None                   # layout of apex.tape_io (<root>/<kind>/<day>/<HH>): the kind, so compacted hours are read once
    stale_s: Optional[float] = None              # a recorder whose newest row is older than this has stopped (checked against the run's clock)
    lookback: bool = True                        # apply --days
    note: str = ""


@dataclass
class Hole:
    series: str
    start: pd.Timestamp
    end: pd.Timestamp
    seconds: float
    explained: Optional[bool] = None             # None: no connection log to ask

    def line(self) -> str:
        e = "" if self.explained is None else (" EXPLAINED by a recorded disconnect" if self.explained else " UNEXPLAINED (no disconnect recorded)")
        return f"{self.series}: {self.start} to {self.end} ({_dur(self.seconds)}){e}"


@dataclass
class Report:
    name: str
    files: int = 0
    rows: int = 0
    first: Optional[pd.Timestamp] = None
    last: Optional[pd.Timestamp] = None
    holes: List[Hole] = field(default_factory=list)
    missing_files: List[str] = field(default_factory=list)
    out_of_order: int = 0
    duplicates: int = 0
    implausible: int = 0
    missing_columns: List[str] = field(default_factory=list)
    unreadable: List[str] = field(default_factory=list)
    clock: str = ""
    clock_values: List[str] = field(default_factory=list)
    skew_ms: Optional[float] = None
    flags: List[str] = field(default_factory=list)
    now: Optional[pd.Timestamp] = None

    @property
    def status(self) -> str:
        return NO_DATA if not self.files and not self.unreadable else (OK if not self.flags else FLAG)


def _dur(s: float) -> str:
    s = float(s)
    return f"{s:.0f} s" if s < 120 else (f"{s / 60:.0f} min" if s < 7200 else (f"{s / 3600:.1f} h" if s < 172800 else f"{s / 86400:.1f} days"))


# ------------------------------------------------------------------------------------------------ the registry
def _parent(p: Path) -> str:
    return p.parent.name


def _grand(p: Path) -> str:
    return p.parent.parent.name


def _venue_dir(p: Path) -> str:                    # data/fullrate/<venue>/<day>/<kind>-<HH>.csv.gz
    return p.parent.parent.name


def _micro(p: Path) -> str:                        # data/micro/<symbol>/<book|trades>_<YYYYmmdd_HH>.parquet
    return f"{p.parent.name}/{p.name.split('_')[0]}"


def _file(p: Path) -> str:
    return p.name.split(".")[0]


_TAPE = "data/hl/tape"
_BAR_DAILY = dict(time_col="index", unit="dt", clock="exchange", label="open", gap_s=2 * 86400.0, series=_file)
CONTRACTS: List[Contract] = [
    Contract("hl_tape_trades", "apex/hl_recorder.py", f"{_TAPE}/trades/*/*", "time", "ms", "exchange", columns=("time", "coin", "side", "px", "sz", "tid", "buyer", "seller"),
             key=("coin", "tid"), stale_s=7200.0, gap_s=120.0, file_step="h", conn=f"{_TAPE}_conn/*.jsonl", tape="trades",
             note="the block time of each fill; a reconnect replays recent trades, so duplicates and disorder are expected after one and readers drop_duplicates(coin, tid)"),
    Contract("hl_tape_bbo", "apex/hl_recorder.py", f"{_TAPE}/bbo/*/*", "time", "ms", "exchange", columns=("time", "coin", "bid", "bid_sz", "ask", "ask_sz"),
             key=("coin", "time"), stale_s=7200.0, gap_s=120.0, file_step="h", conn=f"{_TAPE}_conn/*.jsonl", tape="bbo", note="thinned to one a second a coin by the feed's own clock"),
    Contract("hl_tape_book", "apex/hl_recorder.py", f"{_TAPE}/book/*/*", "time", "ms", "exchange", columns=("time", "coin", "side", "level", "px", "sz", "n"),
             key=("coin", "time", "side", "level"), stale_s=7200.0, gap_s=120.0, file_step="h", conn=f"{_TAPE}_conn/*.jsonl", tape="book", note="a depth snapshot every 10 s a coin, 20 levels a side"),
    Contract("hl_tape_ctx", "apex/hl_recorder.py", f"{_TAPE}/ctx/*/*", "time", "ms", "receipt", columns=("time", "coin", "mark", "oracle", "mid", "funding", "premium", "oi", "day_ntl"),
             key=("coin", "time"), stale_s=7200.0, gap_s=300.0, file_step="h", conn=f"{_TAPE}_conn/*.jsonl", tape="ctx",
             note="the feed sends no time on a context message, so `time` is this PC's clock when it was read, and the HOUR FILE is the PC's hour; the other three kinds are on the exchange's"),
    Contract("fullrate_bbo", "apex/fullrate.py", "data/fullrate/*/*/bbo-*.csv.gz", "recv_ms", "ms", "receipt", columns=("recv_ms", "mono_us", "exch_ms", "coin", "bid", "ask"),
             gap_s=60.0, series=_venue_dir, file_step="h", recv_col="recv_ms", exch_col="exch_ms",
             note="ordered by mono_us (steady clock), not recv_ms; conn rows (conn-<HH>.csv.gz) mark every stop of a feed, a hole with a conn row around it is a deaf feed and one without is a quiet market"),
    Contract("fullrate_trades", "apex/fullrate.py", "data/fullrate/*/*/trades-*.csv.gz", "recv_ms", "ms", "receipt", columns=("recv_ms", "mono_us", "exch_ms", "coin", "side", "px", "sz", "tid"),
             key=("coin", "tid"), gap_s=600.0, series=_venue_dir, file_step="h", recv_col="recv_ms", exch_col="exch_ms"),
    Contract("venue_funding", "apex/venue_recorder.py", "data/venues/funding/*/????-??-??.jsonl.gz", "read_at", "iso", "pc", columns=("read_at", "venue", "symbol", "rate", "next_settle_ms"),
             key=("read_at", "symbol"), stale_s=14400.0, gap_s=5400.0, series=_parent, file_step="D", recv_col="read_at", exch_col="venue_ts", recv_unit="iso",
             note="read_at is this PC's clock; venue_ts the venue's own (null for Hyperliquid); one read an hour, so a missed tick is a missing hour; "
                  "Hyperliquid rows from 2026-11-21 also carry venue_recorder.XV_FIELDS (Binance and Bybit predictions, null where absent), not required: older files lack them"),
    Contract("micro_book", "apex/micro/recorder.py", "data/micro/*/book_*.parquet", "ts", "ms", "exchange", columns=("ts", "recv", "bid_px_0", "ask_px_0"), gap_s=30.0,
             series=_micro, clock_col="ts_clock", recv_col="recv", exch_col="ts", conn="data/micro/_conn.jsonl",
             note="`ts_clock` says exch or recv per row (spot's book has no event time); files before 2026-11-20 have no ts_clock and no uid/puid"),
    Contract("micro_trades", "apex/micro/recorder.py", "data/micro/*/trades_*.parquet", "ts", "ms", "exchange", columns=("ts", "recv", "price", "qty", "buyer_maker"),
             series=_micro, clock_col="ts_clock", recv_col="recv", exch_col="ts", conn="data/micro/_conn.jsonl", note="agg_id is consecutive per symbol; apex.data_contracts checks it (agg_id_gaps)"),
    Contract("wallet_book", "apex/wallet_book.py", "state/wallet_book/snaps/*/*.parquet", "started", "dt", "pc", label="hour file = floor(started); known at the hour's close",
             columns=("wallet", "cohort", "av", "coin", "szi", "value", "entry", "liq", "started"), key=("wallet", "coin", "started"), stale_s=14400.0, gap_s=5400.0, file_step="h",
             note="a snapshot is stored under the hour it started in; an hour it could not read is simply absent, and signals() leaves it NaN"),
    Contract("vault_book", "apex/vault_book.py", "state/vault_book/snaps/*/*.parquet", "started", "dt", "pc", label="hour file = floor(started); known at the hour's close",
             columns=("vault", "group", "av", "coin", "started"), key=("vault", "coin", "started"), stale_s=14400.0, gap_s=5400.0, file_step="h"),
    Contract("gate_recorder", "apex/gate_recorder.py", "state/gates/*/*/*.parquet", "at", "dt", "pc", columns=("at",), stale_s=14400.0, gap_s=5400.0, series=_grand, file_step="h",
             note="`at` is the snapshot's own time, the same for every row of the file"),
    Contract("outcome_books", "apex/hl_outcomes.py", "data/hl/outcomes/2*.parquet", "ts", "dt", "pc", columns=("ts", "outcome", "bid", "ask"), key=("ts", "outcome"), stale_s=7200.0, gap_s=1800.0, file_step="D",
             note="one snapshot every 10 minutes, stamped with this PC's clock; the trade feed beside it is on the exchange's"),
    Contract("outcome_trades", "apex/hl_outcomes.py", "data/hl/outcomes/trades/*.jsonl|data/hl/outcomes/trades/*.jsonl.xz", "time", "ms", "exchange", columns=("outcome", "px", "sz", "time", "tid"),
             key=("tid",), note="a file is named by the wall-clock day it was written, so a print can sit in the next day's file; reconnects write a print twice"),
    Contract("shocks", "apex/shocks.py", "state/shocks/*.jsonl", "detected_at", "iso", "pc", columns=("id", "type", "coin", "detected_at", "event_time"), key=("id",),
             note="detected_at is this PC's clock at the scan; event_time is the underlying record's (exchange, receipt or pc, by source), see the event's `source`"),
    Contract("bars_universe", "apex/data/perp_universe.py", "data/universe/*.parquet", note="Binance USD-M daily close, quote volume, funding sum; delisted included", **_BAR_DAILY),
    Contract("bars_universe_ohlcv", "apex/data/perp_ohlcv.py", "data/universe_ohlcv/*.parquet", **_BAR_DAILY),
    Contract("bars_hl_d1", "apex/hl_data.py", "data/hl/d1/*.parquet", note="candles before 2026-11-20 may end with the day still forming", **{**_BAR_DAILY, "clock": "exchange"}),
    Contract("bars_hourly_btc_eth", "apex/data/hourly.py", "data/hourly/hours/*.parquet", time_col="index", unit="dt", clock="exchange", label="open", gap_s=7200.0, series=_file),
    Contract("metrics_1h", "apex/data/metrics.py", "data/metrics/*_1h.parquet", time_col="index", unit="dt", clock="exchange", label="open, known at close", gap_s=7200.0, series=_file,
             note="last 5-minute reading of each hour, labelled by the hour; a day the archive lacks is a hole"),
    Contract("bvol_daily", "apex/data/bvol.py", "data/binance_bvol/*.parquet", time_col="index", unit="dt", clock="exchange", label="open, known at close", gap_s=4 * 86400.0, series=_file,
             note="last reading of each UTC day; weekends and archive gaps make 3-day steps normal"),
    Contract("bars_spot_daily", "apex/data/cross.py", "data/binance_spot/*.parquet", **_BAR_DAILY),
    Contract("bars_tradfi_hourly", "apex/data/cross.py", "data/binance_tradfi/*.parquet", time_col="index", unit="dt", clock="exchange", label="open", series=_file,
             note="TradFi perps trade by their own sessions: no gap rule"),
    Contract("hl_funding_recent", "apex/hl_data.py", "data/hl/funding_recent/*.parquet", time_col="index", unit="dt", clock="exchange", label="settlement time", gap_s=4 * 3600.0, series=_file),
    Contract("notices", "apex/data/notices.py", "data/notices/notices.parquet", "released", "dt", "exchange", columns=("date", "released", "kind", "coin", "title"), key=("coin", "released", "kind"),
             note="`released` is the exchange's release time; `date` is its UTC day"),
    Contract("depth_sampled", "apex/data/depth.py", "data/depth/*.parquet", time_col="index", unit="dt", clock="exchange", label="open, known at close", series=_file,
             note="every fifth day, and only the days a coin is near the list: gaps are by design"),
]
BY_NAME = {c.name: c for c in CONTRACTS}


# ------------------------------------------------------------------------------------------------ reading
def _glob(root: Path, pattern: str) -> List[Path]:
    out: List[Path] = []
    for alt in pattern.split("|"):
        out += [p for p in Path(root).glob(alt) if p.is_file() and not any(part.startswith("_") for part in p.relative_to(root).parts)]
    return sorted(set(out))


_STAMPS = (re.compile(r"(\d{4}-\d{2}-\d{2})[/\\](?:[a-z]+-)?(\d{2})\.[a-z]"), re.compile(r"(\d{8})_(\d{2})\.parquet$"), re.compile(r"(\d{4}-\d{2}-\d{2})\.[a-z]"))


def stamp_of(p: Path) -> Optional[pd.Timestamp]:
    """The hour (or day) a file is named for, from its path; None when the name carries none."""
    s = str(p).replace("\\", "/")
    for rx in _STAMPS:
        m = rx.search(s)
        if m:
            try:
                g = m.groups()
                return pd.Timestamp(f"{g[0]} {g[1]}:00") if len(g) > 1 else pd.Timestamp(g[0])
            except ValueError:
                return None
    return None


def _tape_files(root: Path, c: Contract) -> List[Path]:
    """The tape's own reader of what exists (apex.tape_io.hour_paths): one path per logical hour, a compacted hour read once."""
    from .tape_io import hour_paths
    return hour_paths(Path(root) / c.pattern.split("/" + str(c.tape) + "/")[0], str(c.tape))


def files_of(root: Path, c: Contract, days: Optional[int] = None, now: Optional[pd.Timestamp] = None) -> List[Path]:
    fs = _tape_files(root, c) if c.tape else _glob(root, c.pattern)
    if days and c.lookback:
        now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
        lo = now.floor("D") - pd.Timedelta(days=days)
        fs = [f for f in fs if (stamp_of(f) is None or stamp_of(f) >= lo)]
    return fs


def _columns(p: Path, tape: bool) -> List[str]:
    n = p.name
    if n.endswith(".parquet"):
        import pyarrow.parquet as pq
        return list(pq.read_schema(p).names)
    if n.endswith(".csv.gz") or n.endswith(".csv"):
        if tape:
            from .tape_io import read_path
            return list(read_path(p, nrows=0).columns)
        return list(pd.read_csv(p, nrows=0).columns)
    first = next(iter(_lines(p)), None)
    return list(json.loads(first).keys()) if first else []


def _lines(p: Path):
    opener = lzma.open if p.name.endswith(".xz") else (gzip.open if p.name.endswith(".gz") else open)
    with opener(p, "rt", encoding="utf-8") as f:
        for x in f:
            x = x.strip()
            if x:
                yield x


def _read(p: Path, cols: Sequence[str], tape: bool) -> pd.DataFrame:
    n = p.name
    if n.endswith(".parquet"):
        return pd.read_parquet(p, columns=list(cols))
    if n.endswith(".csv.gz") or n.endswith(".csv"):
        if tape:
            from .tape_io import read_path
            return read_path(p, usecols=list(cols), low_memory=False)
        return pd.read_csv(p, usecols=list(cols), low_memory=False)
    rows = []
    for x in _lines(p):                                  # a half-written last line is not a row
        try:
            r = json.loads(x)
        except ValueError:
            continue
        rows.append({c: r.get(c) for c in cols})
    return pd.DataFrame(rows, columns=list(cols))


def parse_time(s: pd.Series, unit: str) -> pd.Series:
    """UTC-naive datetimes; NaT for what cannot be read. A seconds column read as ms lands in January 1970 and is caught by the 2020 floor."""
    if unit in ("ms", "us"):
        return pd.to_datetime(pd.to_numeric(s, errors="coerce"), unit=unit, errors="coerce")
    if unit == "iso":
        return pd.to_datetime(s, errors="coerce", utc=True).dt.tz_localize(None)
    t = pd.to_datetime(s, errors="coerce")
    return t.dt.tz_convert("UTC").dt.tz_localize(None) if getattr(t.dt, "tz", None) is not None else t


def _conn_intervals(root: Path, glob: str) -> List[Tuple[pd.Timestamp, pd.Timestamp]]:
    """(disconnect, next connect) pairs from a connection log: the deaf stretches the recorder itself knew about. A disconnect with no connect after it runs open."""
    ev = []
    for f in sorted(Path(root).glob(glob)):
        for x in _lines(f):
            try:
                r = json.loads(x)
                ev.append((int(r["recv_ms"]), str(r["event"])))
            except (ValueError, KeyError, TypeError):
                continue
    ev.sort()
    out, down = [], None
    for ms, e in ev:
        if e == "disconnect" and down is None:
            down = ms
        elif e == "connect" and down is not None:
            out.append((pd.Timestamp(down, unit="ms"), pd.Timestamp(ms, unit="ms")))
            down = None
    if down is not None:
        out.append((pd.Timestamp(down, unit="ms"), pd.Timestamp.max))
    return out


def find_holes(t: pd.Series, gap_s: float, series: str = "all", conn: Optional[List[Tuple[pd.Timestamp, pd.Timestamp]]] = None) -> List[Hole]:
    """Steps between consecutive DISTINCT times larger than gap_s. t is a datetime Series in any order."""
    u = pd.Series(t.dropna().unique()).sort_values().reset_index(drop=True)
    if len(u) < 2:
        return []
    d = u.diff().dt.total_seconds()
    out = []
    slack = pd.Timedelta(seconds=CONN_SLACK_S)
    for i in d.index[d > gap_s]:
        a, b = u[i - 1], u[i]
        ex = None if conn is None else any(c0 - slack <= b and c1 + slack >= a for c0, c1 in conn)
        out.append(Hole(series, a, b, float(d[i]), ex))
    return out


def missing_files(stamps: Sequence[pd.Timestamp], step: str) -> List[str]:
    """Hours (or days) with no file between the first and the last present."""
    s = sorted(set(stamps))
    if len(s) < 2:
        return []
    full = pd.date_range(s[0], s[-1], freq="h" if step == "h" else "D")
    have = set(s)
    return [str(x) for x in full if x not in have]


def agg_id_gaps(trades: pd.DataFrame) -> int:
    """Missing aggregate trade ids in the micro recorder's trades, per symbol file already split by the caller: the ids are consecutive, so max - min + 1 - distinct is
    the number of trades never recorded."""
    if "agg_id" not in trades:
        return 0
    a = pd.to_numeric(trades["agg_id"], errors="coerce").dropna().astype("int64")
    return int(a.max() - a.min() + 1 - a.nunique()) if len(a) else 0


def check(c: Contract, root: Path = Path("."), days: Optional[int] = LOOKBACK_DAYS, now: Optional[pd.Timestamp] = None) -> Report:
    """One contract against the files under root. Never raises for a bad file: it is listed as unreadable."""
    root = Path(root)
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    r = Report(c.name, clock=c.clock, now=now)
    files = files_of(root, c, days, now)
    r.files = len(files)
    if not files:
        return r
    index = c.time_col == "index"
    need = [x for x in dict.fromkeys([c.time_col, *c.key, c.clock_col, c.recv_col, c.exch_col]) if x and x != "index"]
    if c.name == "micro_trades":
        need.append("agg_id")
    per: Dict[str, List[pd.DataFrame]] = {}
    clocks: set = set()
    skews: List[float] = []
    for f in files:
        try:
            if index:
                d = pd.DataFrame({"_t": pd.read_parquet(f).index})
            else:
                have = _columns(f, bool(c.tape))
                for x in c.columns:
                    if x not in have and x not in r.missing_columns:
                        r.missing_columns.append(x)
                if c.time_col not in have:
                    continue
                d = _read(f, [x for x in need if x in have], bool(c.tape)).rename(columns={c.time_col: "_t"})
        except Exception as e:                           # a file cut short by a crash is a finding, not a reason to stop
            r.unreadable.append(f"{f.name}: {type(e).__name__}")
            continue
        t = parse_time(d["_t"], c.unit)
        bad = t.isna() | (t < PLAUSIBLE[0]) | (t > now.floor("D") + pd.Timedelta(days=2))
        r.implausible += int(bad.sum())
        d = d.assign(_t=t)[~bad]
        if c.clock_col and c.clock_col in d.columns:
            clocks |= set(map(str, d[c.clock_col].dropna().unique()))
        has = lambda col: col == c.time_col or col in d.columns                      # the time column was renamed to _t above
        if c.recv_col and c.exch_col and has(c.recv_col) and has(c.exch_col):
            rv = d["_t"] if c.recv_col == c.time_col else parse_time(d[c.recv_col], c.recv_unit)
            ex = d["_t"] if c.exch_col == c.time_col else parse_time(d[c.exch_col], c.exch_unit)
            diff = (rv - ex).dt.total_seconds().mul(1000.0).dropna()
            if len(diff):
                skews.append(float(diff.median()))
        r.rows += len(d)
        per.setdefault(c.series(f), []).append(d)
    conn = _conn_intervals(root, c.conn) if c.conn else None
    agg_gaps = 0
    for name in sorted(per):
        d = pd.concat(per[name], ignore_index=True)
        if not len(d):
            continue
        t = d["_t"]
        r.out_of_order += int((t.diff().dt.total_seconds() < 0).sum()) if c.name not in ("fullrate_bbo", "fullrate_trades") else _fullrate_order(d)
        agg_gaps += agg_id_gaps(d) if c.name == "micro_trades" else 0
        keys = [k for k in c.key if k in d.columns]
        if c.key and len(keys) == len(c.key):
            r.duplicates += int(d.duplicated(subset=["_t", *keys]).sum())
        r.first = t.min() if r.first is None else min(r.first, t.min())
        r.last = t.max() if r.last is None else max(r.last, t.max())
        if c.gap_s:
            r.holes += find_holes(t, c.gap_s, name, conn)
    if c.file_step:
        st = [stamp_of(f) for f in files]
        r.missing_files = missing_files([s for s in st if s is not None], c.file_step)
    r.clock_values = sorted(clocks)
    r.skew_ms = float(np.median(skews)) if skews else None
    r.holes.sort(key=lambda h: (-h.seconds, h.series, h.start))
    if agg_gaps:
        r.flags.append(f"{agg_gaps} aggregate trade ids missing in the micro trades")
    _flags(c, r)
    return r


def _fullrate_order(d: pd.DataFrame) -> int:
    """fullrate is ordered by its steady clock; a recv_ms that steps back while mono_us goes on is the PC's wall clock being corrected, which is worth counting."""
    if "mono_us" not in d.columns:
        return int((d["_t"].diff().dt.total_seconds() < 0).sum())
    m = pd.to_numeric(d["mono_us"], errors="coerce")
    return int(((d["_t"].diff().dt.total_seconds() < 0) & (m.diff() > 0)).sum())


def _flags(c: Contract, r: Report) -> None:
    if r.unreadable:
        r.flags.append(f"{len(r.unreadable)} unreadable file(s)")
    if r.missing_columns:
        r.flags.append("schema: missing " + ", ".join(r.missing_columns))
    if r.implausible:
        r.flags.append(f"{r.implausible} time value(s) before 2020 or after tomorrow, or unreadable (a unit mix-up?)")
    if len(r.clock_values) > 1:
        r.flags.append("MIXED clock domains in one column: " + ", ".join(r.clock_values))
    elif r.clock_values == ["recv"]:
        r.flags.append("every row is stamped with receipt time, not the exchange's")
    if r.skew_ms is not None and abs(r.skew_ms) > SKEW_FLAG_MS:
        r.flags.append(f"clock skew: median receipt minus exchange time is {r.skew_ms:.0f} ms")
    if c.stale_s and r.last is not None and r.now is not None and (r.now - r.last).total_seconds() > c.stale_s:
        r.flags.append(f"STALE: newest row {r.last} is {_dur((r.now - r.last).total_seconds())} before this run: the recorder has stopped")
    if r.holes:
        un = [h for h in r.holes if h.explained is False]
        r.flags.append(f"{len(r.holes)} hole(s), {_dur(sum(h.seconds for h in r.holes))} in all" + (f" ({len(un)} with no disconnect recorded)" if r.holes[0].explained is not None else ""))
    if r.missing_files:
        r.flags.append(f"{len(r.missing_files)} hour/day file(s) missing between the first and last")
    if r.out_of_order:
        r.flags.append(f"{r.out_of_order} row(s) earlier than the row before")
    if r.duplicates:
        r.flags.append(f"{r.duplicates} duplicate row(s) on time and key {c.key}")


def run(root: Path = Path("."), days: Optional[int] = LOOKBACK_DAYS, only: Optional[Sequence[str]] = None, now: Optional[pd.Timestamp] = None,
        contracts: Optional[Sequence[Contract]] = None) -> List[Report]:
    cs = [c for c in (contracts if contracts is not None else CONTRACTS) if not only or c.name in only]
    return [check(c, root, days, now) for c in cs]


# ------------------------------------------------------------------------------------------------ the report
def render(reports: Sequence[Report], today: str, contracts: Optional[Dict[str, Contract]] = None) -> str:
    cs = contracts or BY_NAME
    out = [f"# Data contracts, {today}", "",
           "Read-only check of every recorder's and loader's output (apex/data_contracts.py). Holes are what research should exclude, not fill. "
           "NO DATA means no file was found under the folder this ran in, which is not the same as OK.", "",
           "| contract | status | files | rows | from | to | clock | holes | disorder | duplicates |", "|---|---|---|---|---|---|---|---|---|---|"]
    for r in reports:
        out.append(f"| {r.name} | {r.status} | {r.files} | {r.rows} | {r.first or ''} | {r.last or ''} | {r.clock}{'' if r.skew_ms is None else f' (skew {r.skew_ms:.0f} ms)'} | "
                   f"{len(r.holes) + len(r.missing_files)} | {r.out_of_order} | {r.duplicates} |")
    for r in reports:
        if not r.flags and not r.holes:
            continue
        c = cs.get(r.name)
        out += ["", f"## {r.name}", ""]
        if c:
            out.append(f"Writer {c.writer}; clock {c.clock}" + (f"; bar label {c.label}" if c.label else "") + (f". {c.note}" if c.note else "."))
            out.append("")
        out += [f"- {x}" for x in r.flags]
        if r.holes:
            out += ["", f"Largest holes ({min(len(r.holes), MAX_LISTED)} of {len(r.holes)}):"] + [f"- {h.line()}" for h in r.holes[:MAX_LISTED]]
        if r.missing_files:
            out += ["", "Missing files: " + ", ".join(r.missing_files[:MAX_LISTED]) + (f" and {len(r.missing_files) - MAX_LISTED} more" if len(r.missing_files) > MAX_LISTED else "")]
        if r.unreadable:
            out += ["", "Unreadable: " + ", ".join(r.unreadable[:MAX_LISTED])]
    return "\n".join(out) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument("--root", default=".")
    a.add_argument("--days", type=int, default=LOOKBACK_DAYS, help="read only files named for the last N days (daily-bar contracts are read whole); 0 reads all")
    a.add_argument("--only", default="", help="comma-separated contract names")
    a.add_argument("--out", default=str(OUT))
    a.add_argument("--list", action="store_true")
    x = a.parse_args(argv)
    if x.list:
        for c in CONTRACTS:
            print(f"{c.name:22s} {c.clock:9s} {c.pattern}")
        return 0
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    reps = run(Path(x.root), x.days or None, [s for s in x.only.split(",") if s] or None, now)
    text = render(reps, str(now.date()))
    from .fsutil import write_durable
    p = Path(x.out) / f"data_contracts_{now.date()}.md"
    write_durable(p, text, backup=False)
    n = {s: sum(1 for r in reps if r.status == s) for s in (OK, FLAG, NO_DATA)}
    print(f"data contracts: {n[OK]} ok, {n[FLAG]} flagged, {n[NO_DATA]} no data -> {p}")
    for r in reps:
        if r.status == FLAG:
            print(f"  {r.name}: " + "; ".join(r.flags))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
