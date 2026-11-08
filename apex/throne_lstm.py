"""Cluster 212: Throne's retrained LSTMs (April 2026), scored on minutes none of them, and no APEX test, has used.

Source checkpoints: HQ/01_INTAFACED/.../unified-platform/backend/models/throne/*.pth, read only. Model classes and the feature pipeline are vendored
in apex/throne/{lstm_model,pipeline_a,ti}.py unchanged. Throne's training (throne/lstm/train.py) labels the sign of the next 1-minute bar from
"Pipeline A" features, whose higher timeframes are forward-filled from the finished bar: each minute of an hour carries that hour's final high,
low and volume. MASTER_PLAN section 1 found this leak in the original crypto-bot model. So each model is scored twice:
  leaky   the features exactly as Throne computes them, which a live bot could not have
  live    each forming 5m, 30m and 1h bar only as far as it has formed: its open, its high and low so far, its volume so far
Registered before any result was seen (2026-11-08):
  data     Binance spot BTCUSDT and ETHUSDT 1-minute klines (data.binance.vision), warm-up 2026-10-01..04, scored 2026-10-05..2026-11-07.
           After the models' training (to 2026-04-06) and after APEX's locked 2026-01..09 minutes, which stay locked
  models   every crypto checkpoint: the asset-class models (crypto, three of them), the per-coin ones, and the rejected ones, as Throne saved them
  trade    Throne's own thresholds: long above +0.7, short below -0.7, held 20 minutes, decided on a minute's close, priced from the next minute's open
  cost     9 bp a round trip, Hyperliquid taker on both sides
  pass     the live features' mean per trade net of cost above zero with t >= 2 over non-overlapping trades, on both coins
One trial cluster for all the checkpoints.

python -m apex.throne_lstm
"""
from __future__ import annotations

import io
import json
import math
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
import requests

sys.dont_write_bytecode = True                     # never leave files beside the read-only source tree

CKPT = Path(r"C:\Users\User\HQ\01_INTAFACED\Platform\Workspace_Versions\platform-workspace\unified-platform\backend\models\throne")
CACHE = Path("data/m1_oos")
WARM, START, END = pd.Timestamp("2026-10-01"), pd.Timestamp("2026-10-05"), pd.Timestamp("2026-11-07 23:59")
SYMBOLS = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT"}
HOLD, COST_BP, THRESH, SEQ = 20, 9.0, 0.7, 60
ARCHIVE = "https://data.binance.vision/data/spot/{kind}/klines/{s}/1m/{s}-1m-{d}.zip"


def _klines(raw: bytes) -> pd.DataFrame:
    z = zipfile.ZipFile(io.BytesIO(raw))
    d = pd.read_csv(z.open(z.namelist()[0]), header=None, usecols=range(6), names=["t", "open", "high", "low", "close", "volume"])
    unit = "us" if d["t"].iloc[0] > 1e14 else "ms"                    # spot archives moved to microseconds in 2025
    return d.assign(t=pd.to_datetime(d["t"], unit=unit)).set_index("t").astype(float)


def minutes(sym: str, get=requests.get) -> pd.DataFrame:
    """October as one monthly file, November day by day. Cached."""
    CACHE.mkdir(parents=True, exist_ok=True)
    p = CACHE / f"{sym}_1m.parquet"
    if p.exists():
        return pd.read_parquet(p)
    parts = []
    for kind, d in [("monthly", "2026-10")] + [("daily", str(x.date())) for x in pd.date_range("2026-11-01", END.floor("D"))]:
        r = get(ARCHIVE.format(kind=kind, s=sym, d=d), timeout=60)
        if r.status_code == 404:
            continue
        r.raise_for_status()
        parts.append(_klines(r.content))
    out = pd.concat(parts).sort_index()
    out = out[~out.index.duplicated()]
    out.to_parquet(p)
    return out


