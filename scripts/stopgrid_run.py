"""Stop-grid study driver (research / paper only; reads public data, never sends an order).

Subcommands
  extract-hl   copy the study coins out of the recorder tape into data/stopgrid/hl (per coin-day parquet)
  candles      fetch HL candleSnapshot 1m for the study coins into data/stopgrid/hl_candles (polite REST)
  sweep        run the registered configuration grid over every stream; writes reports/stopgrid/*.parquet|json
  report       statistics (walk-forward, DSR, PBO, controls, tail risk) -> reports/stopgrid + markdown tables

    python scripts/stopgrid_run.py extract-hl --src C:/Users/User/apex-trading-system/data/hl/tape
    python scripts/stopgrid_run.py candles
    python scripts/stopgrid_run.py sweep --workers 16
    python scripts/stopgrid_run.py report
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def cmd_extract_hl(a) -> int:
    import pandas as pd
    from apex.strategies.stopgrid_data import extract_hl_tape

    src = Path(a.src)
    days = sorted(p.name for p in (src / "trades").iterdir() if p.is_dir())
    inv = extract_hl_tape(src, Path(a.dst), days, workers=a.workers)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 40)
    print(inv.to_string())
    out = Path(a.dst).parent / "hl_inventory.csv"
    inv.to_csv(out, index=False)
    print("wrote", out)
    return 0


def cmd_candles(a) -> int:
    import time
    from apex.strategies.stopgrid_data import STUDY_COINS, fetch_hl_candles, safe_coin

    dst = Path(a.dst)
    dst.mkdir(parents=True, exist_ok=True)
    end = int(time.time() * 1000)
    start = end - a.days * 86_400_000
    for c in STUDY_COINS:
        df = fetch_hl_candles(c, "1m", start, end)
        p = dst / f"{safe_coin(c)}_1m.parquet"
        df.to_parquet(p, index=False)
        span = (df.t.min(), df.t.max()) if len(df) else (None, None)
        print(c, len(df), span, flush=True)
        time.sleep(2.0)
    return 0


def cmd_sweep(a) -> int:
    from apex.strategies import stopgrid_study as S

    if a.frictionless:
        # control run: no fee, no spread, no slippage, no funding (fills still wait for the sweep to finish)
        over = {"taker_bp": 0.0, "maker_bp": 0.0, "slip_bp": 0.0, "comm_bp": 0.0, "fund_rate": 0.0, "hs_mult": 0.0}
        S.run_sweep(Path(a.data), Path(a.out), workers=a.workers, only=a.only, cost_tag="frictionless",
                    cost_over=over, subset="n19j0")
    else:
        S.run_sweep(Path(a.data), Path(a.out), workers=a.workers, only=a.only)
    return 0


def cmd_m1(a) -> int:
    from apex.strategies import stopgrid_study as S

    S.run_m1_sweep(Path(a.m1_root), Path(a.out), workers=a.workers)
    return 0


def cmd_continuation(a) -> int:
    import json

    import numpy as np
    import pandas as pd
    from apex.strategies import stopgrid_study as S

    out = Path(a.out)
    reg = json.loads((out / "streams" / "registry.json").read_text(encoding="utf-8"))
    rows = []
    for name in reg:
        skip = ("CFD_XYZ100_TMID_S0.5", "CFD_XYZ100_TMID_S2", "CFD1S_XYZ100_S0.5", "CFD1S_XYZ100_S2")
        if name.startswith(("TICKWIN_", "BAR1M_")) or name in skip:
            continue
        z = dict(np.load(S._stream_path(out, name)))
        for r in S.continuation_table(z):
            rows.append({"stream": name, **r})
        print(name, flush=True)
    df = pd.DataFrame(rows)
    df.to_parquet(out / "continuation.parquet", index=False)
    print(df.pivot(index="stream", columns="step_bp", values="p_continue").round(3).to_string())
    return 0


def cmd_report(a) -> int:
    from apex.strategies import stopgrid_study as S

    S.build_report(Path(a.out), Path(a.docs))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="stop-grid research driver (paper only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("extract-hl")
    p.add_argument("--src", required=True)
    p.add_argument("--dst", default=str(ROOT / "data" / "stopgrid" / "hl"))
    p.add_argument("--workers", type=int, default=12)
    p.set_defaults(fn=cmd_extract_hl)
    p = sub.add_parser("candles")
    p.add_argument("--dst", default=str(ROOT / "data" / "stopgrid" / "hl_candles"))
    p.add_argument("--days", type=int, default=4)
    p.set_defaults(fn=cmd_candles)
    p = sub.add_parser("sweep")
    p.add_argument("--data", default=str(ROOT / "data"))
    p.add_argument("--out", default=str(ROOT / "reports" / "stopgrid"))
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--only", nargs="*", default=None, help="stream names to run (default: all)")
    p.add_argument("--frictionless", action="store_true", help="zero-cost control run on the 19-level configs")
    p.set_defaults(fn=cmd_sweep)
    p = sub.add_parser("m1")
    p.add_argument("--m1-root", default="C:/Users/User/apex-trading-system/data/m1")
    p.add_argument("--out", default=str(ROOT / "reports" / "stopgrid"))
    p.add_argument("--workers", type=int, default=10)
    p.set_defaults(fn=cmd_m1)
    p = sub.add_parser("continuation")
    p.add_argument("--out", default=str(ROOT / "reports" / "stopgrid"))
    p.set_defaults(fn=cmd_continuation)
    p = sub.add_parser("report")
    p.add_argument("--out", default=str(ROOT / "reports" / "stopgrid"))
    p.add_argument("--docs", default=str(ROOT / "docs" / "research" / "stopgrid"))
    p.set_defaults(fn=cmd_report)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
