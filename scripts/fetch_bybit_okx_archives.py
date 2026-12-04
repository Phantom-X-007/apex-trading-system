"""Read-only public archive fetcher for Bybit and OKX: funding-rate history and hourly/daily klines, written as atomic CSV (or parquet) with a data-contract manifest.

python scripts/fetch_bybit_okx_archives.py --venue both --symbols BTCUSDT,ETHUSDT,SOLUSDT --kinds funding,kline --start 2024-01-01 --end 2026-11-28 --out data/venues/archives
python scripts/fetch_bybit_okx_archives.py --verify --out data/venues/archives

Track F #8 (docs/APEX_MASTER_STRATEGY.md 14C): unblocks `cross_venue` (270), `funding_exits` (287) and `venue_twins` (272), which wait on Bybit/OKX data.
RUN IT ONLY WHERE THE OWNER MAY LEGALLY USE BYBIT/OKX (counsel's written answer first; a server abroad is for latency, never for reaching a
venue the owner is not eligible for). From the home PC the ISP resolves api.bybit.com and www.okx.com to a sinkhole (202.3.218.137, docs/audit/PC_DIAGNOSTICS_2026-11-21.md section 3); this
script refuses that answer and stops. It never tries another resolver, proxy or mirror: a block is reported, not routed around.

What it does and does not do
  read only    GET requests to two hosts and four public market-data paths (the allow-list below, checked before every request, also for an injected transport). No key, no
               header beyond a generic User-Agent, no POST, no account endpoint. It places nothing.
  fail closed  an HTTP error, a non-JSON body (a block page), a venue error code, a malformed row, a page that does not move the cursor, or more than MAX_PAGES pages raises
               FetchError and writes nothing for that series. A series is never written part-way: the data file and its manifest are each temp-file + fsync + os.replace.
  clocks       every `ts_ms` is the VENUE's own timestamp in UTC milliseconds (settlement time for funding, bar OPEN time for klines). No local clock enters a row; the local
               clock appears only as `fetched_at_ms` in the manifest.
  contract     <file>.manifest.json: schema (columns and dtypes), source (venue, endpoint, symbol, request), sha256 of the data file's bytes, min_ts, max_ts, row_count, and whether
               the rows cover the requested window. `--verify` re-hashes every file and rechecks the manifest.

Column notes. funding: ts_ms, symbol, funding_rate (decimal string as the venue sent it), realized_rate (OKX only; blank for Bybit). kline: ts_ms, open, high, low, close,
volume (BASE coin on both venues: Bybit linear `volume`; OKX `volCcy`, not its contract count `vol`), quote_volume (Bybit `turnover`; OKX `volCcyQuote`). OKX candles still
forming (confirm = 0) are dropped. Prices and rates stay decimal strings in the CSV (lossless); the parquet form holds float64, for research statistics only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
USER_AGENT = "apex-research-archive-fetch/1"                 # generic: no name, no address
SINKHOLE_IPS = frozenset({"202.3.218.137"})                 # the home ISP's block answer for api.bybit.com and www.okx.com
ALLOWED: Dict[str, Tuple[str, Tuple[str, ...]]] = {          # venue -> (host, allowed paths)
    "bybit": ("api.bybit.com", ("/v5/market/funding/history", "/v5/market/kline")),
    "okx": ("www.okx.com", ("/api/v5/public/funding-rate-history", "/api/v5/market/history-candles")),
}
MAX_PAGES = 5000
RETRIES = 4
BACKOFF_S = 1.0
PAUSE_S = 0.25                                              # between requests, well under both venues' public limits
TIMEOUT_S = 20.0
BYBIT_FUNDING_LIMIT, BYBIT_KLINE_LIMIT, OKX_FUNDING_LIMIT, OKX_KLINE_LIMIT = 200, 1000, 100, 100
INTERVALS = {"1h": {"ms": 3_600_000, "bybit": "60", "okx": "1H"}, "1d": {"ms": 86_400_000, "bybit": "D", "okx": "1D"}}
FUNDING_COLS = ["ts_ms", "symbol", "funding_rate", "realized_rate"]
KLINE_COLS = ["ts_ms", "open", "high", "low", "close", "volume", "quote_volume"]
DTYPES = {"ts_ms": "int64", "symbol": "string", "funding_rate": "decimal-string", "realized_rate": "decimal-string-or-empty", "open": "decimal-string",
          "high": "decimal-string", "low": "decimal-string", "close": "decimal-string", "volume": "decimal-string", "quote_volume": "decimal-string"}
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

Transport = Callable[[str, float], Tuple[int, bytes]]        # (url, timeout_s) -> (http status, body)


class FetchError(RuntimeError):
    """Anything that makes a series untrustworthy. Raised, never swallowed; nothing is written for the series."""


class BlockedError(FetchError):
    """The host resolves to the ISP's sinkhole, or answered with something that is not the venue's JSON."""


# ------------------------------------------------------------------------------------------------ transport and request guard
def okx_inst(symbol: str) -> str:
    """BTCUSDT -> BTC-USDT-SWAP (OKX's USDT-margined perpetual)."""
    s = symbol.upper()
    if not s.endswith("USDT") or len(s) <= 4:
        raise ValueError(f"only USDT perpetuals are supported, got {symbol!r}")
    return f"{s[:-4]}-USDT-SWAP"


def guard(url: str) -> Tuple[str, str]:
    """(venue, path) when `url` is an allow-listed public GET on an allow-listed host over https; FetchError otherwise. Run before every request."""
    u = urllib.parse.urlsplit(url)
    for venue, (host, paths) in ALLOWED.items():
        if u.scheme == "https" and u.hostname == host and u.port in (None, 443) and u.path in paths and not u.username and not u.fragment:
            return venue, u.path
    raise FetchError(f"refused: {url!r} is not an allow-listed public market-data URL")


def urllib_transport(resolve: Callable[[str], str] = socket.gethostbyname) -> Transport:
    """The real transport. Refuses a sinkhole answer before connecting; one generic header; follows no redirect off the allow-list (urllib's handler is replaced)."""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(_NoRedirect)

    def get(url: str, timeout: float) -> Tuple[int, bytes]:
        guard(url)
        host = urllib.parse.urlsplit(url).hostname or ""
        ip = resolve(host)
        if ip in SINKHOLE_IPS:
            raise BlockedError(f"{host} resolves to {ip}, the ISP's block page: blocked here, stopping (it never uses another resolver, proxy or server to get past a block)")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, method="GET")
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read() if hasattr(e, "read") else b""
    return get


