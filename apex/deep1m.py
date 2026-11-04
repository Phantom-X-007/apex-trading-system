"""Dynamic pattern recognition: a neural net reads the raw 1-minute chart and keeps learning month by month.

PRE-REGISTERED 2026-11-01, before running. Trial cluster 28 (3 horizons + the SMC-gating read = 4 trials).
No hand-made rules or indicators. Input per sample: the last 240 minutes of
  standardised return, bar range, close position in bar, log volume vs 24 h median, taker-buy share - 0.5,
  log trade count vs median, and BTC's standardised return and taker share at the same minutes
(8 channels x 240), plus daily trend score, hour of day and current volatility.
Targets: forward move open[t+1] -> close[t+h] for h = 15, 60, 240 min, standardised by volatility.
Model: dilated 1-D CNN (~60 k parameters), Huber loss, multi-horizon heads.
Dynamic/online protocol: train on 2024-01..2024-06; then for each month M from 2024-07 to 2025-12:
  predict M with the current model (out of sample), then fine-tune on M (purged of its last 4 h) plus a 30 %
  replay of older data. The model therefore adapts every month and never sees a month before predicting it.
Read-outs (development 2024-07..2025-12): IC per horizon; trading the most confident calls with a causal
  cutoff (previous month's 99th / 99.9th percentile of |prediction|), one position per coin, at 13 bp
  (taker) and 3 bp (maker best case); and gating the 57 k SMC setups (apex.smc_confluence events) by the
  net's 60-minute call. Pass = daily Sharpe >= 1 at 13 bp, both years positive -> then the 2026 holdout.
"""
from __future__ import annotations

import math
import time

import numpy as np
import pandas as pd
import torch
import torch.nn as nn

from .scalp1m import COINS, trend_direction

W = 240
STEP = 5
HZ = (15, 60, 240)
torch.set_num_threads(24)


def coin_arrays(coin: str, btc: pd.DataFrame | None):
    df = pd.read_parquet(f"data/m1/{coin}.parquet").astype(np.float64)
    c, o, h, l = df["close"], df["open"], df["high"], df["low"]
    r = np.log(c).diff()
    sig = r.rolling(1440, min_periods=720).std().shift(1)
    med = df["qvol"].rolling(1440, min_periods=720).median().shift(1)
    nmed = df["n"].rolling(1440, min_periods=720).median().shift(1)
    rng = (h - l)
    ch = {
        "r": r / sig, "rng": (rng / c) / sig, "clv": ((c - l) / rng.replace(0, np.nan) - 0.5),
        "lv": np.log(df["qvol"] / med), "tb": df["tbq"] / df["qvol"] - 0.5, "nr": np.log(df["n"] / nmed),
    }
    X = pd.DataFrame(ch, index=df.index)
    if btc is None:
        X["br"], X["btb"] = X["r"], X["tb"]
    else:
        X["br"], X["btb"] = btc["r"].reindex(df.index), btc["tb"].reindex(df.index)
    X = X.replace([np.inf, -np.inf], np.nan).fillna(0.0).clip(-10, 10).astype(np.float32)
    z = trend_direction(df.index, coin)[1].fillna(0.0)
    hr = df.index.hour + df.index.minute / 60
    S = np.stack([z.to_numpy(), np.sin(2 * np.pi * hr / 24), np.cos(2 * np.pi * hr / 24),
                  np.log(sig.fillna(sig.median()) * 1e4).to_numpy()], 1).astype(np.float32)
    Y, Ybp = [], []
    for k in HZ:
        bp = (c.shift(-k) / o.shift(-1) - 1) * 1e4
        Ybp.append(bp.to_numpy())
        Y.append((bp / (sig * 1e4 * math.sqrt(k))).clip(-5, 5).to_numpy())
    Y = np.stack(Y, 1).astype(np.float32); Ybp = np.stack(Ybp, 1).astype(np.float32)
    ok = np.isfinite(sig.to_numpy()) & np.isfinite(Y).all(1)
    t = np.arange(len(df))
    valid = ok & (t >= 1440 + W) & (t < len(df) - max(HZ) - 2) & (t % STEP == 0)
    return {"X": X.to_numpy(), "S": S, "Y": np.nan_to_num(Y), "Ybp": Ybp, "idx": df.index, "valid": valid,
            "btc": pd.DataFrame({"r": X["r"], "tb": X["tb"]}) if coin == "BTC" else None}


