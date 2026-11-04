"""YAML config → wired objects."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import yaml

from .alpha.base import Alpha, LifecycleConfig
from .alpha.asia_breakout import AsiaBreakout
from .alpha.fast_hull import FastHull
from .alpha.frama_regime import FramaRegime
from .alpha.smc import Confluence, SmcPullback
from .alpha.trend_vt import TrendVT
from .core.specs import spec_for
from .core.types import SymbolSpec
from .data.loaders import load_csv, load_mt5, load_ccxt, resample
from .ensemble.arbiter import Arbiter
from .risk.governor import RiskConfig

ALPHAS = {c.name: c for c in (FastHull, FramaRegime, SmcPullback, Confluence, AsiaBreakout, TrendVT)}


def load(path: str) -> Dict:
    cfg = yaml.safe_load(Path(path).read_text())
    cfg["_dir"] = str(Path(path).resolve().parent.parent)
    return cfg


def resolve(cfg: Dict, p: str) -> str:
    q = Path(p)
    return str(q if q.is_absolute() else Path(cfg["_dir"]) / q)


def data(cfg: Dict):
    df = _raw_data(cfg)
    rule = cfg["data"].get("resample")
    return resample(df, rule) if rule else df


def _raw_data(cfg: Dict):
    d = cfg["data"]
    src = d.get("source", "csv")
    if src == "csv":
        return load_csv(resolve(cfg, d["path"]), d.get("tz_offset_hours", 0))
    if src == "mt5":
        return load_mt5(cfg["symbol"], cfg.get("timeframe", "M5"), d.get("bars", 200_000))
    if src == "ccxt":
        return load_ccxt(d.get("exchange", "binance"), d["market"], d.get("tf", "5m"), d.get("since", "2024-01-01T00:00:00Z"))
    raise ValueError(src)


def spec(cfg: Dict) -> SymbolSpec:
    s = cfg.get("spec", {})
    return spec_for(s.get("preset", cfg["symbol"]), **s.get("overrides", {}))


def lifecycle_override(alpha: Alpha, over: Dict):
    if not over:
        return
    d = alpha.lifecycle.__dict__.copy()
    d.update(over)
    alpha.lifecycle = LifecycleConfig(**d)


def alphas(cfg: Dict, only: str | None = None) -> List[Alpha]:
    out = []
    for name, a in cfg.get("alphas", {}).items():
        if only and name != only:
            continue
        if not only and not a.get("enabled", True):
            continue
        inst = ALPHAS[name](a.get("params"))
        lifecycle_override(inst, a.get("lifecycle"))
        out.append(inst)
    return out


def arbiter(cfg: Dict, only: str | None = None) -> Arbiter:
    a = cfg.get("arbiter", {})
    return Arbiter(alphas(cfg, only), a.get("weights"), a.get("conflict_margin", 0.25), a.get("min_score", 0.05))


def risk(cfg: Dict) -> RiskConfig:
    return RiskConfig(**cfg.get("risk", {}))
