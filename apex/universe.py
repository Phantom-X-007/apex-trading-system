"""Multi-asset universe for breadth sleeves (trend etc.).

Pre-registered list (fixed before any result was seen, 2026-10-31): liquid ETFs across equity
indices, rates, credit, metals, energy, agriculture, FX and real estate, using split/dividend
adjusted daily closes (no futures roll gaps), plus BTC and ETH from Binance spot.
Costs are modelled per market as basis points of price (ETF/CFD-like): spread + slippage.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict

import pandas as pd

from .core.types import SymbolSpec

ETF_UNIVERSE: Dict[str, str] = {
    # equity indices
    "SPY": "equity", "QQQ": "equity", "IWM": "equity", "EFA": "equity", "EEM": "equity", "EWJ": "equity", "FXI": "equity",
    # rates and credit
    "TLT": "rates", "IEF": "rates", "SHY": "rates", "LQD": "credit", "HYG": "credit", "TIP": "rates",
    # metals
    "GLD": "metals", "SLV": "metals", "CPER": "metals", "DBB": "metals",
    # energy
    "USO": "energy", "UNG": "energy", "DBE": "energy",
    # agriculture
    "DBA": "agri", "CORN": "agri", "WEAT": "agri", "SOYB": "agri",
    # FX
    "UUP": "fx", "FXE": "fx", "FXY": "fx",
    # real estate
    "VNQ": "reits",
}
CRYPTO = {"BTCUSDT": "crypto", "ETHUSDT": "crypto"}
COST_BPS = {"equity": 2.0, "rates": 2.0, "credit": 4.0, "metals": 3.0, "energy": 5.0, "agri": 8.0, "fx": 3.0,
            "reits": 3.0, "crypto": 8.0}


def fetch_etfs(out_dir: str, start: str = "2007-01-01") -> Dict[str, Path]:
    import yfinance as yf

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for t in ETF_UNIVERSE:
        p = out / f"{t}_D1.csv"
        if not p.exists():
            d = yf.download(t, start=start, interval="1d", auto_adjust=True, progress=False)
            d.columns = [c[0].lower() if isinstance(c, tuple) else c.lower() for c in d.columns]
            d = d[["open", "high", "low", "close", "volume"]].dropna()
            d.index = pd.to_datetime(d.index).tz_localize(None)
            d.index.name = "time"
            d.to_csv(p)
        paths[t] = p
    return paths


def market_spec(symbol: str, asset_class: str, ref_price: float) -> SymbolSpec:
    """Unit-contract spec with costs as bps of a reference price (split half spread, half slippage)."""
    c = COST_BPS[asset_class] * 1e-4 * ref_price
    return SymbolSpec(symbol, contract_size=1, vol_min=1e-4, vol_step=1e-4, vol_max=1e9, tick_size=1e-4,
                      spread=c / 2, commission_per_lot=0.0, slippage=c / 4)


def load_rf(etf_dir: str = "data/etf") -> pd.Series:
    """Daily risk-free return from the 13-week T-bill yield (^IRX, saved by fetch_rf)."""
    d = pd.read_csv(Path(etf_dir) / "IRX_D1.csv", index_col=0, parse_dates=True).iloc[:, 0]
    return (d / 100 / 252).rename("rf")


def fetch_rf(etf_dir: str = "data/etf", start: str = "2006-01-01") -> Path:
    import yfinance as yf

    c = yf.download("^IRX", start=start, auto_adjust=True, progress=False)["Close"].squeeze().dropna()
    c.index = pd.to_datetime(c.index).tz_localize(None)
    c.index.name = "time"
    p = Path(etf_dir) / "IRX_D1.csv"
    c.rename("rate_pct").to_csv(p)
    return p