class Net(nn.Module):
    def __init__(self, cin=8, ch=32, ns=4):
        super().__init__()
        self.inp = nn.Conv1d(cin, ch, 5, padding=2)
        self.blocks = nn.ModuleList([nn.Sequential(nn.Conv1d(ch, ch, 3, padding=d, dilation=d), nn.GELU(),
                                                   nn.Conv1d(ch, ch, 1)) for d in (1, 2, 4, 8, 16, 32, 64)])
        self.norm = nn.ModuleList([nn.BatchNorm1d(ch) for _ in self.blocks])
        self.head = nn.Sequential(nn.Linear(ch * 2 + ns, 64), nn.GELU(), nn.Dropout(0.1), nn.Linear(64, len(HZ)))

    def forward(self, x, s):
        h = self.inp(x.transpose(1, 2))
        for b, n in zip(self.blocks, self.norm):
            h = h + n(b(h))
        z = torch.cat([h.mean(-1), h[..., -15:].mean(-1), s], 1)
        return self.head(z)


class Panel:
    def __init__(self):
        btc = None
        self.c = []
        for coin in COINS:
            a = coin_arrays(coin, btc)
            if coin == "BTC":
                btc = a["btc"]
            self.c.append(a)
            print("loaded", coin, int(a["valid"].sum()), flush=True)
        self.off = np.arange(-W + 1, 1)

    def samples(self, t0, t1):
        out = []
        for ci, a in enumerate(self.c):
            m = a["valid"] & (a["idx"] >= t0) & (a["idx"] < t1)
            out.append(np.stack([np.full(m.sum(), ci), np.flatnonzero(m)], 1))
        return np.concatenate(out)

    def batch(self, smp):
        X, S, Y = [], [], []
        for ci in np.unique(smp[:, 0]):
            a = self.c[ci]
            t = smp[smp[:, 0] == ci, 1]
            X.append(a["X"][t[:, None] + self.off]); S.append(a["S"][t]); Y.append(a["Y"][t])
        return (torch.from_numpy(np.concatenate(X)), torch.from_numpy(np.concatenate(S)),
                torch.from_numpy(np.concatenate(Y)))


def fit(net, panel, smp, epochs, lr, bs=1024, seed=0):
    rng = np.random.default_rng(seed)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=1e-4)
    loss_f = nn.HuberLoss(delta=1.0)
    net.train()
    for ep in range(epochs):
        perm = smp[rng.permutation(len(smp))]
        tot = 0.0
        for k in range(0, len(perm), bs):
            b = perm[k:k + bs]
            b = b[np.lexsort((b[:, 1], b[:, 0]))]
            x, s, y = panel.batch(b)
            opt.zero_grad()
            loss = loss_f(net(x, s), y)
            loss.backward()
            nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            tot += float(loss) * len(b)
        print(f"  epoch {ep} loss {tot / len(perm):.4f}", flush=True)


@torch.no_grad()
def predict(net, panel, smp, bs=4096):
    net.eval()
    smp = smp[np.lexsort((smp[:, 1], smp[:, 0]))]
    P = []
    for k in range(0, len(smp), bs):
        x, s, _ = panel.batch(smp[k:k + bs])
        P.append(net(x, s).numpy())
    return smp, np.concatenate(P)


