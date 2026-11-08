"""Cluster 213: the crypto bot's LSTM, finished. The owner's model, retrained so that what it learns can pay a real cost.

Cluster 212 found Throne's asset-class model carries real information out of sample (IC +0.014 BTC, +0.029 ETH on October 2026 minutes), but it
was trained to call the next 1-minute bar, where the expected move is a fraction of a basis point against 9 bp of cost, and its outputs never reach
the thresholds it trades at. This keeps everything the owner built and changes only what made it unusable:

Registered before training (2026-11-08):
  model     the owner's ImprovedLSTM, unchanged (apex/throne/lstm_model.py): 3 layers, 128 hidden, 60 one-minute steps, 7 features
  features  Pipeline A (apex/throne/pipeline_a.py), computed live-style: each forming 5m, 30m and 1h bar only as far as it has formed
  target    the next 60 minutes' log return over its trailing 60-minute volatility, clipped at +/-3, mean squared error
  train     BTC and ETH perps, data/m1, 2024-01-01 .. 2025-12-31, one sample every 15 minutes, last 10 % of dates for early stopping.
            The locked 2026-01..09 minutes are not read
  test      Binance spot BTCUSDT and ETHUSDT minutes, 2026-10-05 .. 2026-11-07 (data/m1_oos, as in cluster 212)
  trade     decided at the top of each hour: long or short when |prediction| is above the training period's 80th percentile, held 60 minutes,
            entered at the next minute's open
  cost      9 bp a round trip
  pass      mean net of cost above zero with t >= 2 on each coin. If it passes, it runs forward in shadow, no capital
One trial. Seed fixed.

python -m apex.lstm_v2
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

sys.dont_write_bytecode = True

from .throne_lstm import COST_BP, END, START, minutes, multi_tf

TRAIN = (pd.Timestamp("2024-01-01"), pd.Timestamp("2025-12-31 23:59"))
HORIZON, SEQ, STEP, Q = 60, 60, 15, 0.80
COINS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}
MODEL = Path("models/lstm_v2.pt")
SEED = 213


def features(m1: pd.DataFrame) -> pd.DataFrame:
    from .throne.pipeline_a import create_lstm_features
    return create_lstm_features(multi_tf(m1[["open", "high", "low", "close", "volume"]], live=True)).reindex(m1.index)


def target(m1: pd.DataFrame) -> pd.Series:
    lr = np.log(m1["close"]).diff()
    fwd = np.log(m1["close"]).shift(-HORIZON) - np.log(m1["close"])
    vol = lr.rolling(HORIZON).std() * math.sqrt(HORIZON)
    return (fwd / vol.replace(0, np.nan)).clip(-3, 3)


def sequences(f: np.ndarray, y: np.ndarray, idx: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    X = np.stack([f[i - SEQ + 1:i + 1] for i in idx]).astype(np.float32)
    return np.nan_to_num(X), y[idx].astype(np.float32)


def build_train() -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    Xs, ys, ts = [], [], []
    for coin in COINS:
        m1 = pd.read_parquet(f"data/m1/{coin}.parquet")
        m1 = m1[(m1.index >= TRAIN[0]) & (m1.index <= TRAIN[1])]
        m1 = m1.assign(volume=m1["qvol"] / m1["close"])               # stored as quote volume; the test minutes are in base units
        f, y = features(m1).to_numpy(), target(m1).to_numpy()
        idx = np.arange(SEQ + 120, len(m1) - HORIZON, STEP)
        idx = idx[np.isfinite(y[idx])]
        X, yy = sequences(f, y, idx)
        Xs.append(X), ys.append(yy), ts.append(m1.index[idx].to_numpy())
    t = np.concatenate(ts)
    o = np.argsort(t, kind="stable")
    return np.concatenate(Xs)[o], np.concatenate(ys)[o], t[o]


def train(epochs: int = 8) -> dict:
    import torch
    from .throne.lstm_model import ImprovedLSTM
    torch.manual_seed(SEED), np.random.seed(SEED)
    X, y, t = build_train()
    cut = int(len(X) * 0.9)
    mean, scale = X[:cut].reshape(-1, X.shape[2]).mean(0), X[:cut].reshape(-1, X.shape[2]).std(0) + 1e-8
    Xn = (X - mean) / scale
    model = ImprovedLSTM(input_size=7, hidden_size=128, num_layers=3)
    opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-5)
    lossf = torch.nn.MSELoss()
    Xt, yt = torch.from_numpy(Xn[:cut]), torch.from_numpy(y[:cut] / 3.0)        # the model's tanh output spans -1..1
    Xv, yv = torch.from_numpy(Xn[cut:]), torch.from_numpy(y[cut:] / 3.0)
    best, best_state, log = float("inf"), None, []
    for ep in range(epochs):
        model.train()
        perm = torch.randperm(len(Xt))
        for b in range(0, len(perm), 512):
            j = perm[b:b + 512]
            opt.zero_grad()
            loss = lossf(model(Xt[j]), yt[j])
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
        model.eval()
        with torch.no_grad():
            pv = torch.cat([model(Xv[b:b + 4096]) for b in range(0, len(Xv), 4096)]).numpy()
        vl = float(np.mean((pv - yv.numpy()) ** 2))
        ic = float(pd.Series(pv).corr(pd.Series(yv.numpy()), method="spearman"))
        log.append({"epoch": ep, "val_mse": round(vl, 5), "val_ic": round(ic, 4)})
        if vl < best:
            best, best_state = vl, {k: v.clone() for k, v in model.state_dict().items()}
    model.load_state_dict(best_state)
    model.eval()
    with torch.no_grad():
        ptr = torch.cat([model(torch.from_numpy(Xn[b:b + 4096])) for b in range(0, len(Xn), 4096)]).numpy()
    thr = float(np.quantile(np.abs(ptr[:cut]), Q))
    MODEL.parent.mkdir(exist_ok=True)
    torch.save({"model_state": best_state, "scaler_mean": mean, "scaler_scale": scale, "threshold": thr, "trained_to": str(TRAIN[1]), "log": log}, MODEL)
    return {"samples": int(len(X)), "threshold": thr, "log": log}


def test() -> dict:
    import torch
    from .throne.lstm_model import ImprovedLSTM
    c = torch.load(MODEL, map_location="cpu", weights_only=False)
    model = ImprovedLSTM(input_size=7, hidden_size=128, num_layers=3)
    model.load_state_dict(c["model_state"])
    model.eval()
    out: Dict[str, dict] = {}
    for coin, sym in COINS.items():
        m1 = minutes(sym)
        f = ((features(m1).to_numpy() - c["scaler_mean"]) / c["scaler_scale"]).astype(np.float32)
        hours = np.where((m1.index.minute == 0) & (m1.index >= START) & (m1.index <= END))[0]
        hours = hours[(hours >= SEQ) & (hours < len(m1) - HORIZON - 1)]
        X = np.nan_to_num(np.stack([f[i - SEQ + 1:i + 1] for i in hours]))
        with torch.no_grad():
            p = model(torch.from_numpy(X)).numpy()
        o = m1["open"].to_numpy()
        fwd = np.array([o[i + 1 + HORIZON] / o[i + 1] - 1 for i in hours]) * 1e4
        ic = float(pd.Series(p).corr(pd.Series(fwd), method="spearman"))
        go = np.abs(p) >= c["threshold"]
        net = np.sign(p[go]) * fwd[go] - COST_BP
        out[coin] = {"hours": int(len(hours)), "ic_60m": round(ic, 4), "trades": int(go.sum()),
                     "gross_bp": round(float((np.sign(p[go]) * fwd[go]).mean()), 2) if go.any() else None,
                     "net_bp": round(float(net.mean()), 2) if go.any() else None,
                     "t": round(float(net.mean() / net.std() * math.sqrt(len(net))), 2) if len(net) > 2 and net.std() > 0 else None}
    out["pass"] = all((out[k]["net_bp"] or -1) > 0 and (out[k]["t"] or 0) >= 2 for k in COINS)
    return out


if __name__ == "__main__":
    r = {"train": train(), "test": test()}
    Path("reports/lstm_v2_213.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print(json.dumps(r, indent=1, default=str))