def multi_tf(m1: pd.DataFrame, live: bool) -> Dict[str, pd.DataFrame]:
    """The four frames Pipeline A wants. live: the higher frames are given on the minute index, each row the bar as formed by that minute."""
    cols = {"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}
    out = {"1m": m1.rename(columns=cols)}
    for tf in ("5m", "30m", "1h"):
        if live:
            g = m1.index.floor(tf.replace("m", "min"))
            f = pd.DataFrame({"Open": m1["open"].groupby(g).transform("first"), "High": m1["high"].groupby(g).cummax(),
                              "Low": m1["low"].groupby(g).cummin(), "Close": m1["close"], "Volume": m1["volume"].groupby(g).cumsum()}, index=m1.index)
        else:
            f = m1.resample(tf.replace("m", "min")).agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna().rename(columns=cols)
        out[tf] = f
    return out


def load_model(path: Path):
    import torch
    from .throne.lstm_model import AttentionLSTM, ImprovedLSTM
    c = torch.load(path, map_location="cpu", weights_only=False)
    cfg = {k: v for k, v in (c.get("model_config") or {}).items() if k in ("input_size", "hidden_size", "num_layers")}
    state = c.get("model_state") or c.get("model_state_dict") or c.get("state_dict")
    cls = AttentionLSTM if (c.get("model_type") == "AttentionLSTM" or any(k.startswith("attention.") for k in state)) else ImprovedLSTM
    m = cls(**cfg)
    m.load_state_dict(state)
    m.eval()
    mean, scale = c.get("scaler_mean"), c.get("scaler_scale")
    return m, (np.asarray(mean, dtype=np.float32) if mean is not None else None), (np.asarray(scale, dtype=np.float32) if scale is not None else None)


def predict(model, mean, scale, feats: np.ndarray, batch: int = 4096) -> np.ndarray:
    import torch
    x = feats.astype(np.float32)
    if mean is not None:
        x = (x - mean) / np.where(scale == 0, 1, scale)
    idx = np.arange(SEQ, len(x) + 1)
    out = np.full(len(x), np.nan, dtype=np.float32)
    with torch.no_grad():
        for b in range(0, len(idx), batch):
            j = idx[b:b + batch]
            seq = np.stack([x[k - SEQ:k] for k in j])
            out[j - 1] = model(torch.from_numpy(np.nan_to_num(seq))).numpy()     # the score at the close of minute j-1
    return out


def trades(score: pd.Series, m1: pd.DataFrame) -> pd.Series:
    """Non-overlapping 20-minute trades at the thresholds, entered at the next minute's open, net of cost, in bp."""
    o = m1["open"].to_numpy()
    s = score.to_numpy()
    out, i, n = [], 0, len(s)
    while i < n - HOLD - 1:
        if np.isfinite(s[i]) and abs(s[i]) >= THRESH and score.index[i] >= START:
            side = 1 if s[i] > 0 else -1
            out.append((score.index[i], side * (o[i + 1 + HOLD] / o[i + 1] - 1) * 1e4 - COST_BP))
            i += HOLD + 1
        else:
            i += 1
    return pd.Series([r for _, r in out], index=[t for t, _ in out], dtype=float)


def score_all(get=requests.get) -> dict:
    from .throne.pipeline_a import create_lstm_features
    paths = sorted(p for p in CKPT.glob("*.pth") if not any(k in p.name for k in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "forex", "gold")))
    data = {k: minutes(s, get) for k, s in SYMBOLS.items()}
    feats = {(k, live): create_lstm_features(multi_tf(m1, live)).reindex(m1.index).to_numpy() for k, m1 in data.items() for live in (False, True)}
    nxt = {k: m1["close"].shift(-1) / m1["close"] - 1 for k, m1 in data.items()}
    out: Dict[str, dict] = {}
    for p in paths:
        try:
            model, mean, scale = load_model(p)
        except Exception as e:                                   # a checkpoint that will not load is reported, not hidden
            out[p.name] = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
            continue
        row = {}
        for k, m1 in data.items():
            for live in (False, True):
                sc = pd.Series(predict(model, mean, scale, feats[(k, live)]), index=m1.index)
                win = (sc.index >= START) & (sc.index <= END)
                ic = float(pd.concat([sc[win], nxt[k][win]], axis=1).dropna().corr(method="spearman").iloc[0, 1])
                t = trades(sc, m1)
                row[f"{k}_{'live' if live else 'leaky'}"] = {"ic_next_min": round(ic, 4), "trades": int(len(t)), "net_bp": round(float(t.mean()), 2) if len(t) else None,
                                                             "t": round(float(t.mean() / t.std() * math.sqrt(len(t))), 2) if len(t) > 2 and t.std() > 0 else None,
                                                             "share_above_thresh": round(float((sc[win].abs() >= THRESH).mean()), 3)}
        row["pass"] = all((row[f"{k}_live"]["net_bp"] or -1) > 0 and (row[f"{k}_live"]["t"] or 0) >= 2 for k in data)
        out[p.name] = row
    return out


if __name__ == "__main__":
    r = score_all()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/throne_lstm_212.json").write_text(json.dumps(r, indent=1), encoding="utf-8")
    print(json.dumps(r, indent=1))
