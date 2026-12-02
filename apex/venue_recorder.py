"""Forward multi-venue funding recorder (APEX 2.0): once an hour, each venue's current funding rate, next settlement time and funding interval per symbol.

python -m apex.venue_recorder        one read of every venue now (scripts/fund_tick.py does this each hour)
python -m apex.venue_recorder show   the newest read per venue and the last run's outcomes

Why (audit 2026-11-20, findings 9 and 10): apex/venue_profiles treated one interval as the venue's clock, but Binance symbols settle every 8, 4 or
1 hour and Bybit and OKX carry their own interval too. A venue keeps no history of what the interval was, so the only way to cost a cross-venue
carry book on the real clock later is to write it down now. `interval_of` hands the recorded interval to venue_profiles.settlements:

    settlements("binance", start, end, interval_h=interval_of("binance", "BTCUSDT"))      # None -> the profile's default

Public endpoints, no keys, nothing is sent to any venue except a read. Nothing here trades.
  binance      GET  fapi.binance.com/fapi/v1/premiumIndex   (rate, next settlement, time) plus GET /fapi/v1/fundingInfo (the interval)
  bybit        GET  api.bybit.com/v5/market/tickers?category=linear   (fundingRate, nextFundingTime, fundingIntervalHour)
  okx          GET  www.okx.com/api/v5/public/funding-rate?instId=ANY (rate, fundingTime, nextFundingTime; interval = their difference)
  hyperliquid  POST api.hyperliquid.xyz/info {"type": "predictedFundings"}   (the HlPerp entry: rate, nextFundingTime, fundingIntervalHours;
               the BinPerp and BybitPerp entries ride on the same row, XV_FIELDS below)

REACHABILITY, honestly: this PC's Windows side reaches Hyperliquid and Binance. Whether Bybit and OKX answer from it is UNKNOWN (OKX has failed on DNS
here before, 2026-11-19). Each venue runs and fails on its own, so a dead one costs nothing but its own line in the run log. Field names below are from
each venue's public documentation as remembered on 2026-11-20 and were NOT checked against a live reply from this build (the cloud has no network): the
first real read on the PC is the check. A reply that does not parse is recorded as that venue's failure, never as a wrong row.
Binance's fundingInfo lists only symbols whose interval, cap or floor was changed; a symbol it omits is on the default 8 h (interval_src "default").
If fundingInfo itself fails the interval is left None (interval_src None), not guessed.

Files: data/venues/funding/<venue>/<YYYY-MM-DD>.jsonl.gz, one line per symbol per read (UTC date of the read):
  read_at (ISO, this PC's clock), venue_ts (the venue's own stamp in ms, or null where it gives none: Hyperliquid), venue, symbol, rate (per
  interval, as a fraction), next_settle_ms, interval_h (number or null), interval_src (fundingInfo | default | reply | derived | null)
  Hyperliquid rows from 2026-11-21 also carry XV_FIELDS, the same reply's prediction for that coin on Binance and Bybit (null where it has none):
  bin_rate, bin_next_ms, bin_interval_h, bybit_rate, bybit_next_ms, bybit_interval_h. Rows written before then lack them.
Run log: data/venues/funding/_runs/<YYYY-MM-DD>.jsonl.gz, one line per venue per run: read_at, venue, ok, rows, error (type and short text), seconds;
  Hyperliquid's line adds xv: {bin: coins with a Binance prediction, bybit: the same for Bybit, unknown: entries of an unexpected shape, sample: one of them}.
Size: about 2,000 symbols an hour is roughly 10 MB a day; apex/compact is not wired to it.
"""
from __future__ import annotations

import argparse
import gzip
import json
import threading
import time
import urllib.error
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .tape_io import ensure_clean_gzip_tail

ROOT = Path("data/venues/funding")
TIMEOUT_S = 6.0            # per HTTP call: a dead network is a few seconds a venue, not minutes (scripts/fund_tick.py adds a process limit on top)
DEADLINE_S = 25.0          # all venues together; a venue still waiting at this point (a DNS lookup the socket timeout does not cover) is recorded as timed out
RETRY_ATTEMPTS = 3         # bounded retries on transient socket resets (e.g. Windows WinError 10054 on Bybit/OKX/Binance)
RETRY_BACKOFF_S = 0.5      # 0.5s, 1.0s exponential backoff (max 1.5s extra wait, well inside DEADLINE_S)
BINANCE = "https://fapi.binance.com"
BYBIT = "https://api.bybit.com"
OKX = "https://www.okx.com"
HYPERLIQUID = "https://api.hyperliquid.xyz/info"
BINANCE_DEFAULT_H = 8      # fundingInfo omits symbols on the default interval