def get_json(url: str, transport: Transport, sleep: Callable[[float], None] = time.sleep, retries: int = RETRIES, timeout: float = TIMEOUT_S) -> dict:
    """GET with retry on 429/5xx/network errors (exponential back-off). Any other failure, or a body that is not a JSON object, raises FetchError."""
    guard(url)
    last = ""
    for i in range(retries):
        try:
            status, body = transport(url, timeout)
        except BlockedError:
            raise
        except (OSError, urllib.error.URLError) as e:
            status, body, last = 0, b"", f"network error: {e}"
        if status == 200:
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise BlockedError(f"{urllib.parse.urlsplit(url).hostname} answered 200 with a body that is not JSON (a block page?): blocked here, stopping") from None
            if not isinstance(data, dict):
                raise FetchError("response is not a JSON object")
            return data
        if status and status != 429 and status < 500:
            raise FetchError(f"HTTP {status} for {url}")
        last = last or f"HTTP {status}"
        if i < retries - 1:
            sleep(BACKOFF_S * (2 ** i))
    raise FetchError(f"gave up after {retries} tries: {last}")


# ------------------------------------------------------------------------------------------------ row parsing (strict)
def _num(x, what: str) -> str:
    """The decimal string as sent, once it parses as a finite number."""
    s = str(x).strip()
    try:
        v = float(s)
    except ValueError:
        raise FetchError(f"{what}: {x!r} is not a number") from None
    if not math.isfinite(v):
        raise FetchError(f"{what}: {x!r} is not finite")
    return s