def online(first="2024-07-01", last="2026-01-01"):
    torch.manual_seed(0)
    panel = Panel()
    net = Net()
    tr = panel.samples(pd.Timestamp("2024-01-01"), pd.Timestamp(first) - pd.Timedelta(hours=4))
    t = time.time()
    fit(net, panel, tr, epochs=3, lr=1e-3)
    print("initial fit", len(tr), round(time.time() - t), "s", flush=True)
    months = pd.date_range(first, last, freq="MS")
    rows = []
    rng = np.random.default_rng(1)
    for m0, m1 in zip(months[:-1], months[1:]):
        te = panel.samples(m0, m1)
        smp, p = predict(net, panel, te)
        for (ci, ti), pr in zip(smp, p):
            pass
        a = pd.DataFrame({"coin": smp[:, 0], "t": smp[:, 1], **{f"p{h}": p[:, k] for k, h in enumerate(HZ)}})
        a["time"] = [panel.c[ci]["idx"][ti] for ci, ti in zip(a["coin"], a["t"])]
        for k, h in enumerate(HZ):
            a[f"y{h}"] = [panel.c[ci]["Ybp"][ti, k] for ci, ti in zip(a["coin"], a["t"])]
        a["month"] = str(m0.date())
        rows.append(a)
        ic = {h: round(float(a[f"p{h}"].corr(a[f"y{h}"], method="spearman")), 4) for h in HZ}
        print("month", m0.date(), "n", len(a), "IC", ic, flush=True)
        new = panel.samples(m0, m1 - pd.Timedelta(hours=4))
        old = panel.samples(pd.Timestamp("2024-01-01"), m0 - pd.Timedelta(hours=4))
        old = old[rng.choice(len(old), min(len(old), int(0.3 * len(new))), replace=False)]
        fit(net, panel, np.concatenate([new, old]), epochs=1, lr=3e-4, seed=int(m0.month))
    out = pd.concat(rows, ignore_index=True)
    out.to_parquet("data/m1/_deep_dev_preds.parquet")
    torch.save(net.state_dict(), "models/deep1m_dev.pt")
    return out


def trade_read(P: pd.DataFrame, cost_bp: float):
    res = {}
    P = P.sort_values("time")
    for h in HZ:
        a = P[["coin", "time", "month", f"p{h}", f"y{h}"]].dropna()
        a["absp"] = a[f"p{h}"].abs()
        q = a.groupby("month")["absp"].quantile([0.99, 0.999]).unstack()
        q = q.shift(1)                                         # causal: previous month's distribution
        for lvl in (0.99, 0.999):
            cut = a["month"].map(q[lvl])
            sel = a[a["absp"] >= cut]
            rows = []
            for ci, g in sel.groupby("coin"):
                free = pd.Timestamp.min
                for r in g.itertuples():
                    if r.time < free:
                        continue
                    rows.append((r.time, np.sign(getattr(r, f"p{h}")) * getattr(r, f"y{h}") - cost_bp))
                    free = r.time + pd.Timedelta(minutes=h)
            tr = pd.DataFrame(rows, columns=["t", "net"]).set_index("t")
            if tr.empty:
                continue
            days = pd.date_range("2024-08-01", "2025-12-31", freq="D")
            d = tr["net"].resample("1D").sum().reindex(days, fill_value=0.0)
            yr = {str(y): round(float(g.mean() / g.std() * math.sqrt(365)), 2) if g.std() > 0 else None
                  for y, g in d.groupby(d.index.year)}
            res[f"h{h}_top{(1 - lvl) * 100:g}%_{cost_bp:g}bp"] = {
                "trades": len(tr), "mean_net_bp": round(float(tr["net"].mean()), 2),
                "hit": round(float((tr["net"] > 0).mean()), 3),
                "sharpe": round(float(d.mean() / d.std() * math.sqrt(365)), 2) if d.std() > 0 else None, "by_year": yr}
    return res


if __name__ == "__main__":
    import json
    P = online()
    out = {"ic": {h: round(float(P[f"p{h}"].corr(P[f"y{h}"], method="spearman")), 4) for h in HZ}}
    for cost in (13.0, 3.0):
        out.update(trade_read(P, cost))
    print(json.dumps(out, indent=1))
    json.dump(out, open("reports/deep1m_dev.json", "w"), indent=1)
