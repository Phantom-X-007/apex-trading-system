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
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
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
BATCH = 2                                                      # coins per model call: 2 ran 4.2 s a coin, 32 ran 6.1 (16 coins, 32 threads, 2026-11-11)
SIGNALS = ("k4", "k24")


def enabled(state: Path = STATE) -> bool:
    return (Path(state) / "enabled").exists() and SRC.exists()


def candles(coin: str, now: pd.Timestamp) -> pd.DataFrame:
    from .hl_data import _candles
    d = _candles(coin, "1h", int((now - pd.Timedelta(hours=LOOKBACK + 12)).timestamp() * 1000))
    return d[d.index < now.floor("h")] if len(d) else d        # the forming candle is not finished


def predictor(cached: bool = True):
    """The published model on the CPU. Imports the cloned repository, which is why the owner has to switch this on.
    cached: decode with a key/value cache (_cached_generate) instead of the published loop, same forecast, about 9 times faster."""
    sys.path.insert(0, str(SRC.resolve()))
    from model import Kronos, KronosPredictor, KronosTokenizer
    import torch
    torch.set_num_threads(os.cpu_count() or 1)                  # every logical core: torch takes the 24 physical ones, 32 ran 8 % faster here (2026-11-11)
    p = KronosPredictor(from_pretrained(Kronos, MODEL), from_pretrained(KronosTokenizer, TOKENIZER), device="cpu", max_context=512)
    p.model.eval(), p.tokenizer.eval()                          # the published model forecasts with dropout off; huggingface_hub 1.8's from_pretrained
                                                                # no longer sets it, so forecasts before 2026-11-11 13:00 UTC ran with it on (section 59)
    if cached:
        published = p.generate
        p.generate = lambda x, xs, ys, pred_len, T, top_k, top_p, n, verbose: (
            _cached_generate(p, x, xs, ys, pred_len, T, top_k, top_p, n) if _cacheable(p, len(x[0]), pred_len) else published(x, xs, ys, pred_len, T, top_k, top_p, n, verbose))
    return p


def from_pretrained(cls, repo: str):
    """The published weights from the local Hugging Face cache, with no request to the Hub; the Hub only when the cache lacks them.
    Offline the forecast keeps the snapshot already in the cache; online it would follow a revision the publisher pushed later."""
    try:
        return cls.from_pretrained(repo, local_files_only=True)
    except (OSError, ValueError):                               # huggingface_hub's LocalEntryNotFoundError is both
        return cls.from_pretrained(repo)


def _cacheable(p, n: int, pred_len: int) -> bool:
    """The cache is exact only while the whole sequence fits the context (no sliding window) and dropout is off."""
    return n + pred_len <= p.max_context and not p.model.training and not p.tokenizer.training


