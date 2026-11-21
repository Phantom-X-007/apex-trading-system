"""The NautilusTrader trial (APEX 2.0 phase 2): does Nautilus's Rust core, with its Hyperliquid adapter, do what APEX's own code does, as well?

Three stages, docs/NAUTILUS_TRIAL.md:
  A  stage_a.py  market data only, no keys: Nautilus's adapter and APEX's recorder path side by side on the TESTNET for the same window.
  B  stage_b.py  backtest parity: the weekend fade as a Nautilus Strategy against apex.hl_xyz.weekend_fade on the same bars.
  C  stage_c.py  tiny testnet orders, reconciliation, recovery after a kill, reconnects. OFF: it runs only with the owner's switch file AND
                 the testnet key variables in the process.

Why here and not apex/venues/nautilus/ (the brief's path): apex/venues.py is a module, so apex.venues cannot hold a subpackage; Python finds
the module first and `import apex.venues.nautilus` fails (checked 2026-11-20). Moving the trial there needs venues.py turned into a package.

NautilusTrader is LGPL-3.0: APEX imports it as an installed library and changes none of it, which the licence allows without relicensing APEX.
It is optional (requirements-optional.txt): nothing that runs today imports this package, and each stage says what is missing if it is not
installed. Pinned to 1.231.0 because the adapter's API moves fast (the online "latest" docs already describe LiveNode and a renamed exec config).
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Tuple

VERSION = "1.231.0"
COINS: Tuple[str, ...] = ("BTC", "ETH", "SOL")
VENUE = "HYPERLIQUID"
OUT = Path("reports/nautilus_trial")
TESTNET_WS = "wss://api.hyperliquid-testnet.xyz/ws"
TESTNET_INFO = "https://api.hyperliquid-testnet.xyz/info"


def require() -> str:
    """The installed version, or ImportError naming the fix. A different version runs, with a warning, since the API is pinned to VERSION."""
    try:
        import nautilus_trader
    except ImportError as e:
        raise ImportError(f"nautilus_trader is not installed: pip install -r requirements-optional.txt (nautilus_trader=={VERSION})") from e
    v = getattr(nautilus_trader, "__version__", "?")
    if v != VERSION:
        print(f"warning: nautilus_trader {v} is installed; this trial was written against {VERSION}", flush=True)
    return v


def instrument_id(coin: str) -> str:
    """Nautilus's Hyperliquid symbology: {base}-USD-PERP.HYPERLIQUID; builder markets keep their dex prefix (xyz:TSLA-USD-PERP)."""
    return f"{coin}-USD-PERP.{VENUE}"


def coin_of(iid: str) -> str:
    return str(iid).split(".")[0].rsplit("-USD-PERP", 1)[0]


def testnet():
    """HyperliquidEnvironment.TESTNET, after checking Nautilus's own URLs for it are the testnet's. Every stage builds its clients with this."""
    from nautilus_trader.core import nautilus_pyo3 as p
    env = p.HyperliquidEnvironment.TESTNET
    if p.get_hyperliquid_ws_url(env) != TESTNET_WS or p.get_hyperliquid_http_base_url(env) != TESTNET_INFO:
        raise RuntimeError("refusing: Nautilus's TESTNET URLs are not api.hyperliquid-testnet.xyz")
    return env


def provider_config(coins: Iterable[str] = COINS):
    """Load only these perps. Filter values must be tuples: the provider config is hashed, and a list cannot be (found 2026-11-20)."""
    from nautilus_trader.config import InstrumentProviderConfig
    return InstrumentProviderConfig(load_all=True, filters={"market_types": ("perp",), "bases": tuple(coins)})