Get = Callable[..., object]
Post = Callable[..., object]


def _is_transient_net_error(exc: BaseException) -> bool:
    """True for transient transport/socket resets (ConnectionResetError 10054, TimeoutError, URLError, OSError); False for HTTP/SSL errors."""
    import requests
    if isinstance(exc, (urllib.error.HTTPError, requests.HTTPError, requests.exceptions.SSLError)):
        return False
    return isinstance(exc, (ConnectionResetError, ConnectionError, TimeoutError, urllib.error.URLError, OSError,
                            requests.ConnectionError, requests.Timeout))


def _get(url: str, params: Optional[dict] = None, timeout: float = TIMEOUT_S, *, attempts: int = RETRY_ATTEMPTS,
         backoff_s: float = RETRY_BACKOFF_S, sleep: Callable[[float], None] = time.sleep):
    import requests
    tries = max(1, int(attempts))
    for attempt in range(tries):
        try:
            with requests.get(url, params=params, timeout=timeout, headers={"Connection": "close"}) as r:
                r.raise_for_status()
                return r.json()
        except Exception as exc:
            if attempt + 1 >= tries or not _is_transient_net_error(exc):
                raise
            sleep(backoff_s * (2 ** attempt))


def _post(url: str, body: dict, timeout: float = TIMEOUT_S, *, attempts: int = RETRY_ATTEMPTS,
          backoff_s: float = RETRY_BACKOFF_S, sleep: Callable[[float], None] = time.sleep):
    import requests
    from . import ratelimit as rl
    is_hl = "hyperliquid" in (url or "")
    tries = max(1, int(attempts))
    for attempt in range(tries):
        if is_hl:
            rl.acquire(rl.info_weight(body), "research", rl.bucket_for(url))
        try:
            with requests.post(url, json=body, timeout=timeout, headers={"Connection": "close"}) as r:
                r.raise_for_status()
                ans = r.json()
            break
        except Exception as exc:
            if attempt + 1 >= tries or not _is_transient_net_error(exc):
                raise
            sleep(backoff_s * (2 ** attempt))
    if is_hl and isinstance(ans, list):
        extra = rl.items_weight(body, len(ans))
        if extra:
            rl.charge(extra, rl.bucket_for(url))
    return ans


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _ms(x) -> Optional[int]:
    v = _f(x)
    return int(v) if v else None


def _hours(x) -> Optional[float]:
    v = _f(x)
    if v is None or v <= 0:
        return None
    return int(v) if float(v).is_integer() else v


def _row(venue: str, symbol, rate, venue_ts, next_ms, interval, src, read_at: str) -> Optional[dict]:
    r = _f(rate)
    if not symbol or r is None:
        return None
    return {"read_at": read_at, "venue_ts": venue_ts, "venue": venue, "symbol": str(symbol), "rate": r, "next_settle_ms": next_ms, "interval_h": interval, "interval_src": src}


# ------------------------------------------------------------------------------------------------ one reader per venue
def read_binance(get: Get, post: Post, read_at: str) -> List[dict]:
    prem = get(f"{BINANCE}/fapi/v1/premiumIndex", timeout=TIMEOUT_S)
    if not isinstance(prem, list):
        raise ValueError("premiumIndex: not a list")
    try:
        info = get(f"{BINANCE}/fapi/v1/fundingInfo", timeout=TIMEOUT_S)
        interval = {i["symbol"]: _hours(i.get("fundingIntervalHours")) for i in info if isinstance(i, dict) and "symbol" in i}
    except Exception:                                                  # the rates are still worth writing; their interval is then unknown
        interval = None
    out = []
    for p in prem:
        sym = p.get("symbol")
        if interval is None:
            h, src = None, None
        elif interval.get(sym):
            h, src = interval[sym], "fundingInfo"
        else:
            h, src = BINANCE_DEFAULT_H, "default"
        row = _row("binance", sym, p.get("lastFundingRate"), _ms(p.get("time")), _ms(p.get("nextFundingTime")), h, src, read_at)
        if row:
            out.append(row)
    return out


def read_bybit(get: Get, post: Post, read_at: str) -> List[dict]:
    j = get(f"{BYBIT}/v5/market/tickers", params={"category": "linear"}, timeout=TIMEOUT_S)
    if not isinstance(j, dict) or j.get("retCode") not in (0, "0", None):
        raise ValueError(f"tickers: retCode {j.get('retCode') if isinstance(j, dict) else type(j).__name__}")
    ts = _ms(j.get("time"))
    out = []
    for t in (j.get("result") or {}).get("list") or []:
        h = _hours(t.get("fundingIntervalHour"))
        row = _row("bybit", t.get("symbol"), t.get("fundingRate"), ts, _ms(t.get("nextFundingTime")), h, "reply" if h else None, read_at)
        if row and t.get("fundingRate") not in ("", None):             # dated futures carry an empty rate
            out.append(row)
    return out