def _cached_generate(p, x, x_stamp, y_stamp, pred_len, T, top_k, top_p, sample_count):
    """The published auto_regressive_inference (model/kronos.py) step for step, but each new candle runs through the transformer once,
    attending to cached keys and values, instead of the whole sequence being rerun at every one of the pred_len steps. The causal mask
    means the earlier positions' states never change, so the logits are the same up to float rounding, and the random draws are taken in
    the same order with the same shapes. Returns the same (series, pred_len, features) array of the mean of sample_count paths."""
    import torch
    import torch.nn.functional as F
    from model.kronos import sample_from_logits
    m, tok = p.model, p.tokenizer
    with torch.inference_mode():
        x = torch.clip(torch.from_numpy(np.array(x).astype(np.float32)), -p.clip, p.clip)
        xs, ys = (torch.from_numpy(np.array(s).astype(np.float32)) for s in (x_stamp, y_stamp))
        rep = lambda t: t.unsqueeze(1).repeat(1, sample_count, 1, 1).reshape(-1, t.size(1), t.size(2))
        x, xs, ys = rep(x), rep(xs), rep(ys)
        pre, post = tok.encode(x, half=True)
        n, rows = x.size(1), pre.size(0)
        stamp = torch.cat([xs, ys], dim=1)
        rot = m.transformer[0].self_attn.rotary                                   # the published rotary tables, positions 0..n+pred_len-1
        t = torch.arange(n + pred_len).type_as(rot.inv_freq)
        emb = torch.cat([torch.einsum("i,j->ij", t, rot.inv_freq)] * 2, dim=-1)
        cos, sin = emb.cos()[None, None], emb.sin()[None, None]
        kv: List[Optional[tuple]] = [None] * len(m.transformer)
        ca = m.dep_layer.cross_attn
        heads = lambda lin, h, a: lin(h).view(rows, h.size(1), a.n_heads, a.head_dim).transpose(1, 2)
        ctx: List = []

        def forward(s1, s2, st, at):                                              # Kronos.decode_s1 for the new positions only
            h = m.embedding([s1, s2]) + m.time_emb(st)
            k_, c, s = h.size(1), cos[:, :, at:at + h.size(1)], sin[:, :, at:at + h.size(1)]
            for j, blk in enumerate(m.transformer):
                a, z = blk.self_attn, blk.norm1(h)
                q, k, v = heads(a.q_proj, z, a), heads(a.k_proj, z, a), heads(a.v_proj, z, a)
                q, k = q * c + a.rotary._rotate_half(q) * s, k * c + a.rotary._rotate_half(k) * s
                if kv[j] is not None:
                    k, v = torch.cat([kv[j][0], k], dim=2), torch.cat([kv[j][1], v], dim=2)
                kv[j] = (k, v)
                o = F.scaled_dot_product_attention(q, k, v, is_causal=k_ > 1)    # one new query sees every cached key
                h = h + a.out_proj(o.transpose(1, 2).contiguous().view(rows, k_, a.d_model))
                h = h + blk.ffn(blk.norm2(h))
            h = m.norm(h)
            ctx.append((heads(ca.k_proj, h, ca), heads(ca.v_proj, h, ca)))      # the dependency layer's keys and values (its rotary is at position 0, the identity)
            return h[:, -1]

        last = forward(pre, post, stamp[:, :n], 0)
        gen_pre, gen_post = pre.new_empty(rows, pred_len), post.new_empty(rows, pred_len)
        for i in range(pred_len):
            s_pre = sample_from_logits(m.head(last), temperature=T, top_k=top_k, top_p=top_p, sample_logits=True)
            ck, cv = (torch.cat([c[w] for c in ctx], dim=2) for w in (0, 1))
            ctx[:] = [(ck, cv)]
            q = heads(ca.q_proj, m.embedding.emb_s1(s_pre), ca)                   # Kronos.decode_s2 at the last position
            o = F.scaled_dot_product_attention(q, ck, cv, is_causal=False)
            x2 = m.dep_layer.norm(last.unsqueeze(1) + ca.out_proj(o.transpose(1, 2).contiguous().view(rows, 1, ca.d_model)))
            s_post = sample_from_logits(m.head.cond_forward(x2)[:, -1], temperature=T, top_k=top_k, top_p=top_p, sample_logits=True)
            gen_pre[:, i], gen_post[:, i] = s_pre.squeeze(-1), s_post.squeeze(-1)
            if i < pred_len - 1:
                last = forward(s_pre, s_post, stamp[:, n + i:n + i + 1], n + i)
        z = tok.decode([torch.cat([pre, gen_pre], dim=1).contiguous(), torch.cat([post, gen_post], dim=1).contiguous()], half=True)
        z = z.reshape(-1, sample_count, z.size(1), z.size(2)).cpu().numpy().mean(axis=1)
        return z[:, -pred_len:, :]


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
    last = now.floor("h") - pd.Timedelta(hours=1)
    x = pd.Series(pd.date_range(last - pd.Timedelta(hours=LOOKBACK - 1), last, freq="h"))
    y = pd.Series(pd.date_range(last + pd.Timedelta(hours=1), periods=PRED_LEN, freq="h"))

    def get(c):
        try:
            return fetch(c, now)
        except Exception:
            return None

    frames, names, rows, p, t0 = [], [], [], None, time.time()

    def infer():
        nonlocal p
        p = p or make()
        out = p.predict_batch(frames, [x] * len(frames), [y] * len(frames), pred_len=PRED_LEN, T=TEMPERATURE, top_p=TOP_P, sample_count=SAMPLES, verbose=False)
        rows.extend({"coin": c, **to_signals(o)} for c, o in zip(names, out))
        frames.clear(), names.clear()

    with ThreadPoolExecutor(1) as pool:                         # one fetcher, so the venue sees the same request pace; the model runs while it waits
        for c, d in zip(coins, pool.map(get, coins)):
            if d is not None and len(d) >= LOOKBACK and d.index[-1] == last:   # a coin whose newest finished candle is missing is skipped, not forecast from stale data
                d = d.iloc[-LOOKBACK:]
                frames.append(pd.DataFrame({"open": d["o"], "high": d["h"], "low": d["l"], "close": d["c"], "volume": d["v"]}).reset_index(drop=True))
                names.append(c)
            if len(frames) == BATCH:
                infer()
    if frames:
        infer()
    if not rows:
        return {"status": "no coin with enough candles"}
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