def _ts(x, what: str) -> int:
    try:
        t = int(str(x))
    except ValueError:
        raise FetchError(f"{what}: {x!r} is not a millisecond timestamp") from None
    if not 946_684_800_000 <= t < 4_102_444_800_000:       # 2000-01-01 .. 2100-01-01
        raise FetchError(f"{what}: {t} is outside 2000..2100 (seconds sent as milliseconds?)")
    return t


def parse_bybit_funding(page: dict, symbol: str) -> List[list]:
    if page.get("retCode") != 0:
        raise FetchError(f"bybit funding: retCode {page.get('retCode')} {page.get('retMsg')!r}")
    rows = (page.get("result") or {}).get("list")
    if not isinstance(rows, list):
        raise FetchError("bybit funding: no result.list")
    out = []
    for r in rows:
        if not isinstance(r, dict) or r.get("symbol") != symbol:
            raise FetchError(f"bybit funding: row for another symbol or malformed: {r!r}")
        out.append([_ts(r.get("fundingRateTimestamp"), "bybit fundingRateTimestamp"), symbol, _num(r.get("fundingRate"), "bybit fundingRate"), ""])
    return out


def parse_bybit_kline(page: dict) -> List[list]:
    if page.get("retCode") != 0:
        raise FetchError(f"bybit kline: retCode {page.get('retCode')} {page.get('retMsg')!r}")
    rows = (page.get("result") or {}).get("list")
    if not isinstance(rows, list):
        raise FetchError("bybit kline: no result.list")
    out = []
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 7:
            raise FetchError(f"bybit kline: malformed row {r!r}")
        out.append([_ts(r[0], "bybit kline start")] + [_num(r[i], f"bybit kline col {i}") for i in range(1, 7)])
    return out


def parse_okx_funding(page: dict, inst: str, symbol: str) -> List[list]:
    if page.get("code") != "0":
        raise FetchError(f"okx funding: code {page.get('code')!r} {page.get('msg')!r}")
    rows = page.get("data")
    if not isinstance(rows, list):
        raise FetchError("okx funding: no data list")
    out = []
    for r in rows:
        if not isinstance(r, dict) or r.get("instId") != inst:
            raise FetchError(f"okx funding: row for another instrument or malformed: {r!r}")
        realized = r.get("realizedRate")
        out.append([_ts(r.get("fundingTime"), "okx fundingTime"), symbol, _num(r.get("fundingRate"), "okx fundingRate"),
                    _num(realized, "okx realizedRate") if realized not in (None, "") else ""])
    return out


def parse_okx_kline(page: dict) -> List[list]:
    if page.get("code") != "0":
        raise FetchError(f"okx kline: code {page.get('code')!r} {page.get('msg')!r}")
    rows = page.get("data")
    if not isinstance(rows, list):
        raise FetchError("okx kline: no data list")
    out = []
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 9:
            raise FetchError(f"okx kline: malformed row {r!r}")
        if str(r[8]) != "1":                                 # a bar still forming
            continue
        out.append([_ts(r[0], "okx candle ts"), _num(r[1], "okx open"), _num(r[2], "okx high"), _num(r[3], "okx low"), _num(r[4], "okx close"),
                    _num(r[6], "okx volCcy"), _num(r[7], "okx volCcyQuote")])
    return out


# ------------------------------------------------------------------------------------------------ pagination
def _query(host: str, path: str, **params) -> str:
    return f"https://{host}{path}?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})