def read_okx(get: Get, post: Post, read_at: str) -> List[dict]:
    j = get(f"{OKX}/api/v5/public/funding-rate", params={"instId": "ANY"}, timeout=TIMEOUT_S)
    if not isinstance(j, dict) or j.get("code") not in ("0", 0):
        raise ValueError(f"funding-rate: code {j.get('code') if isinstance(j, dict) else type(j).__name__}")
    out = []
    for d in j.get("data") or []:
        this, nxt = _ms(d.get("fundingTime")), _ms(d.get("nextFundingTime"))
        h = _hours((nxt - this) / 3_600_000) if this and nxt and nxt > this else None
        row = _row("okx", d.get("instId"), d.get("fundingRate"), _ms(d.get("ts")), this, h, "derived" if h else None, read_at)
        if row:
            out.append(row)
    return out


# The same predictedFundings reply also carries each coin's predicted rate on Binance ("BinPerp") and Bybit ("BybitPerp"), keyed by
# Hyperliquid's own coin name (kPEPE, not 1000PEPEUSDT). Until 2026-11-21 that part was thrown away. It is the only same-day Binance funding
# this PC can read live (the audit of 2026-11-21, idea 1: the live carry sees Binance a day late; docs/pending/audit_carry_sameday.md).
# It is added to each Hyperliquid row as the columns below, None where the reply has no entry for that venue; nothing the row held before
# changes. The shape, [coin, [[venue, {fundingRate, nextFundingTime, fundingIntervalHours}], ...]], is the one tests/test_venue_recorder.py
# fakes. It was written from the venue's documentation as remembered and is NOT checked against a live reply (the cloud has no network): an
# entry of any other shape is counted and one example is kept in the run log (`xv`), never written as a rate.
XV_VENUES = (("BinPerp", "bin"), ("BybitPerp", "bybit"))
XV_FIELDS = tuple(f"{p}_{k}" for _, p in XV_VENUES for k in ("rate", "next_ms", "interval_h"))


class Rows(list):
    """A reader's rows, with notes for its line in the run log (record() adds them)."""
    notes: dict


def _cross_venue(venues, notes: dict) -> dict:
    """The BinPerp and BybitPerp entries of one coin as XV_FIELDS. A venue absent, or listed with null (a coin that venue does not list), is
    None; an entry that is neither null nor a dict with a numeric fundingRate is unknown: None, counted in notes, the first one kept."""
    out = {f: None for f in XV_FIELDS}
    for name, p in XV_VENUES:
        entry = [v for v in venues if isinstance(v, (list, tuple)) and len(v) >= 2 and v[0] == name]
        if not entry:
            continue
        e = entry[0][1]
        if e is None:
            continue
        rate = _f(e.get("fundingRate")) if isinstance(e, dict) else None
        if rate is None:
            notes["unknown"] = notes.get("unknown", 0) + 1
            notes.setdefault("sample", f"{name}: {json.dumps(e, default=str)[:160]}")
            continue
        notes[p] = notes.get(p, 0) + 1
        out[f"{p}_rate"], out[f"{p}_next_ms"], out[f"{p}_interval_h"] = rate, _ms(e.get("nextFundingTime")), _hours(e.get("fundingIntervalHours"))
    return out


def read_hyperliquid(get: Get, post: Post, read_at: str) -> List[dict]:
    j = post(HYPERLIQUID, {"type": "predictedFundings"}, timeout=TIMEOUT_S)
    if not isinstance(j, list):
        raise ValueError("predictedFundings: not a list")
    out = Rows()
    out.notes = {}
    for item in j:
        try:
            coin, venues = item[0], item[1]
            own = next(v[1] for v in venues if v[0] == "HlPerp")       # Hyperliquid's own entry is this venue's row; the others go in XV_FIELDS
        except (IndexError, KeyError, TypeError, StopIteration):
            continue
        h = _hours(own.get("fundingIntervalHours")) or 1
        row = _row("hyperliquid", coin, own.get("fundingRate"), None, _ms(own.get("nextFundingTime")), h, "reply" if own.get("fundingIntervalHours") else "default", read_at)
        if row:
            row.update(_cross_venue(venues, out.notes))
            out.append(row)
    return out


READERS: Dict[str, Callable[[Get, Post, str], List[dict]]] = {"binance": read_binance, "bybit": read_bybit, "okx": read_okx, "hyperliquid": read_hyperliquid}


