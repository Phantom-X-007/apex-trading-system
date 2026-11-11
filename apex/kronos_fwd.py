"""A pretrained price model's forecasts, written down before the outcome and scored forward. Off until the owner turns it on.

python -m apex.kronos_fwd enable    the owner's switch: lets the hourly tick run the model (it executes the open-source code in data/models/kronos-src)
python -m apex.kronos_fwd run       one forecast now
python -m apex.kronos_fwd show

Why this exists. Kronos (Shi et al., AAAI 2026, MIT licence, github.com/shiyu-coder/Kronos) is a transformer pretrained on 12 billion candles from
45 exchanges. Its authors report rank correlations on their own benchmarks; nobody has shown what it does on these markets after costs. It cannot
be backtested honestly here, because its training data may contain any past candle. Forward it can: every forecast below is stored with the time
it was written, before the candles it predicts exist.

REGISTERED DESIGN (2026-11-11, docs/HL_EDGE.md section 43, written before the model was run on any market data)
Model     Kronos-small with Kronos-Tokenizer-base, weights as published on Hugging Face (NeoQuasar), no fine-tuning
Input     the last 400 finished 1-hour candles of each coin on the tape (open, high, low, close, volume), from the venue's public candles
Forecast  24 hours ahead, temperature 1.0, top-p 0.9, the mean of 5 sampled paths
When      at the first tick of every fourth UTC hour (00, 04, ..., 20)
Signals   k4   predicted close 5 hours ahead over predicted close 1 hour ahead, less 1
          k24  predicted close 24 hours ahead over predicted close 1 hour ahead, less 1
          The first predicted hour is left out because part of it has passed when the forecast is written. A forecast written in hour s is the
          signal at the close of hour s and of the next three hours, then it is gone.
Scored    k4 held 4 hours, k24 held 24 hours, crypto and builder markets apart, by apex/fwd_desk.py at the tape lab's bar and looks.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

STATE = Path("state/kronos_fwd")
SRC = Path("data/models/kronos-src")
MODEL, TOKENIZER = "NeoQuasar/Kronos-small", "NeoQuasar/Kronos-Tokenizer-base"
LOOKBACK = 400
PRED_LEN = 24
TEMPERATURE, TOP_P, SAMPLES = 1.0, 0.9, 5
EVERY_H = 4
CARRY_H = 3
BATCH = 32
SIGNALS = ("k4", "k24")


def enabled(state: Path = STATE) -> bool:
    return (Path(state) / "enabled").exists() and SRC.exists()


def candles(coin: str, now: pd.Timestamp) -> pd.DataFrame:
    from .hl_data import _candles
    d = _candles(coin, "1h", int((now - pd.Timedelta(hours=LOOKBACK + 12)).timestamp() * 1000))
    return d[d.index < now.floor("h")] if len(d) else d        # the forming candle is not finished


def predictor():
    """The published model on the CPU. Imports the cloned repository, which is why the owner has to switch this on."""
    sys.path.insert(0, str(SRC.resolve()))
    from model import Kronos, KronosPredictor, KronosTokenizer
    return KronosPredictor(Kronos.from_pretrained(MODEL), KronosTokenizer.from_pretrained(TOKENIZER), device="cpu", max_context=512)


def to_signals(pred: pd.DataFrame) -> Dict[str, float]:
    c = pred["close"].to_numpy(dtype=float)
    return {"k4": float(c[4] / c[0] - 1), "k24": float(c[PRED_LEN - 1] / c[0] - 1)} if len(c) >= PRED_LEN and c[0] > 0 else {}


def pred_path(state: Path, hour: pd.Timestamp) -> Path:
    return Path(state) / "preds" / f"{hour:%Y-%m-%d}" / f"{hour:%H}.parquet"


def _utc_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def run(coins: List[str], state: Path = STATE, now: Optional[pd.Timestamp] = None, fetch: Callable = candles, make: Callable = predictor, clock: Callable = _utc_now) -> dict:
    """One forecast for every coin with 400 finished candles, stored under the hour it was started in. Once an hour at most."""
    now = now if now is not None else clock()
    path = pred_path(state, now.floor("h"))
    if path.exists():
        return {"status": "already forecast", "hour": str(now.floor("h"))}
    frames, names = [], []
    last = now.floor("h") - pd.Timedelta(hours=1)
    for c in coins:
        try:
            d = fetch(c, now)
        except Exception:
            continue
        if len(d) >= LOOKBACK and d.index[-1] == last:        # a coin whose newest finished candle is missing is skipped, not forecast from stale data
            d = d.iloc[-LOOKBACK:]
            frames.append(pd.DataFrame({"open": d["o"], "high": d["h"], "low": d["l"], "close": d["c"], "volume": d["v"]}).reset_index(drop=True))
            names.append(c)
    if not frames:
        return {"status": "no coin with enough candles"}
    x = pd.Series(pd.date_range(last - pd.Timedelta(hours=LOOKBACK - 1), last, freq="h"))
    y = pd.Series(pd.date_range(last + pd.Timedelta(hours=1), periods=PRED_LEN, freq="h"))
    p, rows, t0 = make(), [], time.time()
    for i in range(0, len(frames), BATCH):
        part = frames[i:i + BATCH]
        out = p.predict_batch(part, [x] * len(part), [y] * len(part), pred_len=PRED_LEN, T=TEMPERATURE, top_p=TOP_P, sample_count=SAMPLES, verbose=False)
        rows += [{"coin": c, **to_signals(o)} for c, o in zip(names[i:i + BATCH], out)]
    d = pd.DataFrame(rows, columns=["coin", *SIGNALS]).dropna()
    done = clock()
    if done.floor("h") != now.floor("h"):
        return {"status": "ran past the hour, nothing stored"}  # a forecast that finished in the next hour would be filed an hour early
    d["written"] = done
    path.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(path, index=False)
    return {"status": "ok", "hour": str(now.floor("h")), "coins": int(len(d)), "seconds": round(time.time() - t0, 1)}


def due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    return enabled(state) and now.hour % EVERY_H == 0 and not pred_path(state, now.floor("h")).exists()


def signals(index: pd.DatetimeIndex, state: Path = STATE) -> Dict[str, pd.DataFrame]:
    per = {}
    for p in sorted((Path(state) / "preds").glob("*/*.parquet")):
        d = pd.read_parquet(p)
        if len(d):
            per[pd.Timestamp(f"{p.parent.name} {p.stem}:00")] = d.set_index("coin")
    if not per:
        return {}
    grid = index.union(pd.DatetimeIndex(list(per)))
    return {s: pd.DataFrame({h: d[s] for h, d in per.items()}).T.reindex(grid).ffill(limit=CARRY_H).reindex(index).dropna(axis=1, how="all") for s in SIGNALS}


def tape_coins() -> List[str]:
    from . import tape_lab as tl
    p = tl.panel()
    if not p:
        return []
    recent = p["ntl"].iloc[-24:]
    return [c for c in recent.columns if tl.universe_of(c) and (recent[c] >= tl.MIN_NTL).any()]


def tick() -> dict:
    return run(tape_coins()) if due() else {"status": "not due" if enabled() else "off"}


def status_line(state: Path = STATE) -> str:
    n = len(list((Path(state) / "preds").glob("*/*.parquet")))
    if not enabled(state):
        return "Price model (Kronos): off. `python -m apex.kronos_fwd enable` turns it on." if SRC.exists() else ""
    return f"Price model (Kronos): {n} forecasts stored, one every {EVERY_H} hours."


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="show", choices=["enable", "run", "show"])
    a = ap.parse_args()
    if a.cmd == "enable":
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "enabled").write_text(str(pd.Timestamp.now(tz="UTC")), encoding="utf-8")
    if a.cmd == "run":
        print(json.dumps(run(tape_coins()), default=str))
    print(status_line() or "The Kronos repository is not cloned into data/models/kronos-src.")


if __name__ == "__main__":
    main()
