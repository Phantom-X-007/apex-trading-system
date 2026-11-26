"""MT5 files for gold_sar: .set files for the EA, Strategy Tester .ini files, the EA's CSV logs, and the trade-by-trade parity check.

Nothing here talks to a terminal or an account. The owner runs the tester (mt5/README.md), or `study parity` starts it from the command line when the
terminal can run without credentials. The EA's clock is the broker's server clock; `read_ea_*` convert it to UTC with the same rule as the fetcher
(server = New York + 7 h).
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from .params import FIRST_ENTRY, SESSIONS, TRAIL_MODES, SARParams
from .ticks import Ticks, quotes_from_bbo, server_to_utc_ms


def set_values(p: SARParams, lots: float, log_csv: bool = True, dump_ticks: bool = False, magic: int = 20261126,
               server_clock: str = "ny7") -> Dict[str, object]:
    if p.first_entry == "market_random":
        raise ValueError("the EA has no random-entry mode: control C1 runs in the simulator only")
    return {
        "InpLots": lots, "InpInitStop": p.init_stop, "InpRevGap": p.rev_gap, "InpTrailDist": p.trail_dist, "InpTrailStart": p.trail_start,
        "InpTrailStep": p.trail_step, "InpTrailMode": TRAIL_MODES[p.trail_mode], "InpRevSL": p.rev_sl, "InpMaxSpread": p.max_spread,
        "InpSessions": SESSIONS[p.sessions], "InpSessionStartMin": p.session_start_min, "InpSessionEndMin": p.session_end_min,
        "InpServerUtcOffsetMin": -1, "InpServerClockEET": server_clock == "eet", "InpNewsBlackoutMin": 0, "InpMaxFlipsPerHour": p.max_flips_per_hour, "InpDailyLossCapUSD": p.daily_loss_cap_usd,
        "InpDailyProfitLockUSD": p.daily_profit_lock_usd, "InpFirstEntry": FIRST_ENTRY[p.first_entry], "InpRearmAfterStopout": p.rearm_after_stopout,
        "InpMaxModsPerSec": p.max_mods_per_sec, "InpMagic": magic, "InpLogCsv": log_csv, "InpCsvName": "GoldSAR_events.csv",
        "InpDumpTicks": dump_ticks, "InpTickCsvName": "GoldSAR_ticks.csv",
    }


def _fmt(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return f"{v:.6f}".rstrip("0").rstrip(".") if v != int(v) else f"{v:.1f}"
    return str(v)


def write_set(path: Path, values: Dict[str, object], header: str = "") -> None:
    """MT5 .set: name=value||start||step||stop||N per input, UTF-16 LE with a BOM (what the terminal itself writes)."""
    lines = [f"; {h}" for h in header.splitlines() if h] if header else []
    for k, v in values.items():
        if isinstance(v, str):
            lines.append(f"{k}={v}")
        else:
            s = _fmt(v)
            lines.append(f"{k}={s}||{s}||{s}||{s}||N")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe" + ("\r\n".join(lines) + "\r\n").encode("utf-16-le"))


def read_set(path: Path) -> Dict[str, str]:
    raw = path.read_bytes()
    txt = raw[2:].decode("utf-16-le") if raw[:2] == b"\xff\xfe" else raw.decode("utf-8", "replace")
    out = {}
    for line in txt.splitlines():
        if not line or line.startswith(";") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.split("||", 1)[0]
    return out


def tester_ini(set_file: str, symbol: str, start: str, end: str, report: str, expert: str = r"APEX_GoldSAR\GoldSAR.ex5", deposit: int = 10_000,
               leverage: int = 100, delay_ms: int = 0) -> str:
    """[Tester] section for `terminal64.exe /config:<ini>`: Model 4 = every tick based on real ticks. No [Common] login: the terminal's own session."""
    return "\n".join([                                       # write with .replace("\n", "\r\n") as bytes, or in text mode on Windows
        "[Tester]",
        f"Expert={expert}",
        f"ExpertParameters={set_file}",
        f"Symbol={symbol}",
        "Period=M5",
        "Model=4",
        f"ExecutionMode={delay_ms}",
        "Optimization=0",
        f"FromDate={start}",
        f"ToDate={end}",
        "ForwardMode=0",
        f"Deposit={deposit}",
        "Currency=USD",
        f"Leverage={leverage}",
        f"Report={report}",
        "ReplaceReport=1",
        "ShutdownTerminal=1",
        "Visual=0",
        "UseLocal=1",
        "UseRemote=0",
        "UseCloud=0",
        "",
    ])