def fetch_series(venue: str, kind: str, symbol: str, start_ms: int, end_ms: int, transport: Transport, interval: str = "1h",
                 sleep: Callable[[float], None] = time.sleep, pause_s: float = PAUSE_S, max_pages: int = MAX_PAGES) -> Tuple[List[list], dict]:
    """(rows sorted by ts, request description) for one venue/kind/symbol over [start_ms, end_ms]. Pages run newest to oldest; every page must move the cursor
    strictly back or FetchError is raised, and so is exceeding max_pages (a silent truncation would read as a short history)."""
    if venue not in ALLOWED or kind not in ("funding", "kline") or interval not in INTERVALS or start_ms >= end_ms:
        raise ValueError(f"bad request: {venue} {kind} {interval} {start_ms}..{end_ms}")
    host, paths = ALLOWED[venue]
    iv = INTERVALS[interval]
    rows: Dict[int, list] = {}
    cursor = end_ms
    pages = 0
    prev_oldest: Optional[int] = None
    inst = okx_inst(symbol) if venue == "okx" else symbol
    while True:
        pages += 1
        if pages > max_pages:
            raise FetchError(f"{venue} {kind} {symbol}: more than {max_pages} pages; refusing to write a truncated series")
        if venue == "bybit" and kind == "funding":
            url = _query(host, paths[0], category="linear", symbol=symbol, startTime=start_ms, endTime=cursor, limit=BYBIT_FUNDING_LIMIT)
            page = parse_bybit_funding(get_json(url, transport, sleep), symbol)
        elif venue == "bybit":
            url = _query(host, paths[1], category="linear", symbol=symbol, interval=iv["bybit"], start=start_ms, end=cursor, limit=BYBIT_KLINE_LIMIT)
            page = parse_bybit_kline(get_json(url, transport, sleep))
        elif kind == "funding":
            url = _query(host, paths[0], instId=inst, after=(cursor + 1) if pages == 1 else cursor, limit=OKX_FUNDING_LIMIT)
            page = parse_okx_funding(get_json(url, transport, sleep), inst, symbol)
        else:
            url = _query(host, paths[1], instId=inst, bar=iv["okx"], after=(cursor + 1) if pages == 1 else cursor, limit=OKX_KLINE_LIMIT)
            page = parse_okx_kline(get_json(url, transport, sleep))
        if not page:
            break
        oldest = min(r[0] for r in page)
        if prev_oldest is not None and oldest >= prev_oldest:
            raise FetchError(f"{venue} {kind} {symbol}: page did not move the cursor back (oldest {oldest}, previous page's oldest {prev_oldest})")
        prev_oldest = oldest
        for r in page:
            if start_ms <= r[0] <= end_ms:
                rows[r[0]] = r
        if oldest <= start_ms:
            break
        cursor = oldest - 1 if venue == "bybit" else oldest        # bybit's window is inclusive; okx `after` is exclusive
        sleep(pause_s)
    return [rows[t] for t in sorted(rows)], {"venue": venue, "kind": kind, "symbol": symbol, "inst": inst, "interval": interval if kind == "kline" else None,
                                              "start_ms": start_ms, "end_ms": end_ms, "pages": pages}


