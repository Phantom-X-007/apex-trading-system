"""What people read and how futures traders are placed. Wikipedia page views and the CFTC's weekly positions. Neither holds a price.

python -m apex.data.crowd      downloads both into data/events/
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from .cross import _get, _put

COT, WIKI = Path("data/events/cot.parquet"), Path("data/events/wiki.parquet")
COT_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"             # the legacy report, futures only
WIKI_URL = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/{}/daily/20150701/20260930"
# ETF stand-in to the contract it stands for. Fixed before any of it was read
COT_MARKETS: Dict[str, str] = {"SPY": "13874A", "QQQ": "209742", "EWJ": "240741", "TLT": "020601", "GLD": "088691", "SLV": "084691", "CPER": "085692", "USO": "067651", "UNG": "023651", "FXE": "099741", "FXY": "097741"}
# Coin to its article, and any older title. Views count against the exact title, so a renamed page needs both. Fixed before any of it was read
ARTICLES: Dict[str, Tuple[str, ...]] = {
    "BTC": ("Bitcoin",), "ETH": ("Ethereum",), "XRP": ("Ripple_(payment_protocol)", "XRP_Ledger"), "SOL": ("Solana_(blockchain_platform)",), "DOGE": ("Dogecoin",),
    "ADA": ("Cardano_(blockchain_platform)",), "LTC": ("Litecoin",), "BCH": ("Bitcoin_Cash",), "DOT": ("Polkadot_(cryptocurrency)",), "LINK": ("Chainlink_(blockchain)",),
    "AVAX": ("Avalanche_(blockchain_platform)",), "BNB": ("BNB_(cryptocurrency)",), "XLM": ("Stellar_(payment_network)",), "XMR": ("Monero",), "ZEC": ("Zcash",),
    "DASH": ("Dash_(cryptocurrency)",), "EOS": ("EOS.IO",), "TRX": ("Tron_(cryptocurrency)",), "SHIB": ("Shiba_Inu_(cryptocurrency)",), "UNI": ("Uniswap",),
    "FIL": ("Filecoin",), "ETC": ("Ethereum_Classic",), "ATOM": ("Cosmos_(blockchain)",), "XTZ": ("Tezos",), "ALGO": ("Algorand",),
    "HBAR": ("Hedera_(distributed_ledger)",), "VET": ("VeChain",), "IOTA": ("IOTA_(technology)",), "NEO": ("NEO_(blockchain_platform)",), "TON": ("TON_(blockchain)", "The_Open_Network"),
    "MANA": ("Decentraland",), "AXS": ("Axie_Infinity",), "BAT": ("Basic_Attention_Token",), "ICP": ("Internet_Computer",),
    "MKR": ("MakerDAO",), "PEPE": ("Pepe_(cryptocurrency)",), "AAVE": ("Aave",), "SUI": ("Sui_(blockchain)",), "NEAR": ("Near_Protocol",),
}


def cot_rows(rows: List[dict]) -> pd.DataFrame:
    """Each report on one line a contract. Speculators' net position over open interest."""
    out = []
    for r in rows:
        oi = float(r.get("open_interest_all") or 0.0)
        if oi > 0:
            out.append({"date": pd.Timestamp(r["report_date_as_yyyy_mm_dd"]).floor("D"), "code": r["cftc_contract_market_code"], "net": (float(r["noncomm_positions_long_all"]) - float(r["noncomm_positions_short_all"])) / oi})
    return pd.DataFrame(out)


def download_cot() -> pd.DataFrame:
    codes = ",".join(f"'{c}'" for c in COT_MARKETS.values())
    q = urllib.parse.urlencode({"$select": "report_date_as_yyyy_mm_dd,cftc_contract_market_code,noncomm_positions_long_all,noncomm_positions_short_all,open_interest_all", "$where": f"cftc_contract_market_code in({codes})", "$limit": "50000", "$order": "report_date_as_yyyy_mm_dd"})
    d = cot_rows(json.loads(_get(f"{COT_URL}?{q}", timeout=120)))
    d = d.drop_duplicates(["date", "code"], keep="last").pivot(index="date", columns="code", values="net").sort_index()
    by_etf = pd.DataFrame({e: d[c] for e, c in COT_MARKETS.items() if c in d.columns})
    _put(by_etf, COT)
    return by_etf


def wiki_series(body: bytes) -> pd.Series:
    x = json.loads(body)["items"]
    return pd.Series({pd.Timestamp(i["timestamp"][:8]): float(i["views"]) for i in x}).sort_index()


def download_wiki(pause: float = 1.5) -> pd.DataFrame:
    out = {}
    for coin, titles in ARTICLES.items():
        parts = []
        for t in titles:
            try:
                parts.append(wiki_series(_get(WIKI_URL.format(urllib.parse.quote(t, safe="_()")), timeout=60)))
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
                print("no views for", t, type(e).__name__, getattr(e, "code", ""), flush=True)
            time.sleep(pause)                              # Wikimedia refuses a fast run with 429, which is not the same as no page
        if parts:
            out[coin] = pd.concat(parts, axis=1).sum(axis=1, min_count=1)
    d = pd.DataFrame(out).sort_index()
    _put(d, WIKI)
    return d


if __name__ == "__main__":
    c = download_cot()
    print("positions", c.shape, c.index[0].date(), c.index[-1].date(), c.notna().sum().to_dict(), flush=True)
    w = download_wiki()
    print("views", w.shape, w.index[0].date(), w.index[-1].date(), {k: str(v.first_valid_index().date()) for k, v in w.items()}, flush=True)
