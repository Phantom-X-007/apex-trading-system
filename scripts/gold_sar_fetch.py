"""Downloads for the gold_sar study (docs/pending/gold_sar_scalper.md). Public market data only; no keys, no orders.

  python scripts/gold_sar_fetch.py binance --market um --symbol XAUUSDT --start 2025-12 --end 2026-06
  python scripts/gold_sar_fetch.py mt5 --symbols XAUUSD --start 2025-01-01 --end 2026-07-01

binance: monthly aggTrades archives from data.binance.vision (daily files for a month the monthly archive does not have yet), checked against the archive's
         .CHECKSUM, written as one parquet a month: t_ms (exchange transact time, ms, UTC), px, qty, bm (buyer was maker, i.e. the trade hit the bid).
         The zip is deleted after conversion; it can be fetched again.
mt5:     read-only export from the installed MetaTrader 5 terminal through the MetaTrader5 package. By default initialize() is called without any login,
         so the terminal uses whatever session it already has. With --login/--server/--password-file it logs in to a DEMO account with the owner-supplied
         INVESTOR password (read-only: it cannot trade); the password is read from the file at run time and never printed or written anywhere. A real
         account is refused. Only the server name and the account kind are printed, never the account number, name or balance. No order function is
         imported or called. Writes one parquet a month: t_ms (true UTC,
         converted from the broker's server clock), bid, ask, flags, plus symbol_spec.json (digits, point, stops and freeze levels, swaps, contract size).

Development months only unless --end says otherwise: the study's holdout (2026-07-01 on) is fetched only when it is opened.
Writes under <data-root>/gold_sar/ (default: this checkout's gitignored data/).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from apex.gold_sar.ticks import server_to_utc_ms  # noqa: E402  (the clock rule lives with the loaders)
BV = "https://data.binance.vision/"
PREFIX = {"um": "data/futures/um/{freq}/aggTrades/{sym}/", "spot": "data/spot/{freq}/aggTrades/{sym}/"}
UA = {"User-Agent": "apex-research-fetch/1.0"}


def _get(url: str, timeout: float = 300) -> bytes:
    import urllib.request
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def data_root(arg: Optional[str]) -> Path:
    return Path(arg or os.environ.get("APEX_GOLD_SAR_DATA") or (ROOT / "data")) / "gold_sar"


# ----------------------------------------------------------------------------------------------------------- binance
def parse_aggtrades(raw: bytes) -> pd.DataFrame:
    """aggTrades CSV (with or without a header row; UM has 7 columns, spot 8) -> t_ms, px, qty, bm. Spot times from 2025 on are microseconds."""
    first = raw[:200].split(b"\n", 1)[0]
    header = 0 if first[:1].isalpha() else None
    df = pd.read_csv(io.BytesIO(raw), header=header)
    df = df.iloc[:, [1, 2, 5, 6]]
    df.columns = ["px", "qty", "t", "bm"]
    t = df["t"].to_numpy(np.int64)
    if len(t) and t.max() > 10 ** 14:                      # microseconds
        t = t // 1000
    bm = df["bm"]
    if bm.dtype != bool:
        bm = bm.astype(str).str.lower().isin(["true", "1"])
    out = pd.DataFrame({"t_ms": t, "px": df["px"].to_numpy(float), "qty": df["qty"].to_numpy(float), "bm": bm.to_numpy(bool)})
    return out.sort_values("t_ms", kind="stable").reset_index(drop=True)


def _months(start: str, end: str):
    y, m = map(int, start.split("-"))
    ye, me = map(int, end.split("-"))
    while (y, m) <= (ye, me):
        yield f"{y:04d}-{m:02d}"
        m += 1
        if m == 13:
            y, m = y + 1, 1


def _checked_zip(url: str, get: Callable[[str], bytes]) -> bytes:
    blob = get(url)
    want = get(url + ".CHECKSUM").decode().split()[0].strip().lower()
    got = hashlib.sha256(blob).hexdigest()
    if got != want:
        raise RuntimeError(f"checksum mismatch for {url}: {got} != {want}")
    return blob


def _unzip_csv(blob: bytes) -> bytes:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = [n for n in z.namelist() if n.endswith(".csv")][0]
        return z.read(name)


def fetch_binance(market: str, sym: str, start: str, end: str, root: Path, get: Callable[[str], bytes] = _get, pause: float = 0.5,
                  log=print) -> list[Path]:
    out_dir = root / "trades" / f"{market}_{sym}"
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for ym in _months(start, end):
        dest = out_dir / f"{ym}.parquet"
        if dest.exists():
            written.append(dest)
            continue
        url = BV + PREFIX[market].format(freq="monthly", sym=sym) + f"{sym}-aggTrades-{ym}.zip"
        t0 = time.time()
        try:
            frame = parse_aggtrades(_unzip_csv(_checked_zip(url, get)))
        except Exception as e:                              # monthly archive not published yet (current month): use the daily files
            if "404" not in str(e):
                raise
            y, m = map(int, ym.split("-"))
            d, parts = date(y, m, 1), []
            while d.month == m:
                durl = BV + PREFIX[market].format(freq="daily", sym=sym) + f"{sym}-aggTrades-{d.isoformat()}.zip"
                try:
                    parts.append(parse_aggtrades(_unzip_csv(_checked_zip(durl, get))))
                except Exception as de:
                    if "404" not in str(de):
                        raise
                d += timedelta(days=1)
                time.sleep(pause)
            if not parts:
                log(f"{market}:{sym} {ym}: no archive")
                continue
            frame = pd.concat(parts, ignore_index=True)
        tmp = dest.with_suffix(".parquet.tmp")
        frame.to_parquet(tmp, index=False)
        os.replace(tmp, dest)                               # whole or absent
        written.append(dest)
        log(f"{market}:{sym} {ym}: {len(frame):,} trades in {time.time() - t0:.0f}s")
        time.sleep(pause)
    return written


# ----------------------------------------------------------------------------------------------------------- mt5
def fetch_mt5(symbols: list[str], start: str, end: str, root: Path, terminal: str, log=print, login: Optional[int] = None,
              server: Optional[str] = None, password_file: Optional[str] = None) -> None:
    import MetaTrader5 as mt5                                # read-only: initialize, symbol_info, copy_ticks_range, shutdown

    try:
        import psutil
        running = any((p.info.get("name") or "").lower() == "terminal64.exe" for p in psutil.process_iter(["name"]))
    except Exception:
        running = False
    started_here = not running
    try:
        if password_file:
            pw = Path(password_file).read_text(encoding="utf-8").strip()
            ok = mt5.initialize(path=terminal, login=int(login), password=pw, server=server, timeout=120_000)
            del pw
        else:
            ok = mt5.initialize(path=terminal, timeout=120_000)
        if not ok:
            raise SystemExit(f"MT5 initialize failed: {mt5.last_error()} (the study falls back to other data)")
        acc = mt5.account_info()
        ti = mt5.terminal_info()
        kind = {0: "demo", 1: "contest", 2: "REAL"}.get(getattr(acc, "trade_mode", -1), "unknown") if acc else "not logged in"
        log(f"terminal connected={getattr(ti, 'connected', None)} server={getattr(acc, 'server', None)} account_kind={kind} build={getattr(ti, 'build', None)}")
        if kind == "REAL":
            raise SystemExit("refused: the terminal is on a REAL account; this study reads demo or investor sessions only")
        for want in symbols:
            cands = [s.name for s in (mt5.symbols_get() or []) if s.name.upper().startswith(want.upper())]
            if not cands:
                log(f"{want}: no such symbol on this server")
                continue
            name = want if want in cands else sorted(cands, key=len)[0]
            mt5.symbol_select(name, True)
            info = mt5.symbol_info(name)
            spec = {k: getattr(info, k, None) for k in ("name", "digits", "point", "trade_tick_size", "trade_tick_value", "trade_contract_size",
                                                         "volume_min", "volume_step", "trade_stops_level", "trade_freeze_level", "swap_long",
                                                         "swap_short", "swap_mode", "swap_rollover3days", "spread_float", "currency_profit")}
            spec["server"] = getattr(acc, "server", None)
            spec["read_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            out = root / "mt5" / f"{spec['server']}_{name}"
            out.mkdir(parents=True, exist_ok=True)
            (out / "symbol_spec.json").write_text(json.dumps(spec, indent=1, default=str))
            for ym in _months(start[:7], (pd.Timestamp(end) - pd.Timedelta(days=1)).strftime("%Y-%m")):
                dest = out / f"{ym}.parquet"
                if dest.exists():
                    continue
                a = pd.Timestamp(ym + "-01")
                b = min(a + pd.offsets.MonthBegin(1), pd.Timestamp(end))
                # server-clock window, padded by 4 h either side; trimmed to the UTC month after conversion
                r = mt5.copy_ticks_range(name, (a - pd.Timedelta(hours=4)).to_pydatetime().replace(tzinfo=timezone.utc),
                                         (b + pd.Timedelta(hours=4)).to_pydatetime().replace(tzinfo=timezone.utc), mt5.COPY_TICKS_ALL)
                if r is None or len(r) == 0:
                    log(f"{name} {ym}: no ticks ({mt5.last_error()})")
                    continue
                df = pd.DataFrame(r)
                t = server_to_utc_ms(df["time_msc"].to_numpy(np.int64))
                frame = pd.DataFrame({"t_ms": t, "bid": df["bid"].to_numpy(float), "ask": df["ask"].to_numpy(float),
                                      "flags": df["flags"].to_numpy(np.int32), "server_ms": df["time_msc"].to_numpy(np.int64)})
                lo, hi = int(a.value // 10 ** 6), int(b.value // 10 ** 6)
                frame = frame[(frame.t_ms >= lo) & (frame.t_ms < hi)].sort_values("t_ms", kind="stable")
                tmp = dest.with_suffix(".parquet.tmp")
                frame.to_parquet(tmp, index=False)
                os.replace(tmp, dest)
                log(f"{name} {ym}: {len(frame):,} ticks")
    finally:
        mt5.shutdown()
        if started_here:                                     # leave the PC as it was: close the terminal this export opened
            try:
                import psutil
                for p in psutil.process_iter(["name", "exe"]):
                    if (p.info.get("name") or "").lower() == "terminal64.exe" and str(p.info.get("exe") or "").lower() == terminal.lower():
                        p.terminate()
            except Exception as e:
                log(f"note: could not close the terminal: {e}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("binance")
    b.add_argument("--market", choices=["um", "spot"], required=True)
    b.add_argument("--symbol", required=True)
    b.add_argument("--start", required=True, help="YYYY-MM")
    b.add_argument("--end", required=True, help="YYYY-MM (inclusive)")
    b.add_argument("--data-root")
    m = sub.add_parser("mt5")
    m.add_argument("--symbols", required=True)
    m.add_argument("--start", required=True, help="YYYY-MM-DD (UTC)")
    m.add_argument("--end", required=True, help="YYYY-MM-DD (UTC, exclusive)")
    m.add_argument("--terminal", default=r"C:\Program Files\MetaTrader 5\terminal64.exe")
    m.add_argument("--data-root")
    m.add_argument("--login", type=int, help="demo account number (investor login)")
    m.add_argument("--server")
    m.add_argument("--password-file", help="file holding the INVESTOR password (read at run time, never printed)")
    a = ap.parse_args(argv)
    root = data_root(a.data_root)
    if a.cmd == "binance":
        fetch_binance(a.market, a.symbol, a.start, a.end, root, log=lambda s: print(s, flush=True))
    else:
        fetch_mt5([s.strip() for s in a.symbols.split(",") if s.strip()], a.start, a.end, root, a.terminal, log=lambda s: print(s, flush=True),
                  login=a.login, server=a.server, password_file=a.password_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