# ------------------------------------------------------------------------------------------------ output (atomic) and contract
def atomic_write(path: Path, data: bytes, tries: int = 20) -> None:
    """temp file beside the target, fsync, os.replace (retried while Windows holds the target)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for i in range(tries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == tries - 1:
                    raise
                time.sleep(0.05 * (1 + i // 5))
    finally:
        tmp.unlink(missing_ok=True)


def to_csv_bytes(cols: Sequence[str], rows: Sequence[Sequence]) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def to_parquet_bytes(cols: Sequence[str], rows: Sequence[Sequence]) -> bytes:
    import pandas as pd
    df = pd.DataFrame(list(rows), columns=list(cols))
    for c in cols:
        if c == "ts_ms":
            df[c] = df[c].astype("int64")
        elif c not in ("symbol",):
            df[c] = pd.to_numeric(df[c].where(df[c] != ""), errors="coerce").astype("float64")      # a blank (Bybit has no realized rate) becomes NaN
    buf = io.BytesIO()
    df.to_parquet(buf, index=False, compression="snappy")
    return buf.getvalue()


def manifest_for(data: bytes, cols: Sequence[str], rows: Sequence[Sequence], req: dict, fmt: str, now_ms: int) -> dict:
    ts = [r[0] for r in rows]
    step = INTERVALS[req["interval"]]["ms"] if req.get("interval") else 8 * 3_600_000       # a funding gap beyond 8 h is a gap on either venue
    covers = bool(ts) and ts[0] <= req["start_ms"] + step and ts[-1] >= req["end_ms"] - step
    return {"manifest_version": SCHEMA_VERSION, "format": fmt,
            "schema": {"columns": [{"name": c, "dtype": DTYPES[c]} for c in cols], "ts_unit": "ms", "ts_clock": "venue (UTC)", "sorted_by": "ts_ms", "unique_key": "ts_ms"},
            "source": {"venue": req["venue"], "endpoint": ALLOWED[req["venue"]][1][0 if req["kind"] == "funding" else 1], "host": ALLOWED[req["venue"]][0],
                       "symbol": req["symbol"], "inst": req["inst"], "kind": req["kind"], "interval": req.get("interval"),
                       "request": {"start_ms": req["start_ms"], "end_ms": req["end_ms"], "pages": req["pages"]}},
            "sha256": hashlib.sha256(data).hexdigest(), "min_ts": ts[0] if ts else None, "max_ts": ts[-1] if ts else None, "row_count": len(rows),
            "covers_request": covers, "fetched_at_ms": int(now_ms)}


def out_paths(out: Path, venue: str, kind: str, symbol: str, fmt: str, interval: str) -> Tuple[Path, Path]:
    name = f"{symbol}.{fmt}" if kind == "funding" else f"{symbol}_{interval}.{fmt}"
    d = Path(out) / venue / kind
    return d / name, d / (name + ".manifest.json")


def write_series(out: Path, rows: List[list], req: dict, fmt: str = "csv", now_ms: Optional[int] = None) -> dict:
    if not rows:
        raise FetchError(f"{req['venue']} {req['kind']} {req['symbol']}: no rows in the window; nothing written")
    if fmt not in ("csv", "parquet"):
        raise ValueError(f"unknown format {fmt!r}")
    cols = FUNDING_COLS if req["kind"] == "funding" else KLINE_COLS
    data = to_csv_bytes(cols, rows) if fmt == "csv" else to_parquet_bytes(cols, rows)
    mf = manifest_for(data, cols, rows, req, fmt, int(time.time() * 1000) if now_ms is None else now_ms)
    path, mpath = out_paths(out, req["venue"], req["kind"], req["symbol"], fmt, req.get("interval") or "")
    atomic_write(path, data)                                 # data first: a manifest never describes a file that is not there
    atomic_write(mpath, (json.dumps(mf, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    return {"path": str(path), "manifest": str(mpath), **{k: mf[k] for k in ("sha256", "min_ts", "max_ts", "row_count", "covers_request")}}


def verify(out: Path) -> List[str]:
    """Problems found under `out` (empty list = every file matches its manifest: bytes, row count, first and last stamp, order, uniqueness)."""
    problems: List[str] = []
    for mpath in sorted(Path(out).rglob("*.manifest.json")):
        try:
            mf = json.loads(mpath.read_text(encoding="utf-8"))
            path = mpath.with_name(mpath.name[: -len(".manifest.json")])
            data = path.read_bytes()
        except (OSError, ValueError) as e:
            problems.append(f"{mpath}: unreadable ({e})")
            continue
        if hashlib.sha256(data).hexdigest() != mf.get("sha256"):
            problems.append(f"{path}: sha256 differs from the manifest")
            continue
        try:
            if mf.get("format") == "csv":
                rows = list(csv.DictReader(io.StringIO(data.decode("utf-8"))))
                ts = [int(r["ts_ms"]) for r in rows]
            else:
                import pandas as pd
                ts = [int(t) for t in pd.read_parquet(io.BytesIO(data))["ts_ms"]]
        except Exception as e:                              # any parse failure is a failed check, not a crash
            problems.append(f"{path}: cannot be parsed ({e})")
            continue
        if len(ts) != mf.get("row_count") or (ts and (ts[0] != mf.get("min_ts") or ts[-1] != mf.get("max_ts"))):
            problems.append(f"{path}: row_count/min_ts/max_ts differ from the manifest")
        elif ts != sorted(set(ts)):
            problems.append(f"{path}: ts_ms not strictly increasing")
    return problems


# ------------------------------------------------------------------------------------------------ CLI
def _ms(day: str) -> int:
    t = time.strptime(day, "%Y-%m-%d")
    import calendar
    return calendar.timegm(t) * 1000


def run(venues: Iterable[str], symbols: Iterable[str], kinds: Iterable[str], start_ms: int, end_ms: int, out: Path, transport: Transport, fmt: str = "csv",
        interval: str = "1h", sleep: Callable[[float], None] = time.sleep, now_ms: Optional[int] = None, force: bool = False) -> List[dict]:
    """Every (venue, kind, symbol) series, one at a time. A series already on disk whose manifest verifies and whose request is the same is skipped unless `force`."""
    done: List[dict] = []
    for venue in venues:
        for kind in kinds:
            for symbol in symbols:
                path, mpath = out_paths(Path(out), venue, kind, symbol, fmt, interval)
                if not force and mpath.exists():
                    try:
                        old = json.loads(mpath.read_text(encoding="utf-8"))
                        same = old["source"]["request"]["start_ms"] == start_ms and old["source"]["request"]["end_ms"] == end_ms
                        if same and hashlib.sha256(path.read_bytes()).hexdigest() == old["sha256"]:
                            done.append({"path": str(path), "skipped": "already fetched and verified", "row_count": old["row_count"]})
                            continue
                    except (OSError, ValueError, KeyError):
                        pass
                rows, req = fetch_series(venue, kind, symbol, start_ms, end_ms, transport, interval, sleep)
                done.append(write_series(Path(out), rows, req, fmt, now_ms))
    return done


def main(argv: Optional[List[str]] = None, transport: Optional[Transport] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--venue", choices=["bybit", "okx", "both"], default="both")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS), help="USDT perpetuals, e.g. BTCUSDT,ETHUSDT")
    ap.add_argument("--kinds", default="funding,kline")
    ap.add_argument("--interval", choices=sorted(INTERVALS), default="1h")
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default=time.strftime("%Y-%m-%d", time.gmtime()))
    ap.add_argument("--out", default="data/venues/archives")
    ap.add_argument("--format", choices=["csv", "parquet"], default="csv")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--verify", action="store_true", help="re-hash every file under --out against its manifest and exit")
    a = ap.parse_args(argv)
    if a.verify:
        bad = verify(Path(a.out))
        for p in bad:
            print("PROBLEM:", p, file=sys.stderr)
        print(f"verify: {'OK' if not bad else str(len(bad)) + ' problem(s)'}")
        return 1 if bad else 0
    venues = ["bybit", "okx"] if a.venue == "both" else [a.venue]
    try:
        res = run(venues, [s.strip().upper() for s in a.symbols.split(",") if s.strip()], [k.strip() for k in a.kinds.split(",") if k.strip()],
                  _ms(a.start), _ms(a.end), Path(a.out), transport or urllib_transport(), a.format, a.interval, force=a.force)
    except FetchError as e:
        print(f"FETCH FAILED (nothing written for the failing series): {e}", file=sys.stderr)
        return 2
    for r in res:
        print(json.dumps(r, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