# ------------------------------------------------------------------------------------------------ files
def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _append(path: Path, rows: List[dict]) -> None:
    """Appended as one gzip member per read: about 10 MB a day as plain text across four venues (review, 2026-11-20), about a tenth gzipped.
    Concatenated members are one valid gzip file, and a truncated tail is salvaged/rotated before appending so new members are never poisoned."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ensure_clean_gzip_tail(path)
    payload = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows).encode("utf-8")
    with open(path, "ab") as f:
        f.write(gzip.compress(payload))


def record(root: Path = ROOT, now: Optional[datetime] = None, get: Get = _get, post: Post = _post, venues: Optional[Dict[str, Callable]] = None,
           deadline_s: float = DEADLINE_S) -> dict:
    """One read of every venue. Each runs in its own thread and fails alone: its failure goes to the run log, the others are written regardless."""
    now = now or _utc_now()
    read_at = now.isoformat(timespec="seconds")
    day = now.strftime("%Y-%m-%d")
    readers = venues if venues is not None else READERS
    results: Dict[str, dict] = {}

    def work(name: str, fn: Callable) -> None:
        t0 = time.monotonic()
        try:
            rows = fn(get, post, read_at)
            results[name] = {"ok": True, "rows": rows, "seconds": round(time.monotonic() - t0, 1)}
        except Exception as e:
            results[name] = {"ok": False, "rows": [], "error": f"{type(e).__name__}: {str(e)[:160]}", "seconds": round(time.monotonic() - t0, 1)}

    threads = {n: threading.Thread(target=work, args=(n, fn), daemon=True) for n, fn in readers.items()}
    for t in threads.values():
        t.start()
    end = time.monotonic() + deadline_s
    for t in threads.values():
        t.join(max(0.0, end - time.monotonic()))
    summary, run_lines = {}, []
    for name in readers:
        r = dict(results.get(name) or {"ok": False, "rows": [], "error": f"timeout: no answer in {deadline_s:.0f} s", "seconds": deadline_s})
        rows = r.pop("rows")
        notes = getattr(rows, "notes", None)
        if r["ok"] and notes is not None:                              # Hyperliquid: how many coins carried a Binance and a Bybit prediction
            r["xv"] = dict(notes)
        if r["ok"] and not rows:
            r["ok"], r["error"] = False, "empty: the reply held no usable symbol"
        if r["ok"]:
            try:
                _append(Path(root) / name / f"{day}.jsonl.gz", rows)
            except OSError as e:                                       # a full disk on one venue's file is that venue's failure
                r["ok"], r["error"] = False, f"OSError: {str(e)[:160]}"
        r["rows"] = len(rows) if r["ok"] else 0
        summary[name] = r["rows"] if r["ok"] else "failed: " + r["error"]
        run_lines.append({"read_at": read_at, "venue": name, **r})
    try:
        _append(Path(root) / "_runs" / f"{day}.jsonl.gz", run_lines)
    except OSError:
        pass
    return summary


# ------------------------------------------------------------------------------------------------ reading back
def _latest_file(venue: str, root: Path) -> Optional[Path]:
    files = sorted((Path(root) / venue).glob("????-??-??.jsonl.gz"))
    return files[-1] if files else None


def latest(venue: str, root: Path = ROOT) -> Dict[str, dict]:
    """The newest row per symbol in the venue's latest file."""
    f = _latest_file(venue, root)
    out: Dict[str, dict] = {}
    if f is None:
        return out
    try:
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:                                     # a half-written last line
                    continue
                if isinstance(r, dict) and "symbol" in r:
                    out[r["symbol"]] = r
    except (EOFError, OSError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError):  # a member cut short or corrupted at the end: keep what was read before it
        pass
    return out


def interval_of(venue: str, symbol: str, root: Path = ROOT) -> Optional[int]:
    """The symbol's funding interval in hours from the latest file, for venue_profiles.settlements(..., interval_h=...). None when it is not
    recorded or is not a whole number of hours that divides 24: the caller then gets the profile's default."""
    h = (latest(venue, root).get(symbol) or {}).get("interval_h")
    h = _hours(h)
    if h is None or h != int(h) or 24 % int(h):
        return None
    return int(h)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="record", choices=["record", "show"])
    a = ap.parse_args()
    if a.cmd == "record":
        print(json.dumps(record(), default=str))
        return
    for v in READERS:
        rows = latest(v)
        print(v, len(rows), "symbols;", max((r["read_at"] for r in rows.values()), default="no file"))


if __name__ == "__main__":
    main()