def read_sessions(path: Path) -> pd.DataFrame:
    """The EA's dump of the symbol's trade sessions: day_of_week (0 = Sunday, MT5's enum), from_sec, to_sec on the server clock."""
    return pd.read_csv(path)


def trade_session_mask(server_ms: np.ndarray, sessions: pd.DataFrame) -> np.ndarray:
    """True where a tick falls inside one of the symbol's trade sessions (server clock). Outside them the server fills nothing, so the simulator
    drops those ticks, exactly as the EA ignores them."""
    s = np.asarray(server_ms, dtype=np.int64) // 1000
    dow = ((s // 86400) + 4) % 7                              # 1970-01-01 was a Thursday; MT5 counts 0 = Sunday
    sec = s % 86400
    ok = np.zeros(len(s), dtype=bool)
    for r in sessions.itertuples(index=False):
        ok |= (dow == r.day_of_week) & (sec >= r.from_sec) & (sec < r.to_sec)
    return ok


def read_ea_events(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["t"] = server_to_utc_ms(df["time_msc"].to_numpy(np.int64))
    return df


def read_ea_ticks(path: Path, tick: Optional[float] = None) -> Ticks:
    df = pd.read_csv(path)
    t = server_to_utc_ms(df["time_msc"].to_numpy(np.int64))
    return quotes_from_bbo(t, df["bid"].to_numpy(float), df["ask"].to_numpy(float), tick=tick, min_gap_ms=0, source="mt5_tester")


def parity_compare(ea: pd.DataFrame, sim: pd.DataFrame, price_tol: float = 1e-6, ea_time: str = "time_msc") -> Dict[str, object]:
    """Fill-by-fill comparison of the EA log and the simulator's event log on the same ticks and clock. A fill is (tick time, deal side, price, entry or
    exit). Fills on the same tick are compared as a set (the two logs may order a close and the reverse entry differently)."""
    ea_exit = ["fill_exit", "close_deal"]
    sim_exit = ["fill_exit", "guard_close", "session_close", "day_cap_flat"]        # end_close is the simulator's own end of data: the EA has none
    a = ea[ea["event"].isin(["fill_entry"] + ea_exit)]
    a = pd.DataFrame({"t": a[ea_time].to_numpy(np.int64), "kind": np.where(a["event"] == "fill_entry", "in", "out"),
                      "side": np.sign(a["side"].to_numpy(float)), "px": a["price"].to_numpy(float).round(6)})
    b = sim[sim["event"].isin(["fill_entry", "market_entry"] + sim_exit)]
    b = pd.DataFrame({"t": b["t"].to_numpy(np.int64), "kind": np.where(b["event"].isin(["fill_entry", "market_entry"]), "in", "out"),
                      "side": np.sign(b["side"].to_numpy(float)), "px": b["px"].to_numpy(float).round(6)})
    a = a.sort_values(["t", "kind", "side", "px"], kind="stable").reset_index(drop=True)
    b = b.sort_values(["t", "kind", "side", "px"], kind="stable").reset_index(drop=True)
    n = min(len(a), len(b))
    ok = (a.t[:n].to_numpy() == b.t[:n].to_numpy()) & (a.kind[:n].to_numpy() == b.kind[:n].to_numpy()) &          (a.side[:n].to_numpy() == b.side[:n].to_numpy()) & (np.abs(a.px[:n].to_numpy() - b.px[:n].to_numpy()) <= price_tol)
    first_bad = int(np.argmin(ok)) if n and not ok.all() else (n if len(a) != len(b) else None)
    return {"ea_fills": int(len(a)), "sim_fills": int(len(b)), "matched_prefix": int(first_bad if first_bad is not None else n),
            "matched_total": int(ok.sum()), "first_mismatch": first_bad,
            "ea_row": a.iloc[first_bad].to_dict() if first_bad is not None and first_bad < len(a) else None,
            "sim_row": b.iloc[first_bad].to_dict() if first_bad is not None and first_bad < len(b) else None,
            "agree": bool(len(a) == len(b) and ok.all())}
