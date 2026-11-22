"""Multi-chain watch-only treasury aggregator & cross-venue collateral rebalance planner.

Why this exists:
  APEX operates across self-custodial wallets (EVM L1/L2s, Solana, Bitcoin) and multiple trading
  venues (Hyperliquid, Intafaced, Binance, Bybit, OKX, Deribit, generic CCXT venues). Collateral
  cannot cross-margin across venues, so operators need one deterministic view of multi-currency
  NAV, haircutted effective collateral, counterparty/chain concentration, per-venue margin
  utilization, and minimum-cost dry-run rebalance plans before margin hits a venue's hard wall.

Absolute security boundary:
  - Strictly WATCH-ONLY and DRY-RUN PLANNING.
  - Pure Python standard library only: zero network calls, zero disk I/O, zero signing or
    private-key libraries.
  - Recursive secret guard (`assert_no_secrets`) rejects any payload containing secret/key/seed
    field names without ever echoing secret values.
  - Every planned transfer is unconditionally tagged with
    `execution_mode="DRY_RUN_HUMAN_APPROVAL_REQUIRED"` and
    `requires_explicit_owner_approval=True`.

Specification: `docs/pending/MULTI_CHAIN_TREASURY_ROUTER_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union


EXECUTION_MODE_DRY_RUN = "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
EXECUTION_MODE_WATCH_ONLY = "WATCH_ONLY_AGGREGATION"

_CENT = Decimal("0.01")
_SECONDS_PER_YEAR = 365.0 * 86400.0
_STABLE_ASSETS = frozenset({"USDC", "USDT", "USD", "DAI", "FDUSD", "USDE"})
_REBALANCE_ASSETS = ("USDC", "USDT")


# ---------------------------------------------------------------------------
# Security Mandate: Recursive Secret / Private-Key Field Guard
# ---------------------------------------------------------------------------

_FORBIDDEN_EXACT_TOKENS = frozenset({
    "secret",
    "seed",
    "mnemonic",
    "passphrase",
    "keystore",
    "xprv",
    "wif",
    "nsec",
})

_FORBIDDEN_COMPACT_SUBSTRINGS = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "secret",
    "mnemonic",
    "passphrase",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "masterkey",
    "rawkey",
    "keystore",
    "xprv",
)


def _is_forbidden_secret_key(key: Any) -> bool:
    """Return True if a mapping/field key name looks like a secret, key, seed, or mnemonic."""
    raw = str(key).strip()
    if not raw:
        return False
    # Split camelCase before lowercasing so `walletSeed` / `privateKey` tokenize cleanly.
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")
    if not normalized:
        return False
    tokens = set(normalized.split("_"))
    if tokens & _FORBIDDEN_EXACT_TOKENS:
        return True
    compact = normalized.replace("_", "")
    return any(sub in compact for sub in _FORBIDDEN_COMPACT_SUBSTRINGS)


def assert_no_secrets(payload: Any, *, _path: str = "$") -> None:
    """Recursively reject any dict/object containing secret, private key, seed, or mnemonic keys.

    Raises ValueError naming ONLY the offending key path (never the field value).
    """
    active_ids: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool)):
            return
        obj_id = id(obj)
        if obj_id in active_ids:
            return
        active_ids.add(obj_id)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    key_str = str(k)
                    child_path = f"{path}.{key_str}"
                    if _is_forbidden_secret_key(key_str):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in watch-only treasury payload at {child_path}"
                        )
                    _walk(v, child_path)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child_path = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in watch-only treasury payload at {child_path}"
                        )
                    _walk(getattr(obj, f.name), child_path)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            active_ids.discard(obj_id)

    _walk(payload, _path)


# ---------------------------------------------------------------------------
# Metadata Tables: Chains, Venues, Haircuts, Risk Tiers, Transfer Rails
# ---------------------------------------------------------------------------

SUPPORTED_CHAINS: Dict[str, Dict[str, Any]] = {
    "ethereum": {
        "chain": "ethereum",
        "label": "Ethereum Mainnet",
        "family": "evm",
        "chain_id": 1,
        "native_asset": "ETH",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 12.0,
        "finality_s": 900,
    },
    "arbitrum": {
        "chain": "arbitrum",
        "label": "Arbitrum One",
        "family": "evm",
        "chain_id": 42161,
        "native_asset": "ETH",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 0.25,
        "finality_s": 900,
    },
    "base": {
        "chain": "base",
        "label": "Base",
        "family": "evm",
        "chain_id": 8453,
        "native_asset": "ETH",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 2.0,
        "finality_s": 900,
    },
    "optimism": {
        "chain": "optimism",
        "label": "OP Mainnet",
        "family": "evm",
        "chain_id": 10,
        "native_asset": "ETH",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 2.0,
        "finality_s": 900,
    },
    "hyperevm": {
        "chain": "hyperevm",
        "label": "HyperEVM",
        "family": "evm",
        "chain_id": 999,
        "native_asset": "HYPE",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 1.0,
        "finality_s": 15,
    },
    "polygon": {
        "chain": "polygon",
        "label": "Polygon PoS",
        "family": "evm",
        "chain_id": 137,
        "native_asset": "POL",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 2.0,
        "finality_s": 256,
    },
    "bsc": {
        "chain": "bsc",
        "label": "BNB Smart Chain",
        "family": "evm",
        "chain_id": 56,
        "native_asset": "BNB",
        "address_format": "evm_0x40_eip55",
        "avg_block_s": 3.0,
        "finality_s": 45,
    },
    "solana": {
        "chain": "solana",
        "label": "Solana Mainnet",
        "family": "solana",
        "chain_id": None,
        "native_asset": "SOL",
        "address_format": "solana_base58_32bytes",
        "avg_block_s": 0.4,
        "finality_s": 15,
    },
    "bitcoin": {
        "chain": "bitcoin",
        "label": "Bitcoin Mainnet",
        "family": "bitcoin",
        "chain_id": None,
        "native_asset": "BTC",
        "address_format": "bitcoin_bech32_p2pkh_p2sh",
        "avg_block_s": 600.0,
        "finality_s": 3600,
    },
}

CHAIN_ALIASES: Dict[str, str] = {
    "eth": "ethereum",
    "ethereum_mainnet": "ethereum",
    "mainnet": "ethereum",
    "arb": "arbitrum",
    "arb1": "arbitrum",
    "arbitrum_one": "arbitrum",
    "op": "optimism",
    "op_mainnet": "optimism",
    "hyper_evm": "hyperevm",
    "matic": "polygon",
    "polygon_pos": "polygon",
    "bnb": "bsc",
    "bnb_chain": "bsc",
    "sol": "solana",
    "btc": "bitcoin",
}

SUPPORTED_VENUES: Dict[str, Dict[str, Any]] = {
    "hyperliquid": {
        "venue": "hyperliquid",
        "label": "Hyperliquid",
        "category": "perp_dex",
        "margin_currency": "USDC",
        "accepted_collateral_assets": ["USDC"],
        "preferred_chain": "arbitrum",
        "custody_tier": "self_custodial_l1",
        "hard_margin_max": 0.80,
    },
    "intafaced": {
        "venue": "intafaced",
        "label": "Intafaced Exchange",
        "category": "perp_exchange",
        "margin_currency": "USDC",
        "accepted_collateral_assets": ["USDC", "USDT"],
        "preferred_chain": "arbitrum",
        "custody_tier": "exchange",
        "hard_margin_max": 0.80,
    },
    "binance": {
        "venue": "binance",
        "label": "Binance USD-M / Spot",
        "category": "cex",
        "margin_currency": "USDT",
        "accepted_collateral_assets": ["USDT", "USDC"],
        "preferred_chain": "arbitrum",
        "custody_tier": "cex",
        "hard_margin_max": 0.85,
    },
    "bybit": {
        "venue": "bybit",
        "label": "Bybit UTA",
        "category": "cex",
        "margin_currency": "USDT",
        "accepted_collateral_assets": ["USDT", "USDC"],
        "preferred_chain": "arbitrum",
        "custody_tier": "cex",
        "hard_margin_max": 0.85,
    },
    "okx": {
        "venue": "okx",
        "label": "OKX Unified",
        "category": "cex",
        "margin_currency": "USDT",
        "accepted_collateral_assets": ["USDT", "USDC"],
        "preferred_chain": "arbitrum",
        "custody_tier": "cex",
        "hard_margin_max": 0.85,
    },
    "deribit": {
        "venue": "deribit",
        "label": "Deribit",
        "category": "cex",
        "margin_currency": "USDC",
        "accepted_collateral_assets": ["USDC", "BTC", "ETH"],
        "preferred_chain": "arbitrum",
        "custody_tier": "cex",
        "hard_margin_max": 0.85,
    },
    "ccxt": {
        "venue": "ccxt",
        "label": "Generic CCXT Venue",
        "category": "cex",
        "margin_currency": "USDC",
        "accepted_collateral_assets": ["USDC", "USDT"],
        "preferred_chain": "arbitrum",
        "custody_tier": "cex",
        "hard_margin_max": 0.80,
    },
}

# Collateral valuation multipliers h_a in [0, 1] (effective collateral = qty * price * h_a).
DEFAULT_COLLATERAL_HAIRCUTS: Dict[str, float] = {
    # Primary stablecoins (1.00)
    "USDC": 1.00,
    "USDT": 1.00,
    "USD": 1.00,
    # Secondary stablecoins
    "DAI": 0.98,
    "FDUSD": 0.98,
    "USDE": 0.95,
    # Crypto majors (0.90 - 0.95)
    "BTC": 0.95,
    "WBTC": 0.95,
    "CBBTC": 0.95,
    "UBTC": 0.95,
    "ETH": 0.92,
    "WETH": 0.92,
    "STETH": 0.90,
    "WSTETH": 0.90,
    "UETH": 0.90,
    # Liquid altcoins (0.70 - 0.85)
    "SOL": 0.85,
    "BNB": 0.82,
    "AVAX": 0.78,
    "LINK": 0.78,
    "AAVE": 0.78,
    "HYPE": 0.75,
    "ARB": 0.75,
    "OP": 0.75,
    "UNI": 0.75,
    "SUI": 0.75,
    "LTC": 0.75,
    "XRP": 0.75,
    "POL": 0.72,
    "MATIC": 0.72,
    "TON": 0.72,
    "DOGE": 0.70,
}

DEFAULT_ILLIQUID_HAIRCUT = 0.00

BRIDGE_RISK_TIER_ANNUAL_RATE: Dict[str, float] = {
    "tier_1_native": 0.50,
    "tier_1_issuer": 0.60,
    "tier_2_canonical_l2": 1.00,
    "tier_2_cex": 1.25,
    "tier_3_third_party_bridge": 2.50,
}

_RISK_TIER_RANK: Dict[str, int] = {
    "tier_1_native": 1,
    "tier_1_issuer": 2,
    "tier_2_canonical_l2": 3,
    "tier_2_cex": 4,
    "tier_3_third_party_bridge": 5,
}


def _make_rail(
    rail_id: str,
    label: str,
    rail_type: str,
    source: str,
    destination: str,
    supported_assets: Sequence[str],
    fee_usd: float,
    fee_bps: float,
    settlement_s: int,
    bridge_risk_tier: str,
) -> Dict[str, Any]:
    return {
        "rail_id": rail_id,
        "label": label,
        "rail_type": rail_type,
        "source": source,
        "destination": destination,
        "supported_assets": list(supported_assets),
        "fee_usd": float(fee_usd),
        "fee_bps": float(fee_bps),
        "settlement_s": int(settlement_s),
        "bridge_risk_tier": bridge_risk_tier,
        "unverified": True,  # Live gas/CEX fees fluctuate; confirm before human sign-off.
    }


def _build_default_transfer_rails() -> Dict[str, Dict[str, Any]]:
    rails: List[Dict[str, Any]] = [
        # --- Circle CCTP (native USDC burn/mint, tier_1_issuer) ---
        _make_rail("cctp_ethereum_to_arbitrum", "Circle CCTP Ethereum -> Arbitrum", "cctp",
                   "ethereum", "arbitrum", ("USDC",), 2.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_arbitrum_to_ethereum", "Circle CCTP Arbitrum -> Ethereum", "cctp",
                   "arbitrum", "ethereum", ("USDC",), 1.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_ethereum_to_base", "Circle CCTP Ethereum -> Base", "cctp",
                   "ethereum", "base", ("USDC",), 2.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_base_to_ethereum", "Circle CCTP Base -> Ethereum", "cctp",
                   "base", "ethereum", ("USDC",), 1.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_ethereum_to_optimism", "Circle CCTP Ethereum -> Optimism", "cctp",
                   "ethereum", "optimism", ("USDC",), 2.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_optimism_to_ethereum", "Circle CCTP Optimism -> Ethereum", "cctp",
                   "optimism", "ethereum", ("USDC",), 1.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_ethereum_to_polygon", "Circle CCTP Ethereum -> Polygon", "cctp",
                   "ethereum", "polygon", ("USDC",), 2.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_polygon_to_ethereum", "Circle CCTP Polygon -> Ethereum", "cctp",
                   "polygon", "ethereum", ("USDC",), 1.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_base_to_arbitrum", "Circle CCTP Base -> Arbitrum", "cctp",
                   "base", "arbitrum", ("USDC",), 0.40, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_arbitrum_to_base", "Circle CCTP Arbitrum -> Base", "cctp",
                   "arbitrum", "base", ("USDC",), 0.40, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_optimism_to_arbitrum", "Circle CCTP Optimism -> Arbitrum", "cctp",
                   "optimism", "arbitrum", ("USDC",), 0.40, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_arbitrum_to_optimism", "Circle CCTP Arbitrum -> Optimism", "cctp",
                   "arbitrum", "optimism", ("USDC",), 0.40, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_polygon_to_arbitrum", "Circle CCTP Polygon -> Arbitrum", "cctp",
                   "polygon", "arbitrum", ("USDC",), 0.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_arbitrum_to_polygon", "Circle CCTP Arbitrum -> Polygon", "cctp",
                   "arbitrum", "polygon", ("USDC",), 0.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_solana_to_arbitrum", "Circle CCTP Solana -> Arbitrum", "cctp",
                   "solana", "arbitrum", ("USDC",), 1.00, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_arbitrum_to_solana", "Circle CCTP Arbitrum -> Solana", "cctp",
                   "arbitrum", "solana", ("USDC",), 0.60, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_solana_to_ethereum", "Circle CCTP Solana -> Ethereum", "cctp",
                   "solana", "ethereum", ("USDC",), 2.50, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_ethereum_to_solana", "Circle CCTP Ethereum -> Solana", "cctp",
                   "ethereum", "solana", ("USDC",), 3.00, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_solana_to_base", "Circle CCTP Solana -> Base", "cctp",
                   "solana", "base", ("USDC",), 0.80, 0.0, 900, "tier_1_issuer"),
        _make_rail("cctp_base_to_solana", "Circle CCTP Base -> Solana", "cctp",
                   "base", "solana", ("USDC",), 0.60, 0.0, 900, "tier_1_issuer"),

        # --- Canonical L2 Native Bridges (higher L1 gas; 7-day L2->L1 challenge period) ---
        _make_rail("native_bridge_ethereum_to_arbitrum", "Arbitrum Native Bridge L1 -> L2", "native_bridge",
                   "ethereum", "arbitrum", ("USDC", "USDT", "ETH"), 18.00, 0.0, 900, "tier_2_canonical_l2"),
        _make_rail("native_bridge_arbitrum_to_ethereum", "Arbitrum Native Bridge L2 -> L1 (7d)", "native_bridge",
                   "arbitrum", "ethereum", ("USDC", "USDT", "ETH"), 25.00, 0.0, 604800, "tier_2_canonical_l2"),
        _make_rail("native_bridge_ethereum_to_base", "Base Native Bridge L1 -> L2", "native_bridge",
                   "ethereum", "base", ("USDC", "ETH"), 16.00, 0.0, 900, "tier_2_canonical_l2"),
        _make_rail("native_bridge_base_to_ethereum", "Base Native Bridge L2 -> L1 (7d)", "native_bridge",
                   "base", "ethereum", ("USDC", "ETH"), 24.00, 0.0, 604800, "tier_2_canonical_l2"),
        _make_rail("native_bridge_ethereum_to_optimism", "Optimism Native Bridge L1 -> L2", "native_bridge",
                   "ethereum", "optimism", ("USDC", "USDT", "ETH"), 16.00, 0.0, 900, "tier_2_canonical_l2"),
        _make_rail("native_bridge_optimism_to_ethereum", "Optimism Native Bridge L2 -> L1 (7d)", "native_bridge",
                   "optimism", "ethereum", ("USDC", "USDT", "ETH"), 24.00, 0.0, 604800, "tier_2_canonical_l2"),
        _make_rail("native_bridge_ethereum_to_polygon", "Polygon PoS Native Bridge L1 -> L2", "native_bridge",
                   "ethereum", "polygon", ("USDC", "USDT", "ETH"), 15.00, 0.0, 1800, "tier_2_canonical_l2"),
        _make_rail("native_bridge_polygon_to_ethereum", "Polygon PoS Native Bridge L2 -> L1", "native_bridge",
                   "polygon", "ethereum", ("USDC", "USDT", "ETH"), 22.00, 0.0, 3600, "tier_2_canonical_l2"),

        # --- Hyperliquid & HyperEVM Native Bridges (tier_1_native) ---
        _make_rail("hl_arbitrum_deposit", "Hyperliquid Arbitrum Bridge Deposit", "hl_bridge",
                   "arbitrum", "hyperliquid", ("USDC",), 0.50, 0.0, 60, "tier_1_native"),
        _make_rail("hl_arbitrum_withdraw", "Hyperliquid Arbitrum Bridge Withdraw", "hl_bridge",
                   "hyperliquid", "arbitrum", ("USDC",), 1.00, 0.0, 240, "tier_1_native"),
        _make_rail("hyperevm_to_hyperliquid", "HyperEVM -> HyperCore Bridge", "hyperevm_bridge",
                   "hyperevm", "hyperliquid", ("USDC", "HYPE"), 0.10, 0.0, 15, "tier_1_native"),
        _make_rail("hyperliquid_to_hyperevm", "HyperCore -> HyperEVM Bridge", "hyperevm_bridge",
                   "hyperliquid", "hyperevm", ("USDC", "HYPE"), 0.10, 0.0, 15, "tier_1_native"),

        # --- Wormhole Third-Party Bridges (tier_3_third_party_bridge) ---
        _make_rail("wormhole_solana_to_arbitrum", "Wormhole Solana -> Arbitrum", "wormhole",
                   "solana", "arbitrum", ("USDC", "USDT", "SOL", "ETH"), 3.50, 5.0, 1200, "tier_3_third_party_bridge"),
        _make_rail("wormhole_arbitrum_to_solana", "Wormhole Arbitrum -> Solana", "wormhole",
                   "arbitrum", "solana", ("USDC", "USDT", "SOL", "ETH"), 3.50, 5.0, 1200, "tier_3_third_party_bridge"),
        _make_rail("wormhole_solana_to_ethereum", "Wormhole Solana -> Ethereum", "wormhole",
                   "solana", "ethereum", ("USDC", "USDT", "SOL", "ETH"), 18.00, 5.0, 1200, "tier_3_third_party_bridge"),
        _make_rail("wormhole_ethereum_to_solana", "Wormhole Ethereum -> Solana", "wormhole",
                   "ethereum", "solana", ("USDC", "USDT", "SOL", "ETH"), 18.00, 5.0, 1200, "tier_3_third_party_bridge"),
        _make_rail("wormhole_bsc_to_arbitrum", "Wormhole BSC -> Arbitrum", "wormhole",
                   "bsc", "arbitrum", ("USDC", "USDT", "BNB"), 2.50, 4.0, 900, "tier_3_third_party_bridge"),
        _make_rail("wormhole_arbitrum_to_bsc", "Wormhole Arbitrum -> BSC", "wormhole",
                   "arbitrum", "bsc", ("USDC", "USDT", "BNB"), 2.50, 4.0, 900, "tier_3_third_party_bridge"),
        _make_rail("wormhole_arbitrum_to_hyperevm", "Wormhole Arbitrum -> HyperEVM", "wormhole",
                   "arbitrum", "hyperevm", ("USDC", "ETH"), 2.00, 3.0, 600, "tier_3_third_party_bridge"),
        _make_rail("wormhole_hyperevm_to_arbitrum", "Wormhole HyperEVM -> Arbitrum", "wormhole",
                   "hyperevm", "arbitrum", ("USDC", "ETH"), 2.00, 3.0, 600, "tier_3_third_party_bridge"),
    ]

    # --- CEX Deposit & Withdrawal Rails ---
    cex_chain_matrix: Dict[str, List[Tuple[str, Tuple[str, ...], float, float, int, int]]] = {
        # (chain, assets, deposit_fee_usd, withdraw_fee_usd, deposit_s, withdraw_s)
        "binance": [
            ("arbitrum", ("USDC", "USDT", "ETH"), 0.20, 0.80, 180, 300),
            ("ethereum", ("USDC", "USDT", "ETH"), 4.00, 12.00, 600, 600),
            ("base", ("USDC", "ETH"), 0.15, 0.60, 180, 300),
            ("optimism", ("USDC", "USDT", "ETH"), 0.15, 0.80, 180, 300),
            ("polygon", ("USDC", "USDT"), 0.10, 0.80, 240, 300),
            ("solana", ("USDC", "USDT", "SOL"), 0.05, 1.00, 120, 180),
            ("bsc", ("USDC", "USDT", "BNB"), 0.25, 0.75, 180, 240),
            ("bitcoin", ("BTC",), 4.00, 15.00, 1800, 2400),
        ],
        "bybit": [
            ("arbitrum", ("USDC", "USDT", "ETH"), 0.20, 0.80, 180, 300),
            ("ethereum", ("USDC", "USDT", "ETH"), 4.00, 12.00, 600, 600),
            ("base", ("USDC", "ETH"), 0.15, 0.60, 180, 300),
            ("optimism", ("USDC", "USDT", "ETH"), 0.15, 0.80, 180, 300),
            ("polygon", ("USDC", "USDT"), 0.10, 0.80, 240, 300),
            ("solana", ("USDC", "USDT", "SOL"), 0.05, 1.00, 120, 180),
            ("bsc", ("USDC", "USDT", "BNB"), 0.25, 0.75, 180, 240),
            ("bitcoin", ("BTC",), 4.00, 15.00, 1800, 2400),
        ],
        "okx": [
            ("arbitrum", ("USDC", "USDT", "ETH"), 0.20, 0.80, 180, 300),
            ("ethereum", ("USDC", "USDT", "ETH"), 4.00, 12.00, 600, 600),
            ("base", ("USDC", "ETH"), 0.15, 0.60, 180, 300),
            ("optimism", ("USDC", "USDT", "ETH"), 0.15, 0.80, 180, 300),
            ("polygon", ("USDC", "USDT"), 0.10, 0.80, 240, 300),
            ("solana", ("USDC", "USDT", "SOL"), 0.05, 1.00, 120, 180),
            ("bsc", ("USDC", "USDT", "BNB"), 0.25, 0.75, 180, 240),
            ("bitcoin", ("BTC",), 4.00, 15.00, 1800, 2400),
        ],
        "deribit": [
            ("arbitrum", ("USDC", "ETH"), 0.25, 1.00, 240, 360),
            ("ethereum", ("USDC", "ETH"), 4.00, 12.00, 600, 600),
            ("solana", ("USDC", "SOL"), 0.05, 1.00, 180, 240),
            ("bitcoin", ("BTC",), 4.00, 15.00, 1800, 2400),
        ],
        "intafaced": [
            ("arbitrum", ("USDC", "USDT", "ETH"), 0.20, 0.80, 120, 240),
            ("ethereum", ("USDC", "USDT", "ETH"), 4.00, 12.00, 600, 600),
            ("base", ("USDC", "ETH"), 0.15, 0.60, 120, 240),
            ("solana", ("USDC", "USDT", "SOL"), 0.05, 0.80, 120, 180),
        ],
        "ccxt": [
            ("arbitrum", ("USDC", "USDT", "ETH"), 0.25, 1.00, 240, 360),
            ("ethereum", ("USDC", "USDT", "ETH"), 4.00, 12.00, 600, 600),
            ("base", ("USDC", "ETH"), 0.20, 0.80, 240, 360),
            ("optimism", ("USDC", "USDT", "ETH"), 0.20, 0.80, 240, 360),
            ("polygon", ("USDC", "USDT"), 0.15, 0.80, 240, 360),
            ("solana", ("USDC", "USDT", "SOL"), 0.05, 1.00, 180, 240),
            ("bsc", ("USDC", "USDT", "BNB"), 0.25, 0.75, 240, 300),
            ("bitcoin", ("BTC",), 4.00, 15.00, 1800, 2400),
        ],
    }

    for venue, entries in cex_chain_matrix.items():
        for chain, assets, dep_fee, wdr_fee, dep_s, wdr_s in entries:
            rails.append(
                _make_rail(
                    f"cex_deposit_{chain}_to_{venue}",
                    f"{chain.title()} -> {venue.title()} Deposit",
                    "cex_deposit",
                    chain,
                    venue,
                    assets,
                    dep_fee,
                    0.0,
                    dep_s,
                    "tier_2_cex",
                )
            )
            rails.append(
                _make_rail(
                    f"cex_withdraw_{venue}_to_{chain}",
                    f"{venue.title()} -> {chain.title()} Withdrawal",
                    "cex_withdrawal",
                    venue,
                    chain,
                    assets,
                    wdr_fee,
                    0.0,
                    wdr_s,
                    "tier_2_cex",
                )
            )

    # Direct CEX-to-CEX withdrawal rails (Arbitrum L2 vs ERC-20) so single-fee CEX transfers
    # compete cleanly without artificial double-gas charging.
    cex_peers = ("binance", "bybit", "okx", "deribit", "intafaced", "ccxt")
    for src in cex_peers:
        for dst in cex_peers:
            if src == dst:
                continue
            shared_assets = tuple(
                a for a in ("USDC", "USDT")
                if a in SUPPORTED_VENUES[src]["accepted_collateral_assets"]
                and a in SUPPORTED_VENUES[dst]["accepted_collateral_assets"]
            )
            if not shared_assets:
                continue
            rails.append(
                _make_rail(
                    f"cex_withdraw_arb_{src}_to_{dst}",
                    f"{src.title()} -> {dst.title()} (Arbitrum Rail)",
                    "cex_withdrawal",
                    src,
                    dst,
                    shared_assets,
                    0.80,
                    0.0,
                    300,
                    "tier_2_cex",
                )
            )
            rails.append(
                _make_rail(
                    f"cex_withdraw_erc20_{src}_to_{dst}",
                    f"{src.title()} -> {dst.title()} (Ethereum ERC-20 Rail)",
                    "cex_withdrawal",
                    src,
                    dst,
                    shared_assets,
                    12.00,
                    0.0,
                    600,
                    "tier_2_cex",
                )
            )

    return {r["rail_id"]: r for r in rails}


TRANSFER_RAILS: Dict[str, Dict[str, Any]] = _build_default_transfer_rails()


# ---------------------------------------------------------------------------
# Pure-Stdlib Address Format Validators (EVM EIP-55, Solana Base58, Bitcoin)
# ---------------------------------------------------------------------------

_MASK64 = (1 << 64) - 1

_KECCAK_RC: Tuple[int, ...] = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)

_KECCAK_ROT: Tuple[Tuple[int, ...], ...] = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)


def _rotl64(val: int, shift: int) -> int:
    return ((val << shift) | (val >> (64 - shift))) & _MASK64


def _keccak_f1600(state: List[int]) -> None:
    for rc in _KECCAK_RC:
        # Theta
        c = [
            state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20]
            for x in range(5)
        ]
        d = [c[(x - 1) % 5] ^ _rotl64(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            dx = d[x]
            for y in range(0, 25, 5):
                state[x + y] ^= dx
        # Rho and Pi
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl64(state[x + 5 * y], _KECCAK_ROT[x][y])
        # Chi
        for y in range(0, 25, 5):
            for x in range(5):
                state[x + y] = b[x + y] ^ ((~b[((x + 1) % 5) + y] & _MASK64) & b[((x + 2) % 5) + y])
        # Iota
        state[0] ^= rc


def _keccak256(data: bytes) -> bytes:
    """Pure-stdlib Keccak-256 (original Keccak padding 0x01, used by Ethereum EIP-55)."""
    rate = 136
    state = [0] * 25
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != 0:
        padded.append(0x00)
    padded[-1] |= 0x80

    for offset in range(0, len(padded), rate):
        block = padded[offset:offset + rate]
        for i in range(rate // 8):
            lane = int.from_bytes(block[8 * i:8 * i + 8], "little")
            state[i] ^= lane
        _keccak_f1600(state)

    out = bytearray()
    for i in range(4):
        out.extend(state[i].to_bytes(8, "little"))
    return bytes(out)


def to_eip55_checksum(address: str) -> str:
    """Convert a valid 0x-prefixed 40-hex EVM address to canonical EIP-55 mixed-case checksum."""
    if not isinstance(address, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
        raise ValueError("Invalid EVM 0x40-hex address for EIP-55 checksum conversion")
    body = address[2:].lower()
    digest_hex = _keccak256(body.encode("ascii")).hex()
    chars = [
        ch.upper() if (ch in "abcdef" and int(digest_hex[i], 16) >= 8) else ch
        for i, ch in enumerate(body)
    ]
    return "0x" + "".join(chars)


_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_MAP = {ch: idx for idx, ch in enumerate(_BASE58_ALPHABET)}
_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_MAP = {ch: idx for idx, ch in enumerate(_BECH32_CHARSET)}
_BECH32_CONST = 1
_BECH32M_CONST = 0x2BC830A3


def _b58decode(text: str) -> Optional[bytes]:
    if not text:
        return None
    num = 0
    for ch in text:
        val = _BASE58_MAP.get(ch)
        if val is None:
            return None
        num = num * 58 + val
    n_pad = 0
    for ch in text:
        if ch == "1":
            n_pad += 1
        else:
            break
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num > 0 else b""
    return (b"\x00" * n_pad) + raw


def _bech32_polymod(values: Sequence[int]) -> int:
    gen = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            if (b >> i) & 1:
                chk ^= gen[i]
    return chk


def _bech32_hrp_expand(hrp: str) -> List[int]:
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convert_bits(data: Sequence[int], from_bits: int, to_bits: int) -> Optional[List[int]]:
    acc = 0
    bits = 0
    ret: List[int] = []
    maxv = (1 << to_bits) - 1
    max_acc = (1 << (from_bits + to_bits - 1)) - 1
    for value in data:
        if value < 0 or (value >> from_bits):
            return None
        acc = ((acc << from_bits) | value) & max_acc
        bits += from_bits
        while bits >= to_bits:
            bits -= to_bits
            ret.append((acc >> bits) & maxv)
    if bits >= from_bits or ((acc << (to_bits - bits)) & maxv):
        return None
    return ret


def normalize_chain(chain: str) -> str:
    """Resolve chain aliases to canonical keys in SUPPORTED_CHAINS."""
    if not isinstance(chain, str) or not chain.strip():
        raise ValueError("chain must be a non-empty string")
    key = chain.strip().lower().replace("-", "_").replace(" ", "_")
    canonical = CHAIN_ALIASES.get(key, key)
    if canonical not in SUPPORTED_CHAINS:
        raise ValueError(f"Unsupported chain: {chain!r}")
    return canonical


def _validate_evm_address(address: str, *, verify_eip55: bool = True) -> Tuple[bool, str]:
    if not address.startswith("0x"):
        return False, "invalid_evm_prefix_expected_0x"
    body = address[2:]
    if len(body) == 64 and re.fullmatch(r"[0-9a-fA-F]{64}", body):
        return False, "invalid_evm_address_length_64_possible_private_key"
    if len(body) != 40:
        return False, f"invalid_evm_length_{len(body)}_expected_40"
    if not re.fullmatch(r"[0-9a-fA-F]{40}", body):
        return False, "invalid_evm_non_hex_characters"
    if int(body, 16) == 0:
        return False, "zero_burn_address_rejected"
    if not verify_eip55:
        return True, "0x" + body.lower()
    checksummed = to_eip55_checksum(address)
    if body != body.lower() and body != body.upper():
        if address != checksummed:
            return False, "invalid_eip55_checksum"
    return True, checksummed


def _validate_solana_address(address: str) -> Tuple[bool, str]:
    if not (32 <= len(address) <= 44):
        return False, f"invalid_solana_length_{len(address)}_expected_32_to_44"
    decoded = _b58decode(address)
    if decoded is None:
        return False, "invalid_solana_base58_characters"
    if len(decoded) != 32:
        return False, f"invalid_solana_decoded_bytes_{len(decoded)}_expected_32"
    return True, address


def _validate_bitcoin_address(address: str) -> Tuple[bool, str]:
    lower = address.lower()
    # Testnet rejection
    if lower.startswith(("tb1", "bcrt1", "m", "n", "2")):
        return False, "bitcoin_testnet_address_not_allowed"

    # Bech32 / Bech32m (SegWit v0 bc1q... / Taproot v1 bc1p...)
    if lower.startswith("bc1"):
        if address != lower and address != address.upper():
            return False, "invalid_bitcoin_bech32_mixed_case"
        if len(lower) < 14 or len(lower) > 90:
            return False, f"invalid_bitcoin_bech32_length_{len(lower)}"
        data_part = lower[3:]
        if len(data_part) < 7:
            return False, "invalid_bitcoin_bech32_data_too_short"
        data = []
        for ch in data_part:
            val = _BECH32_MAP.get(ch)
            if val is None:
                return False, "invalid_bitcoin_bech32_characters"
            data.append(val)
        witver = data[0]
        if witver > 16:
            return False, f"invalid_bitcoin_witness_version_{witver}"
        pm = _bech32_polymod(_bech32_hrp_expand("bc") + data)
        expected_const = _BECH32_CONST if witver == 0 else _BECH32M_CONST
        if pm != expected_const:
            return False, "invalid_bitcoin_bech32_checksum"
        prog = _convert_bits(data[1:-6], 5, 8)
        if prog is None or not (2 <= len(prog) <= 40):
            return False, "invalid_bitcoin_witness_program"
        if witver == 0 and len(prog) not in (20, 32):
            return False, f"invalid_bitcoin_v0_program_length_{len(prog)}"
        if witver == 1 and len(prog) != 32:
            return False, f"invalid_bitcoin_v1_taproot_length_{len(prog)}"
        return True, lower

    # Legacy Base58Check: P2PKH (1...) or P2SH (3...)
    if address[0] in ("1", "3"):
        if not (25 <= len(address) <= 35):
            return False, f"invalid_bitcoin_base58_length_{len(address)}"
        decoded = _b58decode(address)
        if decoded is None:
            return False, "invalid_bitcoin_base58_characters"
        if len(decoded) != 25:
            return False, f"invalid_bitcoin_decoded_bytes_{len(decoded)}_expected_25"
        expected_ver = 0x00 if address[0] == "1" else 0x05
        if decoded[0] != expected_ver:
            return False, f"invalid_bitcoin_version_byte_{decoded[0]:02x}"
        chk = hashlib.sha256(hashlib.sha256(decoded[:21]).digest()).digest()[:4]
        if decoded[21:] != chk:
            return False, "invalid_bitcoin_base58check_checksum"
        return True, address

    return False, "invalid_bitcoin_address_prefix"


def validate_wallet_address(
    chain: str,
    address: str,
    *,
    verify_eip55: bool = True,
) -> Tuple[bool, str]:
    """Strictly validate a watch-only wallet address for the given chain.

    Returns:
        (True, normalized_address) on success, or (False, error_code) on failure.
    """
    if not isinstance(chain, str) or not chain.strip():
        return False, "invalid_chain_empty"
    try:
        canonical_chain = normalize_chain(chain)
    except ValueError:
        return False, f"unsupported_chain:{chain.strip()}"

    if not isinstance(address, str) or not address:
        return False, "invalid_address_empty"
    if address != address.strip():
        return False, "invalid_address_whitespace"

    family = SUPPORTED_CHAINS[canonical_chain]["family"]
    if family == "evm":
        return _validate_evm_address(address, verify_eip55=verify_eip55)
    if family == "solana":
        return _validate_solana_address(address)
    if family == "bitcoin":
        return _validate_bitcoin_address(address)
    return False, f"unsupported_chain_family:{family}"


# ---------------------------------------------------------------------------
# Numeric & Venue Normalization Helpers
# ---------------------------------------------------------------------------

def _to_cents(value: Union[float, int, Decimal]) -> int:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"Non-finite numeric value rejected: {value!r}")
    dec = Decimal(str(value))
    return int((dec / _CENT).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _from_cents(cents: int) -> float:
    return float(Decimal(cents) * _CENT)


def _round_usd(value: float) -> float:
    return _from_cents(_to_cents(value))


def _round_ratio(value: float, digits: int = 6) -> float:
    if not math.isfinite(value):
        raise ValueError(f"Non-finite ratio rejected: {value!r}")
    return round(float(value), digits)


def _canonical_venue_profile(venue: str) -> Tuple[str, Dict[str, Any]]:
    """Map venue key (including `ccxt:<exchange>`) to its base profile key & profile dict."""
    v = venue.strip().lower()
    if not v:
        raise ValueError("venue must be a non-empty string")
    if v in SUPPORTED_VENUES:
        return v, SUPPORTED_VENUES[v]
    if v.startswith("ccxt:"):
        return "ccxt", SUPPORTED_VENUES["ccxt"]
    # Unknown CEX/perp venues default conservatively to generic ccxt profile.
    return "ccxt", SUPPORTED_VENUES["ccxt"]


def _validate_non_negative_balances(balances: Mapping[str, float], context: str) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for asset, qty in balances.items():
        sym = str(asset).strip().upper()
        if not sym:
            raise ValueError(f"{context}: empty asset symbol")
        if isinstance(qty, bool) or not isinstance(qty, (int, float)):
            raise ValueError(f"{context}: balance for {sym} must be numeric")
        qf = float(qty)
        if not math.isfinite(qf) or qf < 0.0:
            raise ValueError(f"{context}: balance for {sym} must be finite and >= 0 (got {qty!r})")
        out[sym] = out.get(sym, 0.0) + qf
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# Dataclasses: WalletSnapshot & VenueBalance
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WalletSnapshot:
    """Watch-only on-chain wallet snapshot (public address & balances only; zero keys)."""

    chain: str
    address: str
    balances: Dict[str, float]
    label: str = ""
    wallet_id: str = ""
    locked_balances: Dict[str, float] = field(default_factory=dict)
    as_of_utc: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        assert_no_secrets(self.balances, _path="$.balances")
        assert_no_secrets(self.locked_balances, _path="$.locked_balances")
        assert_no_secrets(self.metadata, _path="$.metadata")

        canonical_chain = normalize_chain(self.chain)
        ok, norm_or_err = validate_wallet_address(canonical_chain, self.address)
        if not ok:
            raise ValueError(f"Invalid wallet address for {canonical_chain}: {norm_or_err}")

        clean_balances = _validate_non_negative_balances(self.balances, f"wallet({canonical_chain})")
        clean_locked = _validate_non_negative_balances(self.locked_balances, f"wallet_locked({canonical_chain})")
        for sym, locked_qty in clean_locked.items():
            total_qty = clean_balances.get(sym, 0.0)
            if locked_qty > total_qty + 1e-12:
                raise ValueError(
                    f"wallet({canonical_chain}): locked balance for {sym} ({locked_qty}) exceeds total ({total_qty})"
                )

        default_id = f"{canonical_chain}:{norm_or_err}"
        resolved_id = self.wallet_id.strip() if self.wallet_id else default_id
        resolved_label = self.label.strip() if self.label else resolved_id

        object.__setattr__(self, "chain", canonical_chain)
        object.__setattr__(self, "address", norm_or_err)
        object.__setattr__(self, "balances", clean_balances)
        object.__setattr__(self, "locked_balances", clean_locked)
        object.__setattr__(self, "wallet_id", resolved_id)
        object.__setattr__(self, "label", resolved_label)
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "wallet_id": self.wallet_id,
            "label": self.label,
            "chain": self.chain,
            "address": self.address,
            "balances": dict(self.balances),
            "locked_balances": dict(self.locked_balances),
            "as_of_utc": self.as_of_utc,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class VenueBalance:
    """Watch-only trading venue balance & margin state (zero API secrets, zero signing)."""

    venue: str
    balances: Dict[str, float]
    margin_used_usd: float = 0.0
    unrealized_pnl_usd: float = 0.0
    maintenance_margin_usd: float = 0.0
    account_id: str = ""
    account_mode: str = "standard"
    margin_currency: str = ""
    deposit_chain: str = ""
    deposit_address: Optional[str] = None
    health: str = "up"
    withdrawals_enabled: bool = True
    deposits_enabled: bool = True
    spot_usdc_override: Optional[float] = None
    as_of_utc: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        assert_no_secrets(self.balances, _path="$.balances")
        assert_no_secrets(self.metadata, _path="$.metadata")

        venue_clean = str(self.venue).strip().lower()
        if not venue_clean:
            raise ValueError("venue must be a non-empty string")
        _, prof = _canonical_venue_profile(venue_clean)

        clean_balances = _validate_non_negative_balances(self.balances, f"venue({venue_clean})")
        for fname, fval in (
            ("margin_used_usd", self.margin_used_usd),
            ("maintenance_margin_usd", self.maintenance_margin_usd),
        ):
            if isinstance(fval, bool) or not isinstance(fval, (int, float)) or not math.isfinite(float(fval)) or float(fval) < 0.0:
                raise ValueError(f"venue({venue_clean}): {fname} must be finite and >= 0")

        if isinstance(self.unrealized_pnl_usd, bool) or not isinstance(self.unrealized_pnl_usd, (int, float)) or not math.isfinite(float(self.unrealized_pnl_usd)):
            raise ValueError(f"venue({venue_clean}): unrealized_pnl_usd must be finite")

        if self.spot_usdc_override is not None:
            if isinstance(self.spot_usdc_override, bool) or not isinstance(self.spot_usdc_override, (int, float)) or not math.isfinite(float(self.spot_usdc_override)) or float(self.spot_usdc_override) < 0.0:
                raise ValueError(f"venue({venue_clean}): spot_usdc_override must be finite and >= 0")

        health_clean = str(self.health).strip().lower()
        if health_clean not in ("up", "degraded", "halted"):
            raise ValueError(f"venue({venue_clean}): health must be one of up|degraded|halted (got {self.health!r})")

        dep_chain = normalize_chain(self.deposit_chain) if self.deposit_chain else prof["preferred_chain"]
        dep_addr = self.deposit_address
        if dep_addr is not None:
            ok, norm_or_err = validate_wallet_address(dep_chain, dep_addr)
            if not ok:
                raise ValueError(f"venue({venue_clean}): invalid deposit_address for {dep_chain}: {norm_or_err}")
            dep_addr = norm_or_err

        margin_ccy = self.margin_currency.strip().upper() if self.margin_currency else prof["margin_currency"]

        object.__setattr__(self, "venue", venue_clean)
        object.__setattr__(self, "balances", clean_balances)
        object.__setattr__(self, "margin_used_usd", float(self.margin_used_usd))
        object.__setattr__(self, "unrealized_pnl_usd", float(self.unrealized_pnl_usd))
        object.__setattr__(self, "maintenance_margin_usd", float(self.maintenance_margin_usd))
        object.__setattr__(self, "account_id", str(self.account_id).strip())
        object.__setattr__(self, "account_mode", str(self.account_mode).strip() or "standard")
        object.__setattr__(self, "margin_currency", margin_ccy)
        object.__setattr__(self, "deposit_chain", dep_chain)
        object.__setattr__(self, "deposit_address", dep_addr)
        object.__setattr__(self, "health", health_clean)
        object.__setattr__(self, "withdrawals_enabled", bool(self.withdrawals_enabled))
        object.__setattr__(self, "deposits_enabled", bool(self.deposits_enabled))
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "account_id": self.account_id,
            "account_mode": self.account_mode,
            "balances": dict(self.balances),
            "margin_used_usd": self.margin_used_usd,
            "unrealized_pnl_usd": self.unrealized_pnl_usd,
            "maintenance_margin_usd": self.maintenance_margin_usd,
            "margin_currency": self.margin_currency,
            "deposit_chain": self.deposit_chain,
            "deposit_address": self.deposit_address,
            "health": self.health,
            "withdrawals_enabled": self.withdrawals_enabled,
            "deposits_enabled": self.deposits_enabled,
            "spot_usdc_override": self.spot_usdc_override,
            "as_of_utc": self.as_of_utc,
            "metadata": dict(self.metadata),
        }


def _coerce_wallet(item: Union[WalletSnapshot, Mapping[str, Any]], idx: int) -> WalletSnapshot:
    assert_no_secrets(item, _path=f"$.wallets[{idx}]")
    if isinstance(item, WalletSnapshot):
        return item
    if isinstance(item, Mapping):
        return WalletSnapshot(**dict(item))
    raise TypeError(f"wallets[{idx}] must be WalletSnapshot or Mapping")


def _coerce_venue(item: Union[VenueBalance, Mapping[str, Any]], idx: int) -> VenueBalance:
    assert_no_secrets(item, _path=f"$.venue_balances[{idx}]")
    if isinstance(item, VenueBalance):
        return item
    if isinstance(item, Mapping):
        return VenueBalance(**dict(item))
    raise TypeError(f"venue_balances[{idx}] must be VenueBalance or Mapping")


def _parse_utc_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Deterministically parse an ISO-8601 UTC timestamp string (zero wall-clock calls)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _canonical_wallet_key(chain: str, address: str) -> Tuple[str, str]:
    """Return canonical deduplication key `(canonical_chain, canonical_address)`."""
    raw_chain = str(chain or "").strip()
    try:
        c = normalize_chain(raw_chain)
        family = SUPPORTED_CHAINS[c]["family"]
    except ValueError:
        c = raw_chain.lower()
        family = "evm" if str(address or "").strip().lower().startswith("0x") else "other"

    addr = str(address or "").strip()
    if family == "evm":
        addr = addr.lower()
    elif family == "bitcoin" and addr.lower().startswith("bc1"):
        addr = addr.lower()
    return (c, addr)


def _candidate_wins_snapshot(
    prev_ts: Optional[datetime],
    cand_ts: Optional[datetime],
) -> bool:
    """Return True if candidate snapshot should replace existing snapshot for same canonical wallet.

    Rules:
    - Newer parsed UTC timestamp wins.
    - Timestamped snapshot beats untimestamped snapshot.
    - Ties (same timestamp or both missing) keep the latest observation.
    """
    if cand_ts is not None and prev_ts is not None:
        return cand_ts >= prev_ts
    if cand_ts is not None and prev_ts is None:
        return True
    if cand_ts is None and prev_ts is not None:
        return False
    return True


def _deduplicate_wallet_snapshots(
    wallet_objs: Sequence[WalletSnapshot],
) -> Tuple[List[WalletSnapshot], List[Dict[str, Any]]]:
    """Deduplicate WalletSnapshot observations by canonical `(chain, address)`."""
    # Map canonical key -> (first_pos, winning_wallet, winning_ts, total_obs, dropped_as_of_list)
    slots: Dict[Tuple[str, str], Tuple[int, WalletSnapshot, Optional[datetime], int, List[Optional[str]]]] = {}
    for idx, w in enumerate(wallet_objs):
        key = _canonical_wallet_key(w.chain, w.address)
        cand_ts = _parse_utc_timestamp(w.as_of_utc)
        existing = slots.get(key)
        if existing is None:
            slots[key] = (idx, w, cand_ts, 1, [])
            continue
        first_pos, prev_w, prev_ts, count, dropped_ts = existing
        if _candidate_wins_snapshot(prev_ts, cand_ts):
            dropped_ts.append(prev_w.as_of_utc)
            slots[key] = (first_pos, w, cand_ts, count + 1, dropped_ts)
        else:
            dropped_ts.append(w.as_of_utc)
            slots[key] = (first_pos, prev_w, prev_ts, count + 1, dropped_ts)

    ordered = sorted(slots.values(), key=lambda item: item[0])
    deduped = [item[1] for item in ordered]
    audit_notes: List[Dict[str, Any]] = []
    for _pos, kept, _ts, count, dropped_ts in ordered:
        if count > 1:
            canonical_label = f"{kept.chain}:{kept.address}"
            audit_notes.append(
                {
                    "code": "DUPLICATE_WALLET_SNAPSHOT",
                    "severity": "warning",
                    "chain": kept.chain,
                    "address": kept.address,
                    "canonical_key": canonical_label,
                    "observations": count,
                    "dropped_count": count - 1,
                    "kept_wallet_id": kept.wallet_id,
                    "kept_as_of_utc": kept.as_of_utc,
                    "dropped_as_of_utc": list(dropped_ts),
                    "message": (
                        f"{canonical_label}: {count} duplicate wallet snapshots observed; "
                        f"kept authoritative snapshot (wallet_id={kept.wallet_id}, "
                        f"as_of_utc={kept.as_of_utc or 'unspecified'}) and dropped {count - 1} duplicate(s)"
                    ),
                }
            )
    audit_notes.sort(key=lambda n: n["canonical_key"])
    return deduped, audit_notes


# ---------------------------------------------------------------------------
# Treasury Aggregation
# ---------------------------------------------------------------------------

def _make_alert(
    severity: str,
    code: str,
    scope: str,
    target: str,
    metric: str,
    value: float,
    threshold: float,
    message: str,
) -> Dict[str, Any]:
    return {
        "severity": severity,
        "code": code,
        "scope": scope,
        "target": target,
        "metric": metric,
        "value": round(float(value), 4),
        "threshold": round(float(threshold), 4),
        "message": message,
    }


def aggregate_treasury(
    wallets: Sequence[Union[WalletSnapshot, Mapping[str, Any]]],
    venue_balances: Sequence[Union[VenueBalance, Mapping[str, Any]]],
    prices_usd: Mapping[str, float],
    haircuts: Optional[Mapping[str, float]] = None,
    *,
    idle_margin_target: float = 0.45,
    venue_concentration_warn_pct: float = 35.0,
    venue_concentration_crit_pct: float = 50.0,
    chain_concentration_warn_pct: float = 50.0,
    asset_concentration_warn_pct: float = 40.0,
    margin_util_warn: float = 0.60,
    margin_util_crit: float = 0.75,
) -> Dict[str, Any]:
    """Aggregate watch-only wallets and trading venue accounts into a unified treasury snapshot.

    Computes total NAV USD, haircutted effective collateral USD, per-chain/per-venue/per-asset
    concentration %, per-venue margin utilization (no cross-venue margin netting), idle deployable
    USDC, and deterministic concentration/margin/health alerts.
    """
    assert_no_secrets(wallets, _path="$.wallets")
    assert_no_secrets(venue_balances, _path="$.venue_balances")
    assert_no_secrets(prices_usd, _path="$.prices_usd")
    if haircuts is not None:
        assert_no_secrets(haircuts, _path="$.haircuts")

    if not (0.0 < float(idle_margin_target) <= 1.0):
        raise ValueError(f"idle_margin_target must be in (0, 1], got {idle_margin_target!r}")

    norm_prices: Dict[str, float] = {"USD": 1.0}
    for sym, px in prices_usd.items():
        key = str(sym).strip().upper()
        if isinstance(px, bool) or not isinstance(px, (int, float)) or not math.isfinite(float(px)) or float(px) < 0.0:
            raise ValueError(f"Invalid price for {sym!r}: {px!r}")
        norm_prices[key] = float(px)

    eff_haircuts: Dict[str, float] = dict(DEFAULT_COLLATERAL_HAIRCUTS)
    if haircuts is not None:
        for sym, factor in haircuts.items():
            key = str(sym).strip().upper()
            if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not math.isfinite(float(factor)):
                raise ValueError(f"Invalid haircut factor for {sym!r}: {factor!r}")
            hf = float(factor)
            if not (0.0 <= hf <= 1.0):
                raise ValueError(f"Haircut collateral factor for {sym!r} must be in [0.0, 1.0], got {hf}")
            eff_haircuts[key] = hf

    raw_wallet_objs = [_coerce_wallet(w, i) for i, w in enumerate(wallets)]
    wallet_objs, audit_notes = _deduplicate_wallet_snapshots(raw_wallet_objs)
    venue_objs = [_coerce_venue(v, i) for i, v in enumerate(venue_balances)]

    alerts: List[Dict[str, Any]] = []
    for note in audit_notes:
        alerts.append(
            _make_alert(
                "warning",
                "DUPLICATE_WALLET_SNAPSHOT",
                "wallet",
                note["canonical_key"],
                "duplicate_snapshot_count",
                float(note["observations"]),
                1.0,
                note["message"],
            )
        )
    unpriced_seen: Set[str] = set()
    illiquid_seen: Set[str] = set()

    def _price_of(asset: str, qty: float) -> float:
        if asset in norm_prices:
            return norm_prices[asset]
        if qty > 0.0 and asset not in unpriced_seen:
            unpriced_seen.add(asset)
            alerts.append(
                _make_alert(
                    "warning",
                    "UNPRICED_ASSET",
                    "asset",
                    asset,
                    "price_usd",
                    0.0,
                    0.0,
                    f"Asset {asset} has nonzero holdings but no USD price; valued at $0.00",
                )
            )
        return 0.0

    def _haircut_of(asset: str, qty: float) -> float:
        h = eff_haircuts.get(asset, DEFAULT_ILLIQUID_HAIRCUT)
        if qty > 0.0 and h == 0.0 and asset not in illiquid_seen:
            illiquid_seen.add(asset)
            alerts.append(
                _make_alert(
                    "warning",
                    "ILLIQUID_COLLATERAL_ZERO_HAIRCUT",
                    "asset",
                    asset,
                    "collateral_factor",
                    0.0,
                    0.0,
                    f"Asset {asset} carries 0.00 collateral factor (100% haircut); contributes $0 to effective collateral",
                )
            )
        return h

    chain_nav_cents: Dict[str, int] = {}
    venue_nav_cents: Dict[str, int] = {}
    asset_nav_cents: Dict[str, int] = {}

    total_nav_cents = 0
    total_eff_coll_cents = 0
    total_margin_used_cents = 0
    wallet_idle_usdc_cents = 0
    venue_idle_usdc_cents = 0
    total_idle_stable_cents = 0
    total_usdc_cents = 0

    wallet_records: List[Dict[str, Any]] = []
    for w in wallet_objs:
        w_nav_cents = 0
        w_eff_cents = 0
        free_balances: Dict[str, float] = {}
        free_balances_usd: Dict[str, float] = {}
        w_idle_usdc_cents = 0
        w_idle_stable_cents = 0

        for asset, qty in w.balances.items():
            px = _price_of(asset, qty)
            hc = _haircut_of(asset, qty)
            val_cents = _to_cents(qty * px)
            eff_cents = _to_cents(qty * px * hc)
            w_nav_cents += val_cents
            w_eff_cents += eff_cents
            asset_nav_cents[asset] = asset_nav_cents.get(asset, 0) + val_cents
            if asset == "USDC":
                total_usdc_cents += val_cents

            locked_qty = w.locked_balances.get(asset, 0.0)
            free_qty = max(0.0, qty - locked_qty)
            free_usd_cents = _to_cents(free_qty * px)
            free_balances[asset] = round(free_qty, 8)
            free_balances_usd[asset] = _from_cents(free_usd_cents)
            if asset == "USDC":
                w_idle_usdc_cents += free_usd_cents
            if asset in _REBALANCE_ASSETS:
                w_idle_stable_cents += free_usd_cents

        chain_nav_cents[w.chain] = chain_nav_cents.get(w.chain, 0) + w_nav_cents
        total_nav_cents += w_nav_cents
        total_eff_coll_cents += w_eff_cents
        wallet_idle_usdc_cents += w_idle_usdc_cents
        total_idle_stable_cents += w_idle_stable_cents

        wallet_records.append({
            "wallet_id": w.wallet_id,
            "label": w.label,
            "chain": w.chain,
            "address": w.address,
            "balances": dict(w.balances),
            "locked_balances": dict(w.locked_balances),
            "free_balances": free_balances,
            "free_balances_usd": free_balances_usd,
            "nav_usd": _from_cents(w_nav_cents),
            "effective_collateral_usd": _from_cents(w_eff_cents),
            "idle_usdc_usd": _from_cents(w_idle_usdc_cents),
            "as_of_utc": w.as_of_utc,
        })

    # Detect duplicate venue names so multi-subaccount snapshots stay collision-free.
    venue_counts: Dict[str, int] = {}
    for v in venue_objs:
        venue_counts[v.venue] = venue_counts.get(v.venue, 0) + 1

    venue_records: Dict[str, Dict[str, Any]] = {}
    venue_margin_util: Dict[str, float] = {}

    for idx, v in enumerate(venue_objs):
        v_key = v.venue
        if venue_counts[v.venue] > 1:
            suffix = v.account_id or f"acct{idx}"
            v_key = f"{v.venue}:{suffix}"

        _, prof = _canonical_venue_profile(v.venue)
        v_gross_cents = 0
        v_eff_gross_cents = 0
        balances_usd: Dict[str, float] = {}

        for asset, qty in v.balances.items():
            px = _price_of(asset, qty)
            hc = _haircut_of(asset, qty)
            val_cents = _to_cents(qty * px)
            eff_cents = _to_cents(qty * px * hc)
            v_gross_cents += val_cents
            v_eff_gross_cents += eff_cents
            balances_usd[asset] = _from_cents(val_cents)
            asset_nav_cents[asset] = asset_nav_cents.get(asset, 0) + val_cents
            if asset == "USDC":
                total_usdc_cents += val_cents

        upnl_cents = _to_cents(v.unrealized_pnl_usd)
        v_nav_cents = v_gross_cents + upnl_cents
        v_eff_cents = max(0, v_eff_gross_cents + upnl_cents)
        v_margin_cents = _to_cents(v.margin_used_usd)

        # Hyperliquid unifiedAccount safety check (GROUND_TRUTH.md §1.1)
        if v.venue == "hyperliquid" and v.account_mode == "unifiedAccount" and v.spot_usdc_override is not None:
            if v.spot_usdc_override + 1e-9 < v.margin_used_usd:
                alerts.append(
                    _make_alert(
                        "critical",
                        "UNIFIED_ACCOUNT_SPOT_BELOW_MARGIN",
                        "venue",
                        v_key,
                        "spot_usdc_override",
                        v.spot_usdc_override,
                        v.margin_used_usd,
                        f"{v_key}: unifiedAccount spot USDC ({v.spot_usdc_override:.2f}) is below perp margin used ({v.margin_used_usd:.2f})",
                    )
                )

        if v_eff_cents > 0:
            margin_util = _from_cents(v_margin_cents) / _from_cents(v_eff_cents)
        elif v_margin_cents > 0:
            margin_util = 1.0
        else:
            margin_util = 0.0

        # Idle deployable USDC/stables without pushing venue past idle_margin_target
        req_coll_cents = _to_cents(_from_cents(v_margin_cents) / float(idle_margin_target)) if v_margin_cents > 0 else 0
        surplus_coll_cents = max(0, v_eff_cents - req_coll_cents)
        usdc_bal_cents = _to_cents(balances_usd.get("USDC", 0.0))
        stable_bal_cents = sum(_to_cents(balances_usd.get(a, 0.0)) for a in _REBALANCE_ASSETS)

        can_withdraw = v.health == "up" and v.withdrawals_enabled
        v_idle_usdc_cents = min(usdc_bal_cents, surplus_coll_cents) if can_withdraw else 0
        v_idle_stable_cents = min(stable_bal_cents, surplus_coll_cents) if can_withdraw else 0

        venue_nav_cents[v.venue] = venue_nav_cents.get(v.venue, 0) + v_nav_cents
        total_nav_cents += v_nav_cents
        total_eff_coll_cents += v_eff_cents
        total_margin_used_cents += v_margin_cents
        venue_idle_usdc_cents += v_idle_usdc_cents
        total_idle_stable_cents += v_idle_stable_cents
        venue_margin_util[v_key] = _round_ratio(margin_util, 6)

        # Venue health & withdrawal alerts
        if v.health != "up":
            alerts.append(
                _make_alert(
                    "critical" if v.health == "halted" else "warning",
                    "VENUE_HEALTH_DEGRADED",
                    "venue",
                    v_key,
                    "health",
                    0.0 if v.health == "halted" else 0.5,
                    1.0,
                    f"{v_key}: venue health is {v.health!r}",
                )
            )
        if not v.withdrawals_enabled:
            alerts.append(
                _make_alert(
                    "warning",
                    "VENUE_WITHDRAWALS_PAUSED",
                    "venue",
                    v_key,
                    "withdrawals_enabled",
                    0.0,
                    1.0,
                    f"{v_key}: withdrawals are paused; surplus collateral cannot be deployed elsewhere",
                )
            )

        # Margin utilization alerts
        if margin_util > margin_util_crit:
            alerts.append(
                _make_alert(
                    "critical",
                    "VENUE_MARGIN_CRITICAL",
                    "venue",
                    v_key,
                    "margin_utilization",
                    margin_util,
                    margin_util_crit,
                    f"{v_key}: margin utilization {margin_util:.1%} exceeds critical threshold {margin_util_crit:.0%}",
                )
            )
        elif margin_util > margin_util_warn:
            alerts.append(
                _make_alert(
                    "warning",
                    "VENUE_MARGIN_WARNING",
                    "venue",
                    v_key,
                    "margin_utilization",
                    margin_util,
                    margin_util_warn,
                    f"{v_key}: margin utilization {margin_util:.1%} exceeds warning threshold {margin_util_warn:.0%}",
                )
            )

        venue_records[v_key] = {
            "venue_key": v_key,
            "venue": v.venue,
            "account_id": v.account_id,
            "account_mode": v.account_mode,
            "margin_currency": v.margin_currency,
            "accepted_collateral_assets": list(prof["accepted_collateral_assets"]),
            "deposit_chain": v.deposit_chain,
            "deposit_address": v.deposit_address,
            "health": v.health,
            "withdrawals_enabled": v.withdrawals_enabled,
            "deposits_enabled": v.deposits_enabled,
            "balances": dict(v.balances),
            "balances_usd": balances_usd,
            "unrealized_pnl_usd": _from_cents(upnl_cents),
            "nav_usd": _from_cents(v_nav_cents),
            "effective_collateral_usd": _from_cents(v_eff_cents),
            "margin_used_usd": _from_cents(v_margin_cents),
            "maintenance_margin_usd": _round_usd(v.maintenance_margin_usd),
            "margin_utilization": _round_ratio(margin_util, 6),
            "margin_utilization_pct": round(margin_util * 100.0, 2),
            "surplus_collateral_usd": _from_cents(surplus_coll_cents),
            "idle_usdc_usd": _from_cents(v_idle_usdc_cents),
            "idle_stable_usd": _from_cents(v_idle_stable_cents),
            "as_of_utc": v.as_of_utc,
        }

    # Concentration percentages relative to positive total NAV
    total_nav_usd = _from_cents(total_nav_cents)
    denom_nav = total_nav_usd if total_nav_usd > 0.0 else 0.0

    chain_nav_usd = {k: _from_cents(v) for k, v in sorted(chain_nav_cents.items())}
    venue_nav_usd = {k: _from_cents(v) for k, v in sorted(venue_nav_cents.items())}
    asset_nav_usd = {k: _from_cents(v) for k, v in sorted(asset_nav_cents.items())}

    chain_conc_pct = {
        k: round((max(0.0, val) / denom_nav) * 100.0, 2) if denom_nav > 0.0 else 0.0
        for k, val in chain_nav_usd.items()
    }
    venue_conc_pct = {
        k: round((max(0.0, val) / denom_nav) * 100.0, 2) if denom_nav > 0.0 else 0.0
        for k, val in venue_nav_usd.items()
    }
    asset_conc_pct = {
        k: round((max(0.0, val) / denom_nav) * 100.0, 2) if denom_nav > 0.0 else 0.0
        for k, val in asset_nav_usd.items()
    }

    # Concentration alerts
    for venue_name, pct in venue_conc_pct.items():
        if pct > venue_concentration_crit_pct:
            alerts.append(
                _make_alert(
                    "critical",
                    "VENUE_CONCENTRATION_CRITICAL",
                    "venue",
                    venue_name,
                    "concentration_pct",
                    pct,
                    venue_concentration_crit_pct,
                    f"{venue_name}: single-venue counterparty concentration {pct:.2f}% exceeds critical cap {venue_concentration_crit_pct:.1f}%",
                )
            )
        elif pct > venue_concentration_warn_pct:
            alerts.append(
                _make_alert(
                    "warning",
                    "VENUE_CONCENTRATION_WARNING",
                    "venue",
                    venue_name,
                    "concentration_pct",
                    pct,
                    venue_concentration_warn_pct,
                    f"{venue_name}: single-venue counterparty concentration {pct:.2f}% exceeds warning threshold {venue_concentration_warn_pct:.1f}%",
                )
            )

    for chain_name, pct in chain_conc_pct.items():
        if pct > chain_concentration_warn_pct:
            alerts.append(
                _make_alert(
                    "warning",
                    "CHAIN_CONCENTRATION_WARNING",
                    "chain",
                    chain_name,
                    "concentration_pct",
                    pct,
                    chain_concentration_warn_pct,
                    f"{chain_name}: single-chain concentration {pct:.2f}% exceeds warning threshold {chain_concentration_warn_pct:.1f}%",
                )
            )

    for asset_name, pct in asset_conc_pct.items():
        if asset_name not in _STABLE_ASSETS and pct > asset_concentration_warn_pct:
            alerts.append(
                _make_alert(
                    "warning",
                    "ASSET_CONCENTRATION_WARNING",
                    "asset",
                    asset_name,
                    "concentration_pct",
                    pct,
                    asset_concentration_warn_pct,
                    f"{asset_name}: volatile single-asset concentration {pct:.2f}% exceeds warning threshold {asset_concentration_warn_pct:.1f}%",
                )
            )

    # Deterministic alert ordering: critical before warning, then code, then target.
    sev_order = {"critical": 0, "warning": 1}
    alerts.sort(key=lambda a: (sev_order.get(a["severity"], 9), a["code"], a["target"]))

    crit_count = sum(1 for a in alerts if a["severity"] == "critical")
    warn_count = sum(1 for a in alerts if a["severity"] == "warning")

    return {
        "watch_only": True,
        "execution_mode": EXECUTION_MODE_WATCH_ONLY,
        "total_nav_usd": total_nav_usd,
        "total_effective_collateral_usd": _from_cents(total_eff_coll_cents),
        "total_margin_used_usd": _from_cents(total_margin_used_cents),
        "total_usdc_usd": _from_cents(total_usdc_cents),
        "wallet_idle_usdc_usd": _from_cents(wallet_idle_usdc_cents),
        "venue_idle_usdc_usd": _from_cents(venue_idle_usdc_cents),
        "total_idle_deployable_usdc_usd": _from_cents(wallet_idle_usdc_cents + venue_idle_usdc_cents),
        "total_idle_deployable_stable_usd": _from_cents(total_idle_stable_cents),
        "chain_nav_usd": chain_nav_usd,
        "venue_nav_usd": venue_nav_usd,
        "asset_nav_usd": asset_nav_usd,
        "chain_concentration_pct": chain_conc_pct,
        "venue_concentration_pct": venue_conc_pct,
        "asset_concentration_pct": asset_conc_pct,
        "venue_margin_utilization": dict(sorted(venue_margin_util.items())),
        "wallets": wallet_records,
        "venues": dict(sorted(venue_records.items())),
        "haircuts_used": {k: float(v) for k, v in sorted(eff_haircuts.items())},
        "prices_usd": {k: float(v) for k, v in sorted(norm_prices.items())},
        "audit_notes": audit_notes,
        "warnings": [note["message"] for note in audit_notes],
        "alerts": alerts,
        "alert_counts": {
            "critical": crit_count,
            "warning": warn_count,
            "total": len(alerts),
        },
        "ok": crit_count == 0,
    }


# ---------------------------------------------------------------------------
# Cross-Venue Collateral Rebalance Planner (Dry-Run Only)
# ---------------------------------------------------------------------------

def estimate_rail_cost(
    rail: Mapping[str, Any],
    notional_usd: float,
    *,
    annual_opportunity_rate: float = 0.15,
) -> Dict[str, Any]:
    """Compute direct fees, capital-in-transit penalty, and total planning cost for one rail."""
    assert_no_secrets(rail, _path="$.rail")
    if notional_usd <= 0.0 or not math.isfinite(notional_usd):
        raise ValueError(f"notional_usd must be finite and > 0, got {notional_usd!r}")
    fee_usd = float(rail["fee_usd"])
    fee_bps = float(rail["fee_bps"])
    settlement_s = int(rail["settlement_s"])
    risk_tier = str(rail["bridge_risk_tier"])
    risk_rate = BRIDGE_RISK_TIER_ANNUAL_RATE.get(risk_tier, 2.50)

    gross_cents = _to_cents(notional_usd)
    gross = _from_cents(gross_cents)
    flat_cents = _to_cents(fee_usd)
    var_cents = _to_cents(gross * (fee_bps / 10_000.0))
    direct_cents = flat_cents + var_cents
    net_cents = gross_cents - direct_cents

    transit_penalty = gross * (settlement_s / _SECONDS_PER_YEAR) * (float(annual_opportunity_rate) + risk_rate)
    transit_penalty = round(transit_penalty, 4)
    direct_usd = _from_cents(direct_cents)
    total_cost = round(direct_usd + transit_penalty, 4)

    return {
        "rail_id": str(rail["rail_id"]),
        "gross_notional_usd": gross,
        "flat_fee_usd": _from_cents(flat_cents),
        "variable_fee_usd": _from_cents(var_cents),
        "direct_fee_usd": direct_usd,
        "net_received_usd": _from_cents(net_cents),
        "capital_in_transit_penalty_usd": transit_penalty,
        "total_cost_usd": total_cost,
        "settlement_s": settlement_s,
        "bridge_risk_tier": risk_tier,
    }


def _evaluate_route(
    route: Sequence[Mapping[str, Any]],
    gross_cents: int,
    annual_opportunity_rate: float,
) -> Optional[Dict[str, Any]]:
    """Forward-simulate cent-exact fees and transit penalties across a 1..k hop rail sequence."""
    if gross_cents <= 0:
        return None
    remaining_cents = gross_cents
    total_flat_cents = 0
    total_var_cents = 0
    total_transit = 0.0
    total_settlement_s = 0
    worst_tier = "tier_1_native"
    worst_rank = 0
    hop_details: List[Dict[str, Any]] = []

    for rail in route:
        if remaining_cents <= 0:
            return None
        hop_in = _from_cents(remaining_cents)
        flat_cents = _to_cents(float(rail["fee_usd"]))
        var_cents = _to_cents(hop_in * (float(rail["fee_bps"]) / 10_000.0))
        direct_cents = flat_cents + var_cents
        hop_out_cents = remaining_cents - direct_cents
        if hop_out_cents <= 0:
            return None

        settlement_s = int(rail["settlement_s"])
        tier = str(rail["bridge_risk_tier"])
        risk_rate = BRIDGE_RISK_TIER_ANNUAL_RATE.get(tier, 2.50)
        transit_pen = hop_in * (settlement_s / _SECONDS_PER_YEAR) * (annual_opportunity_rate + risk_rate)

        total_flat_cents += flat_cents
        total_var_cents += var_cents
        total_transit += transit_pen
        total_settlement_s += settlement_s
        rank = _RISK_TIER_RANK.get(tier, 99)
        if rank > worst_rank:
            worst_rank = rank
            worst_tier = tier

        hop_details.append({
            "rail_id": str(rail["rail_id"]),
            "rail_type": str(rail.get("rail_type", "")),
            "source": str(rail["source"]),
            "destination": str(rail["destination"]),
            "gross_in_usd": hop_in,
            "direct_fee_usd": _from_cents(direct_cents),
            "net_out_usd": _from_cents(hop_out_cents),
            "settlement_s": settlement_s,
            "bridge_risk_tier": tier,
        })
        remaining_cents = hop_out_cents

    direct_fee_cents = gross_cents - remaining_cents
    direct_fee_usd = _from_cents(direct_fee_cents)
    net_received_usd = _from_cents(remaining_cents)
    transit_usd = round(total_transit, 4)
    total_cost_usd = round(direct_fee_usd + transit_usd, 4)
    eff_cost_bps = round((total_cost_usd / net_received_usd) * 10_000.0, 4)

    return {
        "route_rails": [str(r["rail_id"]) for r in route],
        "rail_id": "->".join(str(r["rail_id"]) for r in route),
        "hop_count": len(route),
        "hops": hop_details,
        "gross_cents": gross_cents,
        "direct_fee_cents": direct_fee_cents,
        "net_received_cents": remaining_cents,
        "gross_notional_usd": _from_cents(gross_cents),
        "flat_fee_usd": _from_cents(total_flat_cents),
        "variable_fee_usd": _from_cents(total_var_cents),
        "direct_fee_usd": direct_fee_usd,
        "net_received_usd": net_received_usd,
        "capital_in_transit_penalty_usd": transit_usd,
        "total_cost_usd": total_cost_usd,
        "effective_cost_bps": eff_cost_bps,
        "estimated_settlement_s": total_settlement_s,
        "bridge_risk_tier": worst_tier,
    }


def _solve_gross_cents_for_net(
    route: Sequence[Mapping[str, Any]],
    target_net_cents: int,
    annual_opportunity_rate: float = 0.15,
) -> Optional[int]:
    """Invert sequential rail fees to find gross USD cents required to deliver >= target_net_cents."""
    need = _from_cents(target_net_cents)
    for rail in reversed(route):
        bps_frac = float(rail["fee_bps"]) / 10_000.0
        if bps_frac >= 1.0:
            return None
        need = (need + float(rail["fee_usd"])) / (1.0 - bps_frac)
    if not math.isfinite(need) or need <= 0.0:
        return None
    gross_c = _to_cents(need)
    # Adjust up by at most a few cents if cent-rounding on variable bps leaves net 1c short.
    for _ in range(4):
        ev = _evaluate_route(route, gross_c, annual_opportunity_rate)
        if ev is not None and ev["net_received_cents"] >= target_net_cents:
            return gross_c
        gross_c += 1
    return gross_c


def _find_routes(
    rail_index: Mapping[str, List[Mapping[str, Any]]],
    source_node: str,
    dest_node: str,
    asset: str,
    max_hops: int,
) -> List[List[Mapping[str, Any]]]:
    """Find all simple directed routes (1..max_hops) from source_node to dest_node supporting asset."""
    if source_node == dest_node or max_hops < 1:
        return []
    found: List[List[Mapping[str, Any]]] = []

    def _dfs(curr: str, path: List[Mapping[str, Any]], visited: Set[str]) -> None:
        if len(path) >= max_hops:
            return
        for rail in rail_index.get(curr, ()):
            if asset not in rail["supported_assets"]:
                continue
            nxt = str(rail["destination"])
            if nxt in visited:
                continue
            new_path = path + [rail]
            if nxt == dest_node:
                found.append(new_path)
            elif len(new_path) < max_hops:
                _dfs(nxt, new_path, visited | {nxt})

    _dfs(source_node, [], {source_node})
    return found


def _normalize_allowlist(entries: Iterable[str]) -> Tuple[Set[str], Set[str]]:
    """Return (exact_set, lower_set) for strict yet EVM-case-safe destination allowlist checks."""
    exact: Set[str] = set()
    lower: Set[str] = set()
    for raw in entries:
        if not isinstance(raw, str) or not raw.strip():
            continue
        s = raw.strip()
        exact.add(s)
        lower.add(s.lower())
    return exact, lower


def _is_destination_allowlisted(
    venue_rec: Mapping[str, Any],
    exact_allow: Set[str],
    lower_allow: Set[str],
) -> bool:
    candidates = [
        str(venue_rec.get("venue_key", "")),
        str(venue_rec.get("venue", "")),
    ]
    acct = str(venue_rec.get("account_id", "")).strip()
    if acct:
        candidates.append(acct)
        candidates.append(f"{venue_rec.get('venue', '')}:{acct}")
    dep_addr = venue_rec.get("deposit_address")
    dep_chain = str(venue_rec.get("deposit_chain", "")).strip()
    if isinstance(dep_addr, str) and dep_addr:
        candidates.append(dep_addr)
        if dep_chain:
            candidates.append(f"{dep_chain}:{dep_addr}")

    for cand in candidates:
        if not cand:
            continue
        if cand in exact_allow:
            return True
        # EVM addresses and venue identifiers match case-insensitively; Solana/Bitcoin Base58 match exact.
        if cand.startswith("0x") or cand == cand.lower():
            if cand.lower() in lower_allow:
                return True
        elif ":" in cand:
            prefix, rest = cand.split(":", 1)
            if rest.startswith("0x") and cand.lower() in lower_allow:
                return True
    return False


def _deterministic_transfer_id(
    seq_no: int,
    source_id: str,
    dest_id: str,
    asset: str,
    rail_id: str,
    gross_cents: int,
) -> str:
    payload = f"{seq_no}|{source_id}|{dest_id}|{asset}|{rail_id}|{gross_cents}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"dryrun-xfer-{seq_no:03d}-{digest}"


def plan_collateral_rebalance(
    treasury_snapshot: Mapping[str, Any],
    target_margin_util: float = 0.45,
    max_margin_util: float = 0.70,
    allowlisted_destinations: Optional[Iterable[str]] = None,
    max_single_transfer_usd: float = 25000.0,
    max_daily_transfer_usd: float = 100000.0,
    min_transfer_usd: float = 500.0,
    *,
    rails: Optional[Mapping[str, Mapping[str, Any]]] = None,
    daily_transferred_so_far_usd: float = 0.0,
    annual_opportunity_rate: float = 0.15,
    max_hops: int = 2,
) -> Dict[str, Any]:
    """Plan deterministic, lowest-cost dry-run collateral transfers to relieve margin-stressed venues.

    Strictly watch-only / dry-run: enforces destination allowlist, per-transfer cap, daily cap,
    dust floor, exact cent-level equity conservation, and unconditionally tags EVERY transfer with
    `execution_mode="DRY_RUN_HUMAN_APPROVAL_REQUIRED"` and `requires_explicit_owner_approval=True`.
    """
    assert_no_secrets(treasury_snapshot, _path="$.treasury_snapshot")
    if rails is not None:
        assert_no_secrets(rails, _path="$.rails")

    # Validate planner parameters
    if not (0.0 < float(target_margin_util) < float(max_margin_util) <= 1.0):
        raise ValueError(
            f"Require 0 < target_margin_util < max_margin_util <= 1.0 "
            f"(got target={target_margin_util!r}, max={max_margin_util!r})"
        )
    for pname, pval in (
        ("max_single_transfer_usd", max_single_transfer_usd),
        ("max_daily_transfer_usd", max_daily_transfer_usd),
        ("min_transfer_usd", min_transfer_usd),
        ("daily_transferred_so_far_usd", daily_transferred_so_far_usd),
        ("annual_opportunity_rate", annual_opportunity_rate),
    ):
        if isinstance(pval, bool) or not isinstance(pval, (int, float)) or not math.isfinite(float(pval)) or float(pval) < 0.0:
            raise ValueError(f"{pname} must be finite and >= 0 (got {pval!r})")
    if float(max_single_transfer_usd) <= 0.0:
        raise ValueError("max_single_transfer_usd must be > 0")
    if int(max_hops) < 1 or int(max_hops) > 3:
        raise ValueError("max_hops must be between 1 and 3")

    active_rails = TRANSFER_RAILS if rails is None else rails
    rail_index: Dict[str, List[Mapping[str, Any]]] = {}
    for rail in active_rails.values():
        src = str(rail["source"]).strip().lower()
        rail_index.setdefault(src, []).append(rail)
    for src in rail_index:
        rail_index[src].sort(key=lambda r: str(r["rail_id"]))

    venues_raw: Mapping[str, Mapping[str, Any]] = treasury_snapshot.get("venues", {})
    wallets_raw: Sequence[Mapping[str, Any]] = treasury_snapshot.get("wallets", [])
    haircuts_used: Mapping[str, float] = treasury_snapshot.get("haircuts_used", DEFAULT_COLLATERAL_HAIRCUTS)

    warnings: List[str] = []
    if allowlisted_destinations is None:
        allowlist_mode = "snapshot_internal_default"
        default_entries: List[str] = sorted(venues_raw.keys())
        exact_allow, lower_allow = _normalize_allowlist(default_entries)
        allowlisted_out = sorted(exact_allow)
        warnings.append(
            "allowlisted_destinations was omitted; defaulted strictly to internal snapshot venues. "
            "Supply an explicit owner-approved allowlist before operational use."
        )
    else:
        allowlist_mode = "explicit"
        exact_allow, lower_allow = _normalize_allowlist(allowlisted_destinations)
        allowlisted_out = sorted(exact_allow)

    max_single_cents = _to_cents(max_single_transfer_usd)
    max_daily_cents = _to_cents(max_daily_transfer_usd)
    already_used_daily_cents = _to_cents(daily_transferred_so_far_usd)
    remaining_daily_cents = max(0, max_daily_cents - already_used_daily_cents)
    min_transfer_cents = _to_cents(min_transfer_usd)

    pre_total_nav_cents = _to_cents(float(treasury_snapshot.get("total_nav_usd", 0.0)))
    pre_total_eff_cents = _to_cents(float(treasury_snapshot.get("total_effective_collateral_usd", 0.0)))

    # Propagate upstream duplicate-snapshot warnings if present
    for upstream_warn in treasury_snapshot.get("warnings", ()):
        if isinstance(upstream_warn, str) and upstream_warn and upstream_warn not in warnings:
            warnings.append(upstream_warn)

    # Defensively deduplicate raw wallet dicts by canonical (chain, address) so hand-crafted
    # snapshots cannot double-count withdrawal budgets or break equity conservation (W2-24).
    wallet_slots: Dict[Tuple[str, str], Tuple[int, Mapping[str, Any], Optional[datetime], int]] = {}
    dropped_nav_cents = 0
    dropped_eff_cents = 0
    for idx, w in enumerate(wallets_raw):
        w_chain = str(w.get("chain", "")).strip()
        w_addr = str(w.get("address", "")).strip()
        if w_chain and w_addr:
            canon_key = _canonical_wallet_key(w_chain, w_addr)
        else:
            fallback_id = str(w.get("wallet_id", f"wallet:{idx}")).strip() or f"wallet:{idx}"
            canon_key = ("", fallback_id)
        cand_ts = _parse_utc_timestamp(w.get("as_of_utc"))
        existing = wallet_slots.get(canon_key)
        if existing is None:
            wallet_slots[canon_key] = (idx, w, cand_ts, 1)
        else:
            first_pos, prev_w, prev_ts, count = existing
            if _candidate_wins_snapshot(prev_ts, cand_ts):
                dropped_nav_cents += _to_cents(float(prev_w.get("nav_usd", 0.0)))
                dropped_eff_cents += _to_cents(float(prev_w.get("effective_collateral_usd", 0.0)))
                wallet_slots[canon_key] = (first_pos, w, cand_ts, count + 1)
            else:
                dropped_nav_cents += _to_cents(float(w.get("nav_usd", 0.0)))
                dropped_eff_cents += _to_cents(float(w.get("effective_collateral_usd", 0.0)))
                wallet_slots[canon_key] = (first_pos, prev_w, prev_ts, count + 1)

    deduped_wallet_entries: List[Tuple[str, Mapping[str, Any]]] = []
    for _pos, w_rec, _ts, count in sorted(wallet_slots.values(), key=lambda item: item[0]):
        w_chain = str(w_rec.get("chain", "")).strip()
        w_addr = str(w_rec.get("address", "")).strip()
        if w_chain and w_addr:
            c_chain, c_addr = _canonical_wallet_key(w_chain, w_addr)
            w_ledger_key = f"{c_chain}:{c_addr}"
        else:
            w_ledger_key = str(w_rec.get("wallet_id", f"wallet:{_pos}"))
        if count > 1:
            warn_msg = (
                f"{w_ledger_key}: {count} duplicate wallet rows detected in planner snapshot; "
                f"kept authoritative observation and dropped {count - 1} duplicate(s)"
            )
            if warn_msg not in warnings:
                warnings.append(warn_msg)
        deduped_wallet_entries.append((w_ledger_key, w_rec))

    if dropped_nav_cents != 0 or dropped_eff_cents != 0:
        pre_total_nav_cents = max(0, pre_total_nav_cents - dropped_nav_cents)
        pre_total_eff_cents = max(0, pre_total_eff_cents - dropped_eff_cents)

    # Mutable per-account ledger state for independent post-rebalance conservation accounting
    wallet_nav_cents: Dict[str, int] = {}
    wallet_eff_cents: Dict[str, int] = {}
    for w_ledger_key, w in deduped_wallet_entries:
        wallet_nav_cents[w_ledger_key] = _to_cents(float(w.get("nav_usd", 0.0)))
        wallet_eff_cents[w_ledger_key] = _to_cents(float(w.get("effective_collateral_usd", 0.0)))

    venue_nav_cents: Dict[str, int] = {}
    venue_eff_cents: Dict[str, int] = {}
    venue_margin_cents: Dict[str, int] = {}
    venue_pre_util: Dict[str, float] = {}
    for v_key, vrec in venues_raw.items():
        nav_c = _to_cents(float(vrec.get("nav_usd", 0.0)))
        eff_c = _to_cents(float(vrec.get("effective_collateral_usd", 0.0)))
        m_c = _to_cents(float(vrec.get("margin_used_usd", 0.0)))
        venue_nav_cents[v_key] = nav_c
        venue_eff_cents[v_key] = eff_c
        venue_margin_cents[v_key] = m_c
        venue_pre_util[v_key] = float(vrec.get("margin_utilization", 0.0))

    # Build mutable surplus source pools
    sources: List[Dict[str, Any]] = []
    for idx, (w_ledger_key, w) in enumerate(deduped_wallet_entries):
        chain = str(w["chain"]).strip().lower()
        wid = str(w.get("wallet_id", f"{chain}:{w.get('address', '')}:{idx}"))
        free_usd_map = w.get("free_balances_usd", {})
        avail_by_asset: Dict[str, int] = {}
        for asset in _REBALANCE_ASSETS:
            c = _to_cents(float(free_usd_map.get(asset, 0.0)))
            if c > 0:
                avail_by_asset[asset] = c
        if avail_by_asset:
            sources.append({
                "source_id": wid,
                "source_type": "wallet",
                "node": chain,
                "chain": chain,
                "address": str(w.get("address", "")),
                "avail_by_asset_cents": avail_by_asset,
                "surplus_cap_cents": sum(avail_by_asset.values()),
                "venue_key": None,
                "wallet_key": w_ledger_key,
            })

    for v_key, vrec in sorted(venues_raw.items()):
        if not bool(vrec.get("withdrawals_enabled", True)) or str(vrec.get("health", "up")) != "up":
            continue
        eff_c = venue_eff_cents[v_key]
        m_c = venue_margin_cents[v_key]
        u_pre = venue_pre_util[v_key]
        if m_c > 0 and u_pre > target_margin_util:
            continue
        keep_c = _to_cents(_from_cents(m_c) / float(target_margin_util)) if m_c > 0 else 0
        surplus_c = max(0, eff_c - keep_c)
        if surplus_c <= 0:
            continue
        bal_usd_map = vrec.get("balances_usd", {})
        avail_by_asset = {}
        for asset in _REBALANCE_ASSETS:
            c = min(_to_cents(float(bal_usd_map.get(asset, 0.0))), surplus_c)
            if c > 0:
                avail_by_asset[asset] = c
        if avail_by_asset:
            base_node, _ = _canonical_venue_profile(str(vrec["venue"]))
            sources.append({
                "source_id": v_key,
                "source_type": "venue",
                "node": base_node,
                "chain": str(vrec.get("deposit_chain", "")),
                "address": vrec.get("deposit_address"),
                "avail_by_asset_cents": avail_by_asset,
                "surplus_cap_cents": surplus_c,
                "venue_key": v_key,
                "wallet_key": None,
            })

    sources.sort(key=lambda s: s["source_id"])

    # Identify margin-stressed venues needing collateral inflows
    stressed: List[Tuple[float, int, str]] = []
    for v_key, vrec in venues_raw.items():
        m_c = venue_margin_cents[v_key]
        eff_c = venue_eff_cents[v_key]
        if m_c <= 0:
            continue
        u = (_from_cents(m_c) / _from_cents(eff_c)) if eff_c > 0 else 1.0
        if u > float(max_margin_util):
            req_c = _to_cents(_from_cents(m_c) / float(target_margin_util))
            deficit_c = max(0, req_c - eff_c)
            if deficit_c > 0:
                stressed.append((-u, -deficit_c, v_key))
    stressed.sort()

    transfers: List[Dict[str, Any]] = []
    blocked_transfers: List[Dict[str, Any]] = []
    unmet_deficits: List[Dict[str, Any]] = []

    total_gross_cents = 0
    total_direct_fee_cents = 0
    total_net_cents = 0
    total_eff_fee_loss_cents = 0
    total_transit_penalty = 0.0
    seq_no = 0

    for _, neg_deficit_c, v_key in stressed:
        vrec = venues_raw[v_key]
        rem_deficit_c = -neg_deficit_c
        dest_node, dest_prof = _canonical_venue_profile(str(vrec["venue"]))
        accepted_assets = list(vrec.get("accepted_collateral_assets", dest_prof["accepted_collateral_assets"]))

        # Health / deposit gate
        if str(vrec.get("health", "up")) == "halted":
            blocked_transfers.append({
                "destination_id": v_key,
                "destination_venue": str(vrec["venue"]),
                "deficit_usd": _from_cents(rem_deficit_c),
                "reason": "destination_halted",
                "execution_mode": EXECUTION_MODE_DRY_RUN,
                "requires_explicit_owner_approval": True,
            })
            unmet_deficits.append({
                "destination_id": v_key,
                "unmet_deficit_usd": _from_cents(rem_deficit_c),
                "reason": "destination_halted",
            })
            continue

        if not bool(vrec.get("deposits_enabled", True)):
            blocked_transfers.append({
                "destination_id": v_key,
                "destination_venue": str(vrec["venue"]),
                "deficit_usd": _from_cents(rem_deficit_c),
                "reason": "destination_deposits_disabled",
                "execution_mode": EXECUTION_MODE_DRY_RUN,
                "requires_explicit_owner_approval": True,
            })
            unmet_deficits.append({
                "destination_id": v_key,
                "unmet_deficit_usd": _from_cents(rem_deficit_c),
                "reason": "destination_deposits_disabled",
            })
            continue

        # Strict destination allowlist gate
        if not _is_destination_allowlisted(vrec, exact_allow, lower_allow):
            blocked_transfers.append({
                "destination_id": v_key,
                "destination_venue": str(vrec["venue"]),
                "deficit_usd": _from_cents(rem_deficit_c),
                "reason": "destination_not_allowlisted",
                "execution_mode": EXECUTION_MODE_DRY_RUN,
                "requires_explicit_owner_approval": True,
            })
            unmet_deficits.append({
                "destination_id": v_key,
                "unmet_deficit_usd": _from_cents(rem_deficit_c),
                "reason": "destination_not_allowlisted",
            })
            continue

        # Iterative greedy min-cost pairing for this stressed venue
        while rem_deficit_c > 1:
            if rem_deficit_c < min_transfer_cents:
                unmet_deficits.append({
                    "destination_id": v_key,
                    "unmet_deficit_usd": _from_cents(rem_deficit_c),
                    "reason": "below_min_transfer_threshold",
                })
                break
            if remaining_daily_cents < min_transfer_cents:
                unmet_deficits.append({
                    "destination_id": v_key,
                    "unmet_deficit_usd": _from_cents(rem_deficit_c),
                    "reason": "daily_transfer_cap_reached",
                })
                break

            cap_this_leg_c = min(max_single_cents, remaining_daily_cents)
            if cap_this_leg_c < min_transfer_cents:
                unmet_deficits.append({
                    "destination_id": v_key,
                    "unmet_deficit_usd": _from_cents(rem_deficit_c),
                    "reason": "single_or_daily_cap_below_min_transfer",
                })
                break

            candidates: List[Tuple[Tuple[Any, ...], Dict[str, Any], Dict[str, Any], str]] = []
            for src in sources:
                if src["venue_key"] == v_key or src["surplus_cap_cents"] < min_transfer_cents:
                    continue
                for asset in _REBALANCE_ASSETS:
                    if asset not in accepted_assets:
                        continue
                    asset_avail_c = min(src["avail_by_asset_cents"].get(asset, 0), src["surplus_cap_cents"])
                    if asset_avail_c < min_transfer_cents:
                        continue
                    asset_hc = float(haircuts_used.get(asset, DEFAULT_ILLIQUID_HAIRCUT))
                    if asset_hc <= 0.0:
                        continue

                    routes = _find_routes(rail_index, src["node"], dest_node, asset, int(max_hops))
                    for route in routes:
                        # Collateral deficit in USD requires net_asset_usd = rem_deficit / asset_hc
                        target_net_asset_c = _to_cents(_from_cents(rem_deficit_c) / asset_hc)
                        needed_gross_c = _solve_gross_cents_for_net(
                            route, target_net_asset_c, float(annual_opportunity_rate)
                        )
                        if needed_gross_c is None:
                            continue
                        gross_c = min(needed_gross_c, asset_avail_c, cap_this_leg_c)
                        if gross_c < min_transfer_cents:
                            continue
                        ev = _evaluate_route(route, gross_c, float(annual_opportunity_rate))
                        if ev is None or ev["net_received_cents"] <= 0:
                            continue
                        sort_key = (
                            ev["effective_cost_bps"],
                            ev["total_cost_usd"],
                            ev["estimated_settlement_s"],
                            ev["hop_count"],
                            src["source_id"],
                            ev["rail_id"],
                        )
                        candidates.append((sort_key, ev, src, asset))

            if not candidates:
                unmet_deficits.append({
                    "destination_id": v_key,
                    "unmet_deficit_usd": _from_cents(rem_deficit_c),
                    "reason": "insufficient_surplus_or_no_valid_rail",
                })
                break

            candidates.sort(key=lambda item: item[0])
            _, best_ev, best_src, best_asset = candidates[0]

            # Record top rejected alternative routes for the same (source, asset) or overall
            alternatives: List[Dict[str, Any]] = []
            seen_alt: Set[Tuple[str, str]] = {(best_src["source_id"], best_ev["rail_id"])}
            for _, alt_ev, alt_src, alt_asset in candidates[1:]:
                key = (alt_src["source_id"], alt_ev["rail_id"])
                if key in seen_alt:
                    continue
                seen_alt.add(key)
                alternatives.append({
                    "source_id": alt_src["source_id"],
                    "asset": alt_asset,
                    "rail_id": alt_ev["rail_id"],
                    "direct_fee_usd": alt_ev["direct_fee_usd"],
                    "capital_in_transit_penalty_usd": alt_ev["capital_in_transit_penalty_usd"],
                    "total_cost_usd": alt_ev["total_cost_usd"],
                    "effective_cost_bps": alt_ev["effective_cost_bps"],
                    "estimated_settlement_s": alt_ev["estimated_settlement_s"],
                })
                if len(alternatives) >= 3:
                    break

            seq_no += 1
            gross_c = best_ev["gross_cents"]
            fee_c = best_ev["direct_fee_cents"]
            net_c = best_ev["net_received_cents"]
            asset_hc = float(haircuts_used.get(best_asset, 1.0))
            eff_inflow_c = _to_cents(_from_cents(net_c) * asset_hc)
            eff_outflow_c = _to_cents(_from_cents(gross_c) * asset_hc)

            # Update mutable source & destination account ledgers independently
            best_src["avail_by_asset_cents"][best_asset] -= gross_c
            best_src["surplus_cap_cents"] -= gross_c
            if best_src["venue_key"] is not None:
                venue_nav_cents[best_src["venue_key"]] -= gross_c
                venue_eff_cents[best_src["venue_key"]] = max(0, venue_eff_cents[best_src["venue_key"]] - eff_outflow_c)
            elif best_src["wallet_key"] is not None:
                wallet_nav_cents[best_src["wallet_key"]] -= gross_c
                wallet_eff_cents[best_src["wallet_key"]] = max(0, wallet_eff_cents[best_src["wallet_key"]] - eff_outflow_c)

            venue_nav_cents[v_key] += net_c
            venue_eff_cents[v_key] += eff_inflow_c
            rem_deficit_c = max(0, rem_deficit_c - eff_inflow_c)
            remaining_daily_cents -= gross_c

            total_gross_cents += gross_c
            total_direct_fee_cents += fee_c
            total_net_cents += net_c
            total_eff_fee_loss_cents += (eff_outflow_c - eff_inflow_c)
            total_transit_penalty += best_ev["capital_in_transit_penalty_usd"]

            xfer_id = _deterministic_transfer_id(
                seq_no, best_src["source_id"], v_key, best_asset, best_ev["rail_id"], gross_c
            )
            transfers.append({
                "transfer_id": xfer_id,
                "execution_mode": EXECUTION_MODE_DRY_RUN,
                "requires_explicit_owner_approval": True,
                "signed": False,
                "broadcast": False,
                "source_id": best_src["source_id"],
                "source_type": best_src["source_type"],
                "source_chain": best_src["chain"],
                "source_address": best_src["address"],
                "destination_id": v_key,
                "destination_venue": str(vrec["venue"]),
                "destination_chain": str(vrec.get("deposit_chain", "")),
                "destination_address": vrec.get("deposit_address"),
                "asset": best_asset,
                "rail_id": best_ev["rail_id"],
                "route_rails": best_ev["route_rails"],
                "hop_count": best_ev["hop_count"],
                "hops": best_ev["hops"],
                "gross_notional_usd": best_ev["gross_notional_usd"],
                "flat_fee_usd": best_ev["flat_fee_usd"],
                "variable_fee_usd": best_ev["variable_fee_usd"],
                "direct_fee_usd": best_ev["direct_fee_usd"],
                "net_received_usd": best_ev["net_received_usd"],
                "capital_in_transit_penalty_usd": best_ev["capital_in_transit_penalty_usd"],
                "total_cost_usd": best_ev["total_cost_usd"],
                "effective_cost_bps": best_ev["effective_cost_bps"],
                "estimated_settlement_s": best_ev["estimated_settlement_s"],
                "bridge_risk_tier": best_ev["bridge_risk_tier"],
                "alternatives_evaluated": alternatives,
            })

    # Post-rebalance accounting & independent ledger equity conservation check
    post_total_nav_cents = sum(wallet_nav_cents.values()) + sum(venue_nav_cents.values())
    post_total_eff_cents = sum(wallet_eff_cents.values()) + sum(venue_eff_cents.values())
    conservation_delta_cents = (pre_total_nav_cents - post_total_nav_cents) - total_direct_fee_cents

    venue_before_after: Dict[str, Dict[str, Any]] = {}
    for v_key, vrec in sorted(venues_raw.items()):
        m_c = venue_margin_cents[v_key]
        post_eff_c = venue_eff_cents[v_key]
        post_u = (_from_cents(m_c) / _from_cents(post_eff_c)) if post_eff_c > 0 else (1.0 if m_c > 0 else 0.0)
        venue_before_after[v_key] = {
            "pre_effective_collateral_usd": float(vrec.get("effective_collateral_usd", 0.0)),
            "post_effective_collateral_usd": _from_cents(post_eff_c),
            "margin_used_usd": _from_cents(m_c),
            "pre_margin_utilization": _round_ratio(venue_pre_util[v_key], 6),
            "post_margin_utilization": _round_ratio(post_u, 6),
        }

    total_transit_usd = round(total_transit_penalty, 4)
    total_direct_fee_usd = _from_cents(total_direct_fee_cents)

    return {
        "watch_only": True,
        "execution_mode": EXECUTION_MODE_DRY_RUN,
        "requires_explicit_owner_approval": True,
        "allowlist_mode": allowlist_mode,
        "allowlisted_destinations": allowlisted_out,
        "transfers": transfers,
        "blocked_transfers": blocked_transfers,
        "unmet_deficits": unmet_deficits,
        "venue_margin_before_after": venue_before_after,
        "summary": {
            "transfer_count": len(transfers),
            "blocked_count": len(blocked_transfers),
            "unmet_deficit_count": len(unmet_deficits),
            "total_gross_transferred_usd": _from_cents(total_gross_cents),
            "total_net_received_usd": _from_cents(total_net_cents),
            "total_direct_fees_usd": total_direct_fee_usd,
            "total_transit_penalty_usd": total_transit_usd,
            "total_planning_cost_usd": round(total_direct_fee_usd + total_transit_usd, 4),
            "pre_total_nav_usd": _from_cents(pre_total_nav_cents),
            "post_total_nav_usd": _from_cents(post_total_nav_cents),
            "equity_conservation_delta_usd": _from_cents(conservation_delta_cents),
            "pre_total_effective_collateral_usd": _from_cents(pre_total_eff_cents),
            "post_total_effective_collateral_usd": _from_cents(post_total_eff_cents),
            "target_margin_util": float(target_margin_util),
            "max_margin_util": float(max_margin_util),
            "min_transfer_usd": _from_cents(min_transfer_cents),
            "max_single_transfer_usd": _from_cents(max_single_cents),
            "max_daily_transfer_usd": _from_cents(max_daily_cents),
            "daily_cap_used_usd": _from_cents(already_used_daily_cents + total_gross_cents),
            "daily_cap_remaining_usd": _from_cents(remaining_daily_cents),
        },
        "warnings": warnings,
    }
