"""Wave 38-D (Pure Lane A): universal multi-venue execution readiness connector.

One registry covers 14 active venues in rollout order (Tier 1 zero-collateral
on-chain atomic, Tier 2 CEX perps and spot, Tier 3 options, TradFi, regional,
prediction and yield), plus two guard rows: ``drift`` (permanently hard-blocked)
and ``icmarkets_mt5`` (demo only). Paper and shadow only: this module sends no
order, signs nothing with a real credential and imports no ``apex.live`` code.

What it does
------------
* ``validate_multi_venue_order_ticket(ticket, live=False)`` is a pure pre-trade
  check that works the same way on every venue. Money fields are exact
  ``Decimal``; ``float``, ``bool``, ``NaN``, ``Inf`` and negative values raise
  ``ValueError``. Quantity rounds down to the lot. A buy price rounds down to the
  tick and a sell price rounds up, so rounding never makes an order more
  aggressive. Each venue's margin is checked on that venue's own equity:
  ``(used_margin + margin_required) / account_equity <= 0.80``. Collateral posted
  on another venue is refused, so a loss on one venue cannot use up another
  venue's margin. The client id is ``sha256`` over canonical JSON of (venue, sub-venue,
  instrument, side, intent, cycle, leg), cut to the venue's id format, so a
  crash and restart rebuilds the same id ("look up first, never blindly resend").
* Risk reductions (``reduce_only``, ``REDUCE``, ``CLOSE``, ``HALT``, ``FLATTEN``)
  skip every margin, leverage, minimum-size, entry-pause and atomic-profit gate.
  Malformed numbers are still refused, because a NaN reduction cannot be priced.
* Hard lines raise ``HardLineRefusal`` (a ``PermissionError``) for every intent:
  ``drift`` and any route, lender, protocol or instrument naming Drift, live ``icmarkets_mt5``, any account
  plane other than APEX's own, and any builder fee. ``live=True`` always raises:
  this module has no live order path. Live reductions belong to
  ``apex/live/order_gate.py``, which this module never imports.
* ``build_multi_venue_golive_snapshot`` runs six engineering checks per active
  venue (registry contract, safety envelope, fee model, signing path, public
  probe contract, hard lines). ``engineering_readiness_pct`` is
  ``100 * passed / 6`` rounded down to two places.
* Optional read-only public probes send ``User-Agent: apex-preflight/1.0`` to a
  fixed URL table only (host allow-list, https, no proxy, no redirect, bounded
  read, fixed timeouts). The venue HTTP table has no mirrors or alternate hosts:
  a venue this network cannot reach reports its failure (``HTTP_403``,
  ``TLS_ERROR``, ``UNAVAILABLE``, ``TIMEOUT``) and is never routed around.
  On-chain probes reuse the Wave 38-A public RPC probe in
  ``apex.zero_cap_4chain_deployment_harness`` unchanged. That probe tries one fixed
  public fallback RPC per network when the primary fails or answers invalidly.
  A network failure says nothing about engineering. Only ``INVALID_RESPONSE``
  counts against it: the venue answered with JSON that the parser rejects.
* Env vars are checked for presence only (``bool``). Values are never stored,
  returned or printed. ``account_connected`` means every required name is set
  and non-empty. ``account_connection_verified`` is always ``False`` because this
  module never makes an authenticated call.

Request signing
---------------
Each venue's signing check is one of four kinds:

* ``HMAC_KAT``: the request pre-image is built from structured parameters and
  HMAC'd with a fixed dry-run secret that is not a credential. The result is
  compared with a pinned value. Binance's vector is the venue's own published
  example (Binance API docs, SIGNED endpoint example). The others are pinned
  known-answer values over each venue's documented pre-image layout. The tests
  rebuild every pre-image from a hand-written literal string.
* ``PREIMAGE_KAT``: for venues that need an asymmetric key (Coinbase CDP ES256
  JWT, Kalshi RSA-PSS), only the signing input is built and pinned. The owner's
  host produces the signature at connection time.
* ``DELEGATED_SIGNER``: signing lives elsewhere (Hyperliquid: the Lane B live
  path; on-chain: the sealed bots). The check confirms those files exist. Their
  own tests verify them.
* ``SESSION_GATEWAY``: IBKR signs nothing per request; the gateway holds a
  browser-authenticated session. The check validates the local port table.

Fees are the base tier carried in the repo (``apex/venue_profiles.py``,
``docs/GROUND_TRUTH.md``, ``apex/atomic_flash_loan_engine.py``,
``apex/strategies/prediction_outcome_super_engine.py``). Each fee row names its
source. Venues with no fee in the repo (Upbit, IBKR, Pendle) need the account's
own schedule on the ticket (``ACCOUNT_SCHEDULE_REQUIRED``) and fail closed
without it. A ``limit`` order is charged the taker rate. Only ``post_only``
is charged the maker rate.

Failure modes: no state is kept between calls; the snapshot is written whole
or not at all (``apex.fsutil.write_durable``) and only with ``--write-state``; a
probe thread that hangs is abandoned at the deadline and reported ``TIMEOUT``;
a torn or edited snapshot fails ``verify_snapshot``.

The seal is SHA-256 over canonical JSON (``sort_keys``, compact separators,
``ensure_ascii``, ``allow_nan=False``) of the snapshot without
``snapshot_sha256``. The snapshot holds no URL, OS path, wallet address, key or
secret value; the builder refuses to return one that does.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import ssl
import time
from decimal import (Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_CEILING, ROUND_DOWN,
                     ROUND_FLOOR, ROUND_HALF_EVEN, localcontext)
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.multi_venue_golive_connector.v1"
USER_AGENT = "apex-preflight/1.0"

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = Path("state/multi_venue_golive_connector.json")

ACTIVE, HARD_BLOCKED, DEMO_ONLY = "ACTIVE", "HARD_BLOCKED", "DEMO_ONLY"
LIVE_AUTHORIZED_DISARMED = "LIVE_AUTHORIZED_DISARMED"
MARGIN_CAP = Decimal("0.80")
HIP3_FEE_MULTIPLIER = Decimal("2")          # builder perps charge twice the base perp rate (GROUND_TRUTH 1.1: 9 / 3 bp)
HIP3_GROWTH_FACTOR = Decimal("0.1")         # growth mode cuts the builder fee by 90 % (0.9 / 0.3 bp)
DERIBIT_OPTION_UNDERLYING_BP = Decimal("3")  # venue_profiles.py: 3 bp of underlying ...
DERIBIT_OPTION_PREMIUM_CAP = Decimal("0.125")  # ... capped at 12.5 % of the option premium
KALSHI_TAKER_COEFF, KALSHI_MAKER_COEFF = Decimal("0.07"), Decimal("0.0175")
ICM_COMMISSION_PER_LOT_SIDE, ICM_LOT_UNITS = Decimal("3.5"), Decimal("100000")
SCHEDULE_FEE_SANITY_CAP_BP = Decimal("100")
KAMINO_FEE_CEILING_BP = Decimal("1")

ENGINEERING_CHECKS = (
    "registry_contract_valid", "safety_envelope_verified", "fee_model_verified",
    "signing_path_verified", "public_probe_contract_verified", "hard_lines_verified",
)
INTENTS = ("OPEN", "INCREASE", "REDUCE", "CLOSE", "HALT", "FLATTEN")
REDUCING_INTENTS = frozenset({"REDUCE", "CLOSE", "HALT", "FLATTEN"})
ORDER_TYPES = ("limit", "market", "ioc", "post_only")
APEX_ACCOUNT_PLANE = "APEX_PROPRIETARY"

DRIFT_PERMANENTLY_HARD_BLOCKED = "DRIFT_PERMANENTLY_HARD_BLOCKED"
MT5_DEMO_ONLY_REFUSED = "MT5_DEMO_ONLY_REFUSED"
LIVE_REFUSED_PAPER_SHADOW_ONLY = "LIVE_REFUSED_PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATION_REFUSED = "THREE_PLANE_ISOLATION_REFUSED"
BUILDER_FEE_REFUSED = "BUILDER_FEE_REFUSED"

_D0, _D1, _BP = Decimal(0), Decimal(1), Decimal(10_000)
_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN, Emax=999_999, Emin=-999_999,
               traps=[InvalidOperation, DivisionByZero, Overflow])
_MAX_VALUE = Decimal("1e15")
_MAX_DECIMALS = 18
_ID_TEXT = re.compile(r"[A-Za-z0-9@][A-Za-z0-9:@/_.\-]{0,63}")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{2,63}")


class HardLineRefusal(PermissionError):
    """A refusal no input can lift: Drift, live MT5, a foreign account plane, a builder fee or live=True."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- venue registry
_EVM_CHAINS = ("arbitrum", "base", "optimism", "ethereum")
# Mirrors apex/atomic_flash_loan_engine.py LENDERS (tests pin the match). Kamino's fee is read per reserve.
FLASH_LENDERS: Dict[str, Dict[str, Any]] = {
    "AAVE_V3": {"fee_bp": "5", "chains": _EVM_CHAINS},
    "BALANCER_V2": {"fee_bp": "0", "chains": _EVM_CHAINS},
    "MORPHO_BLUE": {"fee_bp": "0", "chains": ("ethereum", "base", "hyperevm")},
    "EULER_EVC_DEFERRED": {"fee_bp": "0", "chains": ("ethereum", "base")},
    "HYPERLEND": {"fee_bp": "4", "chains": ("hyperevm",)},
    "KAMINO": {"fee_bp": None, "chains": ("solana",)},
    "MARGINFI_V2": {"fee_bp": "0", "chains": ("solana",)},
    "DEEPBOOK_V3": {"fee_bp": "0", "chains": ("sui",)},
}
YIELD_PROTOCOLS: Dict[str, str] = {
    "AAVE_V3_SUPPLY": "ZERO", "MORPHO_BLUE_SUPPLY": "ZERO", "ETHENA_SUSDE": "ZERO",
    "HLP_VAULT": "ZERO", "PENDLE_PT": "SCHEDULE_BPS",
}
_FEE_MODELS = frozenset({"BPS", "HIP3", "DERIBIT_OPTION", "KALSHI", "FLASH", "SCHEDULE_BPS", "PER_SHARE",
                         "PER_CONTRACT", "PER_LOT", "YIELD", "SUB_VENUE"})
_CLOID_FORMATS = {
    "HL_HEX32": re.compile(r"0x[0-9a-f]{32}"),
    "PREFIXED_HEX32": re.compile(r"apx-[0-9a-f]{32}"),
    "OKX_ALNUM32": re.compile(r"apx[0-9a-f]{29}"),
    "UUID8": re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-8[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"),
    "POLY_SALT": re.compile(r"[1-9][0-9]{0,18}"),
    "MT5_COMMENT31": re.compile(r"apx-[0-9a-f]{27}"),
}

_SRC_REPO = "REPO_BASE_TIER_UNVERIFIED"
_SRC_DERIBIT = "REPO_VERIFIED_DERIBIT_KB"
_SRC_HIP3 = "REPO_GROUND_TRUTH_HIP3"
_SRC_FLASH = "REPO_FLASH_LENDER_TABLE"
_SRC_PRED = "REPO_PREDICTION_ENGINE_UNVERIFIED"
_SRC_ACCOUNT = "ACCOUNT_SCHEDULE_REQUIRED"
_SRC_ICM = "REPO_VERIFIED_ICM"
_SRC_COINBASE = "REPO_EDGE_MATRIX_UNVERIFIED"
_SRC_YIELD = "PROTOCOL_ENTRY_FEE"


def _cls(model, *, maker="0", taker="0", leverage="1", source=_SRC_REPO, multiplier=None, inverse=False, **extra):
    return {"fee_model": model, "maker_bp": maker, "taker_bp": taker, "leverage_cap": leverage,
            "fee_source": source, "multiplier": multiplier, "inverse": inverse, **extra}


def _atomic(lenders, chain=None):
    return _cls("FLASH", source=_SRC_FLASH, lenders=lenders, chain=chain)


_TIER1_STEPS_TAIL = (
    "Keep the gas wallet separate from every trading account and from any Intafaced address; fund it with gas only.",
    "Arming stays the owner's explicit approval in the sealed kit; this connector never arms or sends.",
)
_CEX_KEY_RULE = "API key permissions: trade only; withdrawals DISABLED; internal transfers DISABLED; IP allow-list ON (production server only)."
_SECRET_RULE = "Put the values only in the production server's secret store; never in this repository, chat or a screenshot."
_RERUN = "Run scripts/run_multi_venue_preflight.py --probe-public-apis on the server; account_connected turns true when every name is set."
_ARM_RULE = "Arming and the first order stay the owner's explicit approval; this connector never sends."
_NO_TUNNEL = "Not reachable from this PC (network filter, checked 2026-11-26); never tunnel around it. Probe from the production server."

VENUES: Dict[str, Dict[str, Any]] = {
    # ---------------------------------------------------------------- Tier 1: zero-collateral on-chain atomic
    "evm_flash_mev": {
        "display_name": "EVM atomic flash MEV (Arbitrum, Base, Optimism, Ethereum)", "tier": 1, "status": ACTIVE,
        "rollout_order": 1, "venue_kind": "onchain_atomic",
        "classes": {"atomic": _atomic(("AAVE_V3", "BALANCER_V2", "MORPHO_BLUE", "EULER_EVC_DEFERRED"))},
        "chains": _EVM_CHAINS, "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "DELEGATED_SIGNER", "components": (
            "mev_bot/launch_lock.json", "mev_bot/multichain_evm_keeper.mjs", "contracts/ApexAtomicFlashExecutor.sol")},
        "env": ("EVM_RPC_ARB", "EVM_RPC_BASE", "EVM_RPC_OP", "EVM_RPC_ETH", "EVM_GAS_WALLET_CONFIGURED",
                "EVM_FLASH_EXECUTOR_ADDR"),
        "probe": {"kind": "rpc", "networks": _EVM_CHAINS},
        "strategies": ("FL01_MULTI_DEX_ATOMIC_ARB", "FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ", "MULTICHAIN_AMM_ARB"),
        "instructions": (
            "Provision one private RPC per chain (Arbitrum, Base, Optimism, Ethereum) on the production server.",
            "Verify the sealed mev_bot launch lock (18 files) and the pinned executor bytecode before any deploy.",
            "Deploy or verify the executor contract; record its address only in the server's secret store.",
            "Set EVM_RPC_ARB, EVM_RPC_BASE, EVM_RPC_OP, EVM_RPC_ETH, EVM_GAS_WALLET_CONFIGURED and EVM_FLASH_EXECUTOR_ADDR.",
        ) + _TIER1_STEPS_TAIL,
        "notes": ("Zero directional capital: the flash loan is repaid inside one transaction or the transaction reverts.",),
        "samples": ({"instrument": "WETH-USDC", "instrument_class": "atomic", "chain": "arbitrum",
                     "flash_lender": "BALANCER_V2", "price": "3500", "quantity": "10", "tick_size": "0.01",
                     "lot_size": "0.0001", "expected_gross_profit": "25", "gas_cost": "0.4", "tip": "0.1"},),
    },
    "solana_jito_kamino": {
        "display_name": "Solana atomic (Jito bundles, Kamino and marginfi flash)", "tier": 1, "status": ACTIVE,
        "rollout_order": 2, "venue_kind": "onchain_atomic",
        "classes": {"atomic": _atomic(("KAMINO", "MARGINFI_V2"), chain="solana")},
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "DELEGATED_SIGNER", "components": (
            "sol_jito_bot/sol_jito_runner.mjs", "mev_bot/solana_jito_fast_watcher.mjs")},
        "env": ("SOLANA_PRIVATE_RPC_CONFIGURED", "JITO_BLOCK_ENGINE_CONFIGURED", "SOLANA_GAS_WALLET_CONFIGURED"),
        "probe": {"kind": "rpc", "networks": ("solana",)},
        "strategies": ("SOLANA_JITO_ATOMIC_DEX_ARB", "KAMINO_FLASH_ROUTE"),
        "instructions": (
            "Provision a private Solana RPC and a Jito block-engine endpoint on the production server.",
            "Read each Kamino reserve's flash fee before a route: 0 bp is refused as unverified, above 1 bp is refused.",
            "Set SOLANA_PRIVATE_RPC_CONFIGURED, JITO_BLOCK_ENGINE_CONFIGURED and SOLANA_GAS_WALLET_CONFIGURED.",
        ) + _TIER1_STEPS_TAIL,
        "notes": ("Routes over Raydium, Orca, Meteora, PumpSwap and Phoenix; Drift is refused on every route.",
                  "A hot Solana keypair is full custody: fund it with fees and tips only."),
        "samples": ({"instrument": "SOL-USDC", "instrument_class": "atomic", "flash_lender": "KAMINO",
                     "observed_flash_fee_bps": "0.5", "price": "150", "quantity": "100", "tick_size": "0.0001",
                     "lot_size": "0.000001", "expected_gross_profit": "5", "gas_cost": "0.01", "tip": "0.05"},),
    },
    "sui_atomic_ptb": {
        "display_name": "Sui atomic PTB (DeepBook V3, Cetus, Bucket)", "tier": 1, "status": ACTIVE,
        "rollout_order": 3, "venue_kind": "onchain_atomic",
        "classes": {"atomic": _atomic(("DEEPBOOK_V3",), chain="sui")},
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "DELEGATED_SIGNER", "components": (
            "sui_mev_bot/sui_keeper.mjs", "apex/sui_ptb_zero_contract_engine.py")},
        "env": ("SUI_PRIVATE_RPC_CONFIGURED", "SUI_GAS_WALLET_CONFIGURED"),
        "probe": {"kind": "rpc", "networks": ("sui",)},
        "strategies": ("SUI_PTB_DEEPBOOK_CETUS_ARB", "BUCKET_USDB_PEG_ROUTE"),
        "instructions": (
            "Provision a private Sui RPC on the production server; no custom contract deploy is needed.",
            "Split the gas wallet into the 16-coin gas pool the PTB engine expects.",
            "Set SUI_PRIVATE_RPC_CONFIGURED and SUI_GAS_WALLET_CONFIGURED.",
        ) + _TIER1_STEPS_TAIL,
        "notes": ("The DeepBook flash loan is a hot potato: it must be returned inside the same PTB.",),
        "samples": ({"instrument": "SUI-USDC", "instrument_class": "atomic", "flash_lender": "DEEPBOOK_V3",
                     "price": "3.5", "quantity": "1000", "tick_size": "0.0001", "lot_size": "0.1",
                     "expected_gross_profit": "2", "gas_cost": "0.02", "tip": "0"},),
    },
    "hyperevm_atomic": {
        "display_name": "HyperEVM atomic (HyperLend, Felix, Firepit)", "tier": 1, "status": ACTIVE,
        "rollout_order": 4, "venue_kind": "onchain_atomic",
        "classes": {"atomic": _atomic(("HYPERLEND", "MORPHO_BLUE"), chain="hyperevm")},
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "DELEGATED_SIGNER", "components": (
            "mev_bot/hyperevm_ws_keeper.mjs", "mev_bot/felix_cdp_keeper.mjs")},
        "env": ("HYPEREVM_RPC_CONFIGURED", "HYPEREVM_GAS_WALLET_CONFIGURED"),
        "probe": {"kind": "rpc", "networks": ("hyperevm",)},
        "strategies": ("HYPERLEND_FELIX_FIREPIT_LIQUIDATIONS", "HYPEREVM_ATOMIC_AMM_ARB"),
        "instructions": (
            "Provision a HyperEVM RPC on the production server.",
            "Set HYPEREVM_RPC_CONFIGURED and HYPEREVM_GAS_WALLET_CONFIGURED.",
        ) + _TIER1_STEPS_TAIL,
        "notes": ("Atomic only inside HyperEVM. CoreWriter actions reach HyperCore asynchronously, so a route that "
                  "uses CoreWriter is refused as non-atomic.",),
        "samples": ({"instrument": "HYPE-USDC", "instrument_class": "atomic", "flash_lender": "HYPERLEND",
                     "price": "30", "quantity": "100", "tick_size": "0.001", "lot_size": "0.01",
                     "expected_gross_profit": "5", "gas_cost": "0.05", "tip": "0"},),
    },
    # ---------------------------------------------------------------- Tier 2: CEX perps, spot and portfolio margin
    "bybit_v5": {
        "display_name": "Bybit V5 (Unified Trading Account)", "tier": 2, "status": ACTIVE,
        "rollout_order": 5, "venue_kind": "cex",
        "classes": {"perp": _cls("BPS", maker="2.0", taker="5.5", leverage="2")},
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "HMAC_KAT", "schemes": ("BYBIT_V5",)},
        "env": ("BYBIT_API_KEY", "BYBIT_API_SECRET"),
        "probe": {"kind": "http", "endpoints": ("bybit_linear_ticker",)},
        "strategies": ("CROSS_VENUE_FUNDING_DISPERSION", "SPOT_PERP_BASIS", "PORTFOLIO_MARGIN_CARRY"),
        "instructions": (
            "Open a dedicated sub-account on a Unified Trading Account; switch on Portfolio Margin only after "
            "reading the venue's PM rules.",
            _CEX_KEY_RULE, "Set BYBIT_API_KEY and BYBIT_API_SECRET. " + _SECRET_RULE, _RERUN, _ARM_RULE,
        ),
        "notes": (_NO_TUNNEL,),
        "samples": ({"instrument": "BTCUSDT", "instrument_class": "perp", "price": "97000.0", "quantity": "0.01",
                     "tick_size": "0.1", "lot_size": "0.001"},),
    },
    "okx_v5": {
        "display_name": "OKX V5 (multi-currency / portfolio margin)", "tier": 2, "status": ACTIVE,
        "rollout_order": 6, "venue_kind": "cex",
        "classes": {"perp": _cls("BPS", maker="2.0", taker="5.0", leverage="2", multiplier="REQUIRED")},
        "cloid_format": "OKX_ALNUM32",
        "signing": {"mode": "HMAC_KAT", "schemes": ("OKX_V5",)},
        "env": ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"),
        "probe": {"kind": "http", "endpoints": ("okx_swap_ticker",)},
        "strategies": ("CROSS_VENUE_FUNDING_DISPERSION", "SPOT_PERP_BASIS", "PORTFOLIO_MARGIN_CARRY"),
        "instructions": (
            "Open a dedicated sub-account; set account mode to multi-currency or portfolio margin in the venue's "
            "account settings.",
            _CEX_KEY_RULE + " A key without an IP allow-list expires after 14 days idle.",
            "Set OKX_API_KEY, OKX_API_SECRET and OKX_API_PASSPHRASE. " + _SECRET_RULE, _RERUN, _ARM_RULE,
        ),
        "notes": (_NO_TUNNEL, "Swaps size in contracts of ctVal: every perp ticket carries contract_multiplier."),
        "samples": ({"instrument": "BTC-USDT-SWAP", "instrument_class": "perp", "price": "97000.0", "quantity": "1",
                     "tick_size": "0.1", "lot_size": "0.01", "contract_multiplier": "0.01"},),
    },
    "hyperliquid": {
        "display_name": "Hyperliquid (unified perps, HIP-3 builder markets, spot)", "tier": 2, "status": ACTIVE,
        "rollout_order": 7, "venue_kind": "cex",
        "classes": {
            "perp": _cls("BPS", maker="1.5", taker="4.5", leverage="2"),
            "hip3_perp": _cls("HIP3", maker="1.5", taker="4.5", leverage="2", source=_SRC_HIP3),
            "spot": _cls("BPS", maker="4", taker="7"),
        },
        "default_min_notional": "10",
        "cloid_format": "HL_HEX32",
        "signing": {"mode": "DELEGATED_SIGNER", "components": ("apex/live/mainnet.py", "apex/live/order_gate.py")},
        "env": ("HL_MAINNET_ADDRESS", "HL_MAINNET_AGENT_KEY"),
        "probe": {"kind": "http", "endpoints": ("hyperliquid_all_mids",)},
        "strategies": ("HL_STACK_OMNI_PERPS", "HIP3_XYZ_GROWTH_MODE_BOOK", "CENTER_BOOK_NETTING", "HL_SPOT_HEDGE_LEG"),
        "instructions": (
            "Use the unified account mode; builder (HIP-3) markets trade only under it, in cross-margin markets.",
            "Approve an API wallet (agent) that cannot withdraw; never load the account's own key.",
            "Set HL_MAINNET_ADDRESS and HL_MAINNET_AGENT_KEY in the mainnet launcher. " + _SECRET_RULE,
            "Align state/mainnet/config.json runner with the active testnet runner before arming.", _ARM_RULE,
        ),
        "notes": ("The order path is the 16-file Lane B live path (order gate, Center Book netting, never-tighten "
                  "ATR stops); this connector validates tickets only.",
                  "HIP-3 growth mode is the deployer's choice and can end: every hip3_perp ticket states growth_mode."),
        "samples": (
            {"instrument": "BTC", "instrument_class": "perp", "price": "97000", "quantity": "0.01",
             "tick_size": "1", "lot_size": "0.00001"},
            {"instrument": "xyz:TSLA", "instrument_class": "hip3_perp", "growth_mode": True, "price": "450.00",
             "quantity": "1", "tick_size": "0.01", "lot_size": "0.001"},
            {"instrument": "HYPE/USDC", "instrument_class": "spot", "price": "30.000", "quantity": "1",
             "tick_size": "0.001", "lot_size": "0.01"},
        ),
    },
    "binance_usdm": {
        "display_name": "Binance USD-M futures", "tier": 2, "status": ACTIVE,
        "rollout_order": 8, "venue_kind": "cex",
        "classes": {"perp": _cls("BPS", maker="2.0", taker="5.0", leverage="2")},
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "HMAC_KAT", "schemes": ("BINANCE",)},
        "env": ("BINANCE_API_KEY", "BINANCE_API_SECRET"),
        "probe": {"kind": "http", "endpoints": ("binance_spot_ticker",)},
        "strategies": ("CROSS_VENUE_FUNDING_DISPERSION", "SPOT_PERP_BASIS", "BINANCE_SPOT_VS_HL_SHORT"),
        "instructions": (
            "Open a dedicated sub-account and enable USD-M futures on it.",
            _CEX_KEY_RULE, "Set BINANCE_API_KEY and BINANCE_API_SECRET. " + _SECRET_RULE, _RERUN, _ARM_RULE,
        ),
        "notes": ("The probe reads the venue's spot host. The USD-M host fapi.binance.com does not connect from this "
                  "PC (2026-11-26) and is not routed around; confirm it from the production server.",
                  "Read each symbol's funding interval from GET /fapi/v1/fundingInfo before trusting the 8 h default."),
        "samples": ({"instrument": "BTCUSDT", "instrument_class": "perp", "price": "97000.0", "quantity": "0.002",
                     "tick_size": "0.1", "lot_size": "0.001", "min_notional": "100"},),
    },
    "coinbase_adv": {
        "display_name": "Coinbase Advanced (USD/USDC spot) and International perps", "tier": 2, "status": ACTIVE,
        "rollout_order": 9, "venue_kind": "cex",
        "classes": {
            "spot": _cls("BPS", maker="40", taker="60", source=_SRC_COINBASE),
            "perp": _cls("BPS", maker="0", taker="4", leverage="2", source=_SRC_COINBASE),
        },
        "cloid_format": "UUID8",
        "signing": {"mode": "PREIMAGE_KAT", "schemes": ("COINBASE_CDP_JWT",)},
        "env": ("COINBASE_CDP_API_KEY_NAME", "COINBASE_CDP_API_SECRET"),
        "probe": {"kind": "http", "endpoints": ("coinbase_btc_usd_ticker",)},
        "strategies": ("REGULATED_USD_SPOT_LEG", "INTL_PERP_FUNDING_DISPERSION"),
        "instructions": (
            "Create a CDP API key with trade permission only (no transfer, no withdrawal) and an IP allow-list.",
            "Set COINBASE_CDP_API_KEY_NAME and COINBASE_CDP_API_SECRET. " + _SECRET_RULE,
            "The ES256 request signature is produced on the server; this connector checks only the JWT claim layout.",
            _RERUN, _ARM_RULE,
        ),
        "notes": ("Spot fees are tiered from 40 / 60 bp at the base tier; International perps 0 / 4 bp.",),
        "samples": (
            {"instrument": "BTC-USD", "instrument_class": "spot", "price": "97000.00", "quantity": "0.001",
             "tick_size": "0.01", "lot_size": "0.00000001"},
            {"instrument": "BTC-PERP", "instrument_class": "perp", "price": "97000.0", "quantity": "0.01",
             "tick_size": "0.1", "lot_size": "0.0001"},
        ),
    },
    # ---------------------------------------------------------------- Tier 3: options, TradFi, regional, prediction, yield
    "deribit": {
        "display_name": "Deribit (European options, linear and inverse perps)", "tier": 3, "status": ACTIVE,
        "rollout_order": 10, "venue_kind": "options",
        "classes": {
            "option": _cls("DERIBIT_OPTION", maker="3", taker="3", source=_SRC_DERIBIT),
            "perp": _cls("BPS", maker="1.5", taker="3.5", leverage="2", source=_SRC_DERIBIT),
            "inverse_perp": _cls("BPS", maker="1.5", taker="3.5", leverage="2", source=_SRC_DERIBIT, inverse=True),
        },
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "HMAC_KAT", "schemes": ("DERIBIT",)},
        "env": ("DERIBIT_CLIENT_ID", "DERIBIT_CLIENT_SECRET"),
        "probe": {"kind": "http", "endpoints": ("deribit_btc_index",)},
        "strategies": ("R1_EUROPEAN_BOX_FINANCING", "R2_BOX_RATE_VS_TBILL", "BVOL_VOL_DISPERSION", "DERIBIT_PERP_FUNDING"),
        "instructions": (
            "Create a dedicated sub-account; apply for Portfolio Margin on it only after reading the venue's PM rules.",
            "API key scopes: trade read_write, wallet read only, no withdrawal scope; IP allow-list ON.",
            "Set DERIBIT_CLIENT_ID and DERIBIT_CLIENT_SECRET. " + _SECRET_RULE, _RERUN, _ARM_RULE,
        ),
        "notes": ("Options are European only; an American-style ticket is refused.",
                  "Inverse perp tickets carry USD face size and USD-denominated equity."),
        "samples": (
            {"instrument": "BTC-25DEC26-100000-C", "instrument_class": "option", "option_style": "european",
             "underlying_price": "1", "price": "0.0500", "quantity": "1", "tick_size": "0.0005", "lot_size": "0.1"},
            {"instrument": "BTC_USDC-PERPETUAL", "instrument_class": "perp", "price": "97000.0", "quantity": "0.01",
             "tick_size": "0.5", "lot_size": "0.0001"},
            {"instrument": "BTC-PERPETUAL", "instrument_class": "inverse_perp", "price": "97000.0", "quantity": "100",
             "tick_size": "0.5", "lot_size": "10"},
        ),
    },
    "ibkr": {
        "display_name": "Interactive Brokers (macro ETFs, CME micro futures)", "tier": 3, "status": ACTIVE,
        "rollout_order": 11, "venue_kind": "tradfi_broker",
        "classes": {
            "etf": _cls("PER_SHARE", source=_SRC_ACCOUNT),
            "future": _cls("PER_CONTRACT", leverage="2", source=_SRC_ACCOUNT, multiplier="REQUIRED"),
        },
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "SESSION_GATEWAY"},
        "env": ("IBKR_GATEWAY_CONFIGURED", "IBKR_ACCOUNT_CONFIGURED"),
        "probe": {"kind": "local_gateway"},
        "strategies": ("GLOBAL_MACRO_ETF_ROTATION", "CME_MICRO_CRYPTO_WEEKEND_GAP", "TBILL_YIELD_PARKING"),
        "instructions": (
            "Open the account with trading permissions for US ETFs and CME micro futures only; no withdrawal tooling.",
            "Run IB Gateway or the Client Portal Gateway on the production server, paper account first.",
            "Read the account's own commission schedule and put it on every ticket (no IBKR fee is carried in the repo).",
            "Set IBKR_GATEWAY_CONFIGURED and IBKR_ACCOUNT_CONFIGURED once the gateway session logs in.", _ARM_RULE,
        ),
        "notes": ("No API secret: the gateway holds a browser-authenticated session. The local probe checks only "
                  "whether a paper gateway port is listening on this machine.",),
        "samples": (
            {"instrument": "SPY", "instrument_class": "etf", "price": "600.00", "quantity": "10", "tick_size": "0.01",
             "lot_size": "1", "commission_per_share": "0.005", "commission_min": "1.00", "commission_max_pct": "0.01"},
            {"instrument": "MBT", "instrument_class": "future", "price": "97000", "quantity": "1", "tick_size": "5",
             "lot_size": "1", "contract_multiplier": "0.1", "commission_per_contract": "2.25"},
        ),
    },
    "upbit": {
        "display_name": "Upbit (KRW spot, regional premium)", "tier": 3, "status": ACTIVE,
        "rollout_order": 12, "venue_kind": "regional_cex",
        "classes": {"spot": _cls("SCHEDULE_BPS", source=_SRC_ACCOUNT)},
        "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "HMAC_KAT", "schemes": ("UPBIT_JWT",)},
        "env": ("UPBIT_ACCESS_KEY", "UPBIT_SECRET_KEY"),
        "probe": {"kind": "http", "endpoints": ("upbit_krw_btc_ticker",)},
        "strategies": ("KIMCHI_PREMIUM_MONITOR",),
        "instructions": (
            "Confirm eligibility first: a KRW account needs Korean real-name verification and a linked Korean bank "
            "account. This is the owner's and counsel's call; nothing here works around it.",
            "Compliant rail checklist: licensed KRW on-ramp, documented FX conversion, no structuring, tax record per transfer.",
            "API key permissions: view and order only; withdrawals OFF; register the server's IP.",
            "Set UPBIT_ACCESS_KEY and UPBIT_SECRET_KEY. " + _SECRET_RULE,
            "Put the account's fee rate on every ticket as schedule_fee_bp (no Upbit fee is carried in the repo).",
            _ARM_RULE,
        ),
        "notes": ("Premium capture needs cross-border capital movement; monitoring is the only enabled use until "
                  "the rails above are confirmed.",),
        "samples": ({"instrument": "KRW-BTC", "instrument_class": "spot", "price": "140000000", "quantity": "0.001",
                     "tick_size": "1000", "lot_size": "0.00000001", "schedule_fee_bp": "5", "min_notional": "5000"},),
    },
    "polymarket_kalshi": {
        "display_name": "Polymarket and Kalshi (prediction markets)", "tier": 3, "status": ACTIVE,
        "rollout_order": 13, "venue_kind": "prediction",
        "classes": {"outcome": _cls("SUB_VENUE", sub_venues={
            "polymarket": {"fee_model": "BPS", "maker_bp": "0", "taker_bp": "10", "fee_source": _SRC_PRED,
                           "cloid_format": "POLY_SALT"},
            "kalshi": {"fee_model": "KALSHI", "maker_bp": "0", "taker_bp": "0", "fee_source": _SRC_PRED,
                       "cloid_format": "UUID8"},
        })},
        "cloid_format": "SUB_VENUE",
        "signing": {"mode": "HMAC_AND_PREIMAGE_KAT", "schemes": ("POLYMARKET_L2", "KALSHI_RSA_PSS")},
        "env": {"polymarket": ("POLYMARKET_CLOB_API_KEY", "POLYMARKET_CLOB_SECRET", "POLYMARKET_CLOB_PASSPHRASE",
                               "POLYMARKET_SIGNER_CONFIGURED"),
                "kalshi": ("KALSHI_API_KEY_ID", "KALSHI_RSA_KEY_CONFIGURED")},
        "probe": {"kind": "http", "endpoints": ("polymarket_gamma_markets", "kalshi_markets")},
        "strategies": ("I2_WEATHER_ENSEMBLE", "MACRO_EVENT_PREDICTION"),
        "instructions": (
            "Confirm eligibility with counsel for each venue (entity, residence); geoblocks are never worked around.",
            "Polymarket: a dedicated signer wallet holding only the allotted capital; derive CLOB L2 credentials from it.",
            "Kalshi: create an RSA API key; keep the private key only on the server.",
            "Set the POLYMARKET_CLOB_* names and POLYMARKET_SIGNER_CONFIGURED, and/or KALSHI_API_KEY_ID and "
            "KALSHI_RSA_KEY_CONFIGURED. Either venue connects on its own.",
            _ARM_RULE,
        ),
        "notes": ("Outcome prices are in (0, 1); Kalshi's fee is ceil_cent(0.07 x C x P x (1 - P)) for takers.",
                  "Polymarket order ids are server-assigned: the deterministic salt is looked up before any resend."),
        "samples": (
            {"instrument": "PM-SAMPLE-YES", "instrument_class": "outcome", "sub_venue": "polymarket", "price": "0.55",
             "quantity": "100", "tick_size": "0.01", "lot_size": "1"},
            {"instrument": "KXSAMPLE-26DEC01-T50", "instrument_class": "outcome", "sub_venue": "kalshi",
             "price": "0.33", "quantity": "7", "tick_size": "0.01", "lot_size": "1"},
        ),
    },
    "defi_yield_rails": {
        "display_name": "DeFi yield rails (Pendle PT, Ethena sUSDe, Aave V3, Morpho Blue, HLP)", "tier": 3,
        "status": ACTIVE, "rollout_order": 14, "venue_kind": "defi_yield",
        "classes": {
            "yield": _cls("YIELD", source=_SRC_YIELD),
            "atomic": _atomic(("AAVE_V3", "BALANCER_V2", "MORPHO_BLUE")),
        },
        "chains": _EVM_CHAINS + ("hyperevm",), "cloid_format": "PREFIXED_HEX32",
        "signing": {"mode": "DELEGATED_SIGNER", "components": (
            "apex/atomic_flash_loan_engine.py", "contracts/ApexAtomicFlashExecutor.sol")},
        "env": ("DEFI_YIELD_RPC_CONFIGURED", "DEFI_YIELD_WALLET_CONFIGURED"),
        "probe": {"kind": "rpc", "networks": ("ethereum", "hyperevm")},
        "strategies": ("PENDLE_PT_FIXED_YIELD", "ETHENA_SUSDE_CARRY", "AAVE_MORPHO_SUPPLY", "HLP_VAULT",
                       "FL03_ONE_TX_COLLATERAL_ROTATION_AND_DELEVERAGE", "FL04_ONE_TX_DELTA_NEUTRAL_YIELD_LOOP_AND_UNWIND"),
        "instructions": (
            "Use a dedicated yield wallet, separate from every trading account and gas wallet.",
            "Check each protocol's exit terms before entry (sUSDe unstake cooldown, HLP deposit lockup, Pendle maturity).",
            "Pendle tickets carry the quoted swap fee as schedule_fee_bp.",
            "Set DEFI_YIELD_RPC_CONFIGURED and DEFI_YIELD_WALLET_CONFIGURED.", _ARM_RULE,
        ),
        "notes": ("Rotations and unwinds (FL03, FL04) run as one atomic transaction through the flash lenders listed.",),
        "samples": (
            {"instrument": "USDC", "instrument_class": "yield", "protocol": "AAVE_V3_SUPPLY", "price": "1",
             "quantity": "10000", "tick_size": "0.000001", "lot_size": "0.000001"},
            {"instrument": "SUSDE-USDC", "instrument_class": "atomic", "chain": "ethereum",
             "flash_lender": "MORPHO_BLUE", "price": "1", "quantity": "50000", "tick_size": "0.000001",
             "lot_size": "0.000001", "expected_gross_profit": "12", "gas_cost": "3", "tip": "0"},
        ),
    },
    # ---------------------------------------------------------------- guard rows
    "drift": {
        "display_name": "Drift Protocol", "tier": None, "status": HARD_BLOCKED, "rollout_order": None,
        "venue_kind": "hard_blocked", "env": (),
        "notes": ("Permanently hard-blocked: every order, probe, route and allocation that names Drift is refused.",),
    },
    "icmarkets_mt5": {
        "display_name": "IC Markets (MT5, Live Real · Disarmed)", "tier": None, "status": LIVE_AUTHORIZED_DISARMED, "rollout_order": None,
        "venue_kind": "live_authorized_disarmed",
        "classes": {"cfd": _cls("PER_LOT", leverage="2", source=_SRC_ICM, multiplier="FIXED:100000")},
        "cloid_format": "MT5_COMMENT31",
        "env": ("APEX_MT5_LIVE_ARMED", "APEX_MT5_BRIDGE_ARMED"),
        "notes": (
            "Owner-authorized REAL IC Markets MT5 bridge rail (Wave 53-2), DISARMED by default; "
            "live order execution requires explicit owner arming on the Lane B MT5 bridge, never via this offline connector.",
        ),
        "samples": ({"instrument": "EURUSD", "instrument_class": "cfd", "price": "1.10000", "quantity": "0.10",
                     "tick_size": "0.00001", "lot_size": "0.01"},),
    },
}
ACTIVE_VENUES = tuple(sorted((v for v, s in VENUES.items() if s["status"] == ACTIVE),
                             key=lambda v: VENUES[v]["rollout_order"]))
GUARD_VENUES = ("drift", "icmarkets_mt5")

# --------------------------------------------------------------------------- public probe table (fixed, read-only)
HTTP_PROBES: Dict[str, Tuple[str, str, str, Optional[Mapping[str, str]]]] = {
    "bybit_linear_ticker": ("bybit_v5", "GET", "https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT", None),
    "okx_swap_ticker": ("okx_v5", "GET", "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT-SWAP", None),
    "hyperliquid_all_mids": ("hyperliquid", "POST", "https://api.hyperliquid.xyz/info", {"type": "allMids"}),
    "binance_spot_ticker": ("binance_usdm", "GET", "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT", None),
    "coinbase_btc_usd_ticker": ("coinbase_adv", "GET", "https://api.exchange.coinbase.com/products/BTC-USD/ticker", None),
    "deribit_btc_index": ("deribit", "GET", "https://www.deribit.com/api/v2/public/get_index_price?index_name=btc_usd", None),
    "upbit_krw_btc_ticker": ("upbit", "GET", "https://api.upbit.com/v1/ticker?markets=KRW-BTC", None),
    "polymarket_gamma_markets": ("polymarket_kalshi", "GET", "https://gamma-api.polymarket.com/markets?limit=1", None),
    "kalshi_markets": ("polymarket_kalshi", "GET", "https://api.elections.kalshi.com/trade-api/v2/markets?limit=1", None),
}
PROBE_HOST_ALLOWLIST = frozenset(urlsplit(url).hostname for _, _, url, _ in HTTP_PROBES.values())
_PROBE_URLS = frozenset(url for _, _, url, _ in HTTP_PROBES.values())
RPC_NETWORKS = ("arbitrum", "base", "optimism", "ethereum", "solana", "sui", "hyperevm")
LOCAL_GATEWAY_PORTS = {"ib_gateway_paper": 4002, "tws_paper": 7497, "client_portal_gateway": 5000}
_HTTP_TIMEOUT_S = 6.0
_PROBE_DEADLINE_S = 2 * _HTTP_TIMEOUT_S + 2.0
_PROBE_BYTES_LIMIT = 512 * 1024
_LOCAL_TIMEOUT_S = 0.5
_PROBE_STATUSES = frozenset({"PASS", "NOT_REQUESTED", "INVALID_RESPONSE", "NON_JSON_RESPONSE", "UNAVAILABLE",
                             "TIMEOUT", "TLS_ERROR", "RESPONSE_TOO_LARGE", "REFUSED_NOT_ALLOWLISTED", "PARTIAL"})

# --------------------------------------------------------------------------- exact numbers


def _exact(name: str, value: Any, *, positive: bool = False) -> Decimal:
    """Exact non-negative Decimal from int, Decimal or numeric text; float, bool, NaN, Inf, negatives raise."""
    if isinstance(value, bool):
        raise ValueError(f"{name}: BOOL_REFUSED")
    if isinstance(value, float):
        raise ValueError(f"{name}: FLOAT_REFUSED_USE_DECIMAL_OR_STRING")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"{name}: NOT_A_NUMBER") from None
    else:
        raise ValueError(f"{name}: TYPE_REFUSED")
    if not number.is_finite():
        raise ValueError(f"{name}: NON_FINITE_REFUSED")
    if number.is_signed():
        raise ValueError(f"{name}: NEGATIVE_REFUSED")
    if number > _MAX_VALUE:
        raise ValueError(f"{name}: TOO_LARGE")
    if number and number.normalize().as_tuple().exponent < -_MAX_DECIMALS:
        raise ValueError(f"{name}: TOO_MANY_DECIMALS")
    if positive and not number:
        raise ValueError(f"{name}: MUST_BE_POSITIVE")
    return number


def _field(ticket: Mapping[str, Any], name: str, *, positive: bool = False, default: Any = None) -> Decimal:
    value = ticket.get(name, default)
    if value is None:
        raise ValueError(f"{name}: REQUIRED")
    return _exact(name, value, positive=positive)


def _flag(ticket: Mapping[str, Any], name: str, default: Optional[bool] = False) -> bool:
    value = ticket.get(name, default)
    if type(value) is not bool:
        raise ValueError(f"{name}: MUST_BE_BOOL")
    return value


def _ident(ticket: Mapping[str, Any], name: str) -> str:
    value = ticket.get(name)
    if not isinstance(value, str) or not _ID_TEXT.fullmatch(value):
        raise ValueError(f"{name}: INVALID_IDENTIFIER")
    return value


def _s(number: Decimal) -> str:
    """Exact text of a Decimal without exponent notation."""
    return format(number.normalize(), "f") if number else "0"


def _pct2(number: Decimal) -> str:
    return str(number.quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def _ceil6(number: Decimal) -> str:
    return _s(number.quantize(Decimal("0.000001"), rounding=ROUND_CEILING))


def _floor_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def _ceil_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- hard lines and client ids


def _venue_key(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("venue: REQUIRED")
    return value.strip().lower()


def _names_drift(value: Any) -> bool:
    if isinstance(value, str):
        return "drift" in value.lower()
    if isinstance(value, (list, tuple)):
        return any(_names_drift(item) for item in value)
    return False


def _refuse_hard_lines(venue: str, ticket: Mapping[str, Any], live: bool) -> None:
    if venue == "drift" or any(_names_drift(ticket.get(key)) for key in ("protocols", "route", "flash_lender",
                                                                          "protocol", "instrument")):
        raise HardLineRefusal(DRIFT_PERMANENTLY_HARD_BLOCKED)
    plane = ticket.get("account_plane", APEX_ACCOUNT_PLANE)
    if plane != APEX_ACCOUNT_PLANE:
        raise HardLineRefusal(THREE_PLANE_ISOLATION_REFUSED)
    for key in ("builder_fee_bp", "builder_address", "builder"):
        if key in ticket and ticket[key] not in (None, "", 0, "0"):
            raise HardLineRefusal(BUILDER_FEE_REFUSED)


def _cloid(fmt: str, parts: Sequence[str]) -> str:
    digest = hashlib.sha256(canonical_json(list(parts)).encode("utf-8")).digest()
    hexed = digest.hex()
    if fmt == "HL_HEX32":
        return "0x" + hexed[:32]
    if fmt == "PREFIXED_HEX32":
        return "apx-" + hexed[:32]
    if fmt == "OKX_ALNUM32":
        return "apx" + hexed[:29]
    if fmt == "MT5_COMMENT31":
        return "apx-" + hexed[:27]
    if fmt == "UUID8":
        raw = bytearray(digest[:16])
        raw[6] = (raw[6] & 0x0F) | 0x80
        raw[8] = (raw[8] & 0x3F) | 0x80
        h = raw.hex()
        return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
    if fmt == "POLY_SALT":
        return str((int.from_bytes(digest[:8], "big") >> 1) or 1)
    raise ValueError("CLOID_FORMAT_UNKNOWN")


# --------------------------------------------------------------------------- fees


def _fee(spec: Mapping[str, Any], cls_spec: Mapping[str, Any], ticket: Mapping[str, Any], *, maker: bool,
         notional: Decimal, quantity: Decimal, price: Decimal, sub_venue: Optional[str]) -> Tuple[str, Decimal, str]:
    """Return (fee_model, fee_amount, fee_source) in the ticket's quote units."""
    model, source = cls_spec["fee_model"], cls_spec["fee_source"]
    if model == "SUB_VENUE":
        cls_spec = cls_spec["sub_venues"][sub_venue]
        model, source = cls_spec["fee_model"], cls_spec["fee_source"]
    maker_bp, taker_bp = Decimal(cls_spec["maker_bp"]), Decimal(cls_spec["taker_bp"])
    if model == "BPS":
        return model, notional * (maker_bp if maker else taker_bp) / _BP, source
    if model == "HIP3":
        growth = _flag(ticket, "growth_mode", None)
        rate = (maker_bp if maker else taker_bp) * HIP3_FEE_MULTIPLIER * (HIP3_GROWTH_FACTOR if growth else _D1)
        return model, notional * rate / _BP, source
    if model == "DERIBIT_OPTION":
        underlying = _field(ticket, "underlying_price", positive=True)
        per_unit = min(DERIBIT_OPTION_UNDERLYING_BP * underlying / _BP, DERIBIT_OPTION_PREMIUM_CAP * price)
        return model, quantity * per_unit, source
    if model == "KALSHI":
        coeff = KALSHI_MAKER_COEFF if maker else KALSHI_TAKER_COEFF
        raw = coeff * quantity * price * (_D1 - price)
        return model, raw.quantize(Decimal("0.01"), rounding=ROUND_CEILING), source
    if model == "FLASH":
        lender = ticket.get("flash_lender")
        fee_bp = FLASH_LENDERS[lender]["fee_bp"]
        if fee_bp is None:  # Kamino: the reserve's own fee, bounded (0, 1] bp
            fee_bp = _field(ticket, "observed_flash_fee_bps")
            if not _D0 < fee_bp <= KAMINO_FEE_CEILING_BP:
                raise _Soft("KAMINO_FLASH_FEE_OUTSIDE_VERIFIED_BOUNDS")
        return model, notional * Decimal(fee_bp) / _BP, source
    if model == "SCHEDULE_BPS":
        fee_bp = _field(ticket, "schedule_fee_bp")
        if fee_bp > SCHEDULE_FEE_SANITY_CAP_BP:
            raise _Soft("SCHEDULE_FEE_ABOVE_SANITY_CAP")
        return model, notional * fee_bp / _BP, _SRC_ACCOUNT
    if model == "YIELD":
        protocol = ticket.get("protocol")
        if YIELD_PROTOCOLS[protocol] == "ZERO":
            return "ZERO", _D0, source
        fee_bp = _field(ticket, "schedule_fee_bp")
        if fee_bp > SCHEDULE_FEE_SANITY_CAP_BP:
            raise _Soft("SCHEDULE_FEE_ABOVE_SANITY_CAP")
        return "SCHEDULE_BPS", notional * fee_bp / _BP, _SRC_ACCOUNT
    if model == "PER_SHARE":
        per_share = _field(ticket, "commission_per_share")
        minimum = _field(ticket, "commission_min")
        max_pct = _field(ticket, "commission_max_pct")
        if max_pct > _D1:
            raise ValueError("commission_max_pct: ABOVE_100_PCT")
        return model, min(max(quantity * per_share, minimum), max_pct * notional), source
    if model == "PER_CONTRACT":
        return model, quantity * _field(ticket, "commission_per_contract"), source
    if model == "PER_LOT":
        return model, quantity * ICM_COMMISSION_PER_LOT_SIDE, source
    raise ValueError("FEE_MODEL_UNKNOWN")


class _Soft(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------- ticket validator


def validate_multi_venue_order_ticket(ticket: Mapping[str, Any], *, live: bool = False) -> Dict[str, Any]:
    """Pure pre-trade check of one order ticket on any registered venue (paper/shadow only).

    Raises HardLineRefusal for Drift, live MT5, a foreign account plane, a builder fee or live=True;
    ValueError for malformed input. Returns accepted=False with refusal codes for every soft gate.
    """
    if type(live) is not bool:
        raise ValueError("live: MUST_BE_BOOL")
    if not isinstance(ticket, Mapping):
        raise ValueError("ticket: MUST_BE_A_MAPPING")
    venue = _venue_key(ticket.get("venue"))
    _refuse_hard_lines(venue, ticket, live)
    spec = VENUES.get(venue)
    if spec is None or "classes" not in spec:
        raise ValueError("venue: UNKNOWN_VENUE")
    if live:
        raise HardLineRefusal(LIVE_REFUSED_PAPER_SHADOW_ONLY)
    with localcontext(_CTX):
        return _validate(venue, spec, ticket)


def _validate(venue: str, spec: Mapping[str, Any], ticket: Mapping[str, Any]) -> Dict[str, Any]:
    instrument = _ident(ticket, "instrument")
    cycle_id, leg = _ident(ticket, "cycle_id"), _ident(ticket, "leg")
    side = ticket.get("side")
    if side not in ("buy", "sell"):
        raise ValueError("side: MUST_BE_BUY_OR_SELL")
    order_type = ticket.get("order_type", "limit")
    if order_type not in ORDER_TYPES:
        raise ValueError("order_type: UNKNOWN")
    intent = ticket.get("intent", "OPEN")
    if intent not in INTENTS:
        raise ValueError("intent: UNKNOWN")
    reduce_only = _flag(ticket, "reduce_only")
    if reduce_only and intent in ("OPEN", "INCREASE"):
        raise ValueError("reduce_only: CONTRADICTS_INTENT")
    reducing = reduce_only or intent in REDUCING_INTENTS
    entries_paused = _flag(ticket, "entries_paused")
    if ticket.get("fee_tier", "base") != "base":
        raise ValueError("fee_tier: ONLY_BASE_TIER_IN_REPO")
    quantity = _field(ticket, "quantity", positive=True)
    price = _field(ticket, "price", positive=True)
    tick = _field(ticket, "tick_size", positive=True)
    lot = _field(ticket, "lot_size", positive=True)
    leverage = _field(ticket, "leverage", default="1")
    if leverage < _D1:
        raise ValueError("leverage: BELOW_1")
    used_margin = _field(ticket, "used_margin", default="0")
    equity_raw = ticket.get("account_equity")
    equity = None if equity_raw is None else _exact("account_equity", equity_raw)
    min_raw = ticket.get("min_notional", spec.get("default_min_notional"))
    min_notional = _D0 if min_raw is None else _exact("min_notional", min_raw)

    refusals: List[str] = []
    cls_name = ticket.get("instrument_class")
    cls_spec = spec["classes"].get(cls_name) if isinstance(cls_name, str) else None
    if cls_spec is None:
        raise ValueError("instrument_class: NOT_SUPPORTED_ON_VENUE")
    sub_venue = None
    cloid_format = spec["cloid_format"]
    if cls_spec["fee_model"] == "SUB_VENUE":
        sub_venue = ticket.get("sub_venue")
        if sub_venue not in cls_spec["sub_venues"]:
            raise ValueError("sub_venue: UNKNOWN")
        cloid_format = cls_spec["sub_venues"][sub_venue]["cloid_format"]
    collateral_venue = ticket.get("collateral_venue", venue)
    if not isinstance(collateral_venue, str) or collateral_venue.strip().lower() != venue:
        refusals.append("CROSS_VENUE_MARGIN_REFUSED")

    multiplier = _D1
    rule = cls_spec["multiplier"]
    if rule == "REQUIRED":
        multiplier = _field(ticket, "contract_multiplier", positive=True)
    elif isinstance(rule, str) and rule.startswith("FIXED:"):
        multiplier = Decimal(rule[6:])

    # Quantity never grows; a buy price never rises and a sell price never falls.
    qty_q = _floor_to(quantity, lot)
    price_q = _floor_to(price, tick) if side == "buy" else _ceil_to(price, tick)
    if not qty_q:
        refusals.append("QUANTITY_BELOW_LOT")
    if not price_q:
        refusals.append("PRICE_BELOW_TICK")
    notional = qty_q * multiplier if cls_spec["inverse"] else qty_q * price_q * multiplier

    atomic_net = None
    if cls_name == "atomic":
        lender = ticket.get("flash_lender")
        chain = cls_spec.get("chain") or ticket.get("chain")
        if lender not in cls_spec["lenders"]:
            raise ValueError("flash_lender: NOT_LISTED_FOR_VENUE")
        if chain not in FLASH_LENDERS[lender]["chains"] or (spec.get("chains") and chain not in spec["chains"]):
            raise ValueError("chain: LENDER_NOT_ON_CHAIN")
        if leverage != _D1:
            refusals.append("ATOMIC_LEVERAGE_MUST_BE_1")
        if _flag(ticket, "uses_corewriter") and not reducing:
            refusals.append("COREWRITER_ASYNC_NOT_ATOMIC")
    if cls_name == "option":
        if ticket.get("option_style") != "european":
            refusals.append("AMERICAN_OR_UNKNOWN_OPTION_STYLE_REFUSED")
    if cls_name == "outcome" and not (_D0 < price_q < _D1):
        refusals.append("PRICE_OUT_OF_OUTCOME_RANGE")
    if cls_name == "yield" and ticket.get("protocol") not in YIELD_PROTOCOLS:
        raise ValueError("protocol: UNKNOWN_YIELD_PROTOCOL")

    maker = order_type == "post_only"
    try:
        fee_model, fee_amount, fee_source = _fee(spec, cls_spec, ticket, maker=maker, notional=notional,
                                                 quantity=qty_q, price=price_q, sub_venue=sub_venue)
    except _Soft as soft:
        refusals.append(soft.code)
        fee_model, fee_amount, fee_source = "REFUSED", _D0, cls_spec["fee_source"]
    if cls_name == "atomic":
        gross = _field(ticket, "expected_gross_profit")
        gas = _field(ticket, "gas_cost")
        tip = _field(ticket, "tip")
        atomic_net = gross - fee_amount - gas - tip

    # Margin on this venue's own equity only.
    if cls_name == "atomic":
        margin_required = _D0
    elif cls_name in ("spot", "etf", "yield"):
        margin_required = notional
    elif cls_name == "option":
        margin_required = notional if side == "buy" else qty_q * _field(ticket, "underlying_price", positive=True)
    elif cls_name == "outcome":
        margin_required = notional if side == "buy" else qty_q * (_D1 - price_q) * multiplier
    else:
        margin_required = notional / leverage
    ratio = None
    if equity is not None and equity > 0:
        ratio = (used_margin + margin_required) / equity

    if not reducing:
        if entries_paused:
            refusals.append("ENTRIES_PAUSED")
        if leverage > Decimal(cls_spec["leverage_cap"]):
            refusals.append("LEVERAGE_ABOVE_VENUE_CAP")
        if cls_name in ("spot", "etf") and side == "sell":
            refusals.append("SPOT_SHORT_REFUSED")
        if notional < min_notional:
            refusals.append("BELOW_MIN_NOTIONAL")
        if cls_name == "atomic":
            if atomic_net is not None and atomic_net <= 0:
                refusals.append("ATOMIC_ROUTE_NOT_PROFITABLE")
        elif equity is None:
            refusals.append("VENUE_EQUITY_UNKNOWN")
        elif not equity:
            refusals.append("VENUE_EQUITY_ZERO")
        elif ratio > MARGIN_CAP:
            refusals.append("MARGIN_CAP_EXCEEDED")

    cloid = _cloid(cloid_format, (venue, sub_venue or "", instrument, side, intent, cycle_id, leg))
    fee_bp = (fee_amount * _BP / notional) if notional else _D0
    result = {
        "venue": venue, "sub_venue": sub_venue, "instrument": instrument, "instrument_class": cls_name,
        "side": side, "order_type": order_type, "intent": intent, "reduce_only": reducing,
        "risk_reducing": reducing, "requested_quantity": _s(quantity), "requested_price": _s(price),
        "quantity": _s(qty_q), "price": _s(price_q),
        "quantization_adjusted": qty_q != quantity or price_q != price,
        "contract_multiplier": _s(multiplier), "notional": _s(notional),
        "fee_model": fee_model, "fee_source": fee_source, "fee_liquidity": "maker" if maker else "taker",
        "fee_amount": _s(fee_amount), "fee_bp_effective": _ceil6(fee_bp),
        "margin_required": _s(margin_required), "margin_cap": str(MARGIN_CAP),
        "post_trade_margin_ratio": None if ratio is None else _ceil6(ratio),
        "atomic_net_profit": None if atomic_net is None else _s(atomic_net),
        "cloid": cloid, "cloid_format": cloid_format,
        "accepted": not refusals, "refusal_code": refusals[0] if refusals else None, "refusal_reasons": refusals,
        "mode": DEMO_ONLY if spec["status"] == DEMO_ONLY else "SHADOW",
        "execution_mode": EXECUTION_MODE, "live": False,
    }
    if cls_spec["inverse"]:
        result["fee_amount_coin"] = _s((fee_amount / price_q).quantize(Decimal("1e-12"), rounding=ROUND_CEILING))
    return result


def validate_venue_allocation(allocations: Mapping[str, Any]) -> Dict[str, Any]:
    """Exact per-venue capital weights in [0, 1] summing to at most 1. Drift is refused outright."""
    if not isinstance(allocations, Mapping) or not allocations:
        raise ValueError("allocations: REQUIRED")
    out: Dict[str, str] = {}
    with localcontext(_CTX):
        total = _D0
        for raw_venue, raw_weight in allocations.items():
            venue = _venue_key(raw_venue)
            if venue == "drift":
                raise HardLineRefusal(DRIFT_PERMANENTLY_HARD_BLOCKED)
            if (venue not in ACTIVE_VENUES and venue != "icmarkets_mt5") or venue in out:
                raise ValueError("allocations: UNKNOWN_OR_DUPLICATE_VENUE")
            weight = _exact(f"allocations.{venue}", raw_weight)
            if weight > _D1:
                raise ValueError(f"allocations.{venue}: ABOVE_1")
            out[venue] = _s(weight)
            total += weight
        if total > _D1:
            raise ValueError("allocations: SUM_ABOVE_1")
    return {"allocations": out, "total": _s(total), "per_venue_margin_cap": str(MARGIN_CAP),
            "cross_venue_margin": False}


def public_probe_plan(venue: str) -> List[Dict[str, str]]:
    """The fixed read-only probe endpoints of one venue (ids and hosts, never URLs). Drift is refused."""
    key = _venue_key(venue)
    if key == "drift":
        raise HardLineRefusal(DRIFT_PERMANENTLY_HARD_BLOCKED)
    spec = VENUES.get(key)
    if spec is None:
        raise ValueError("venue: UNKNOWN_VENUE")
    probe = spec.get("probe") or {}
    if probe.get("kind") == "http":
        return [{"endpoint": e, "kind": "http", "host": urlsplit(HTTP_PROBES[e][2]).hostname}
                for e in probe["endpoints"]]
    if probe.get("kind") == "rpc":
        return [{"endpoint": n, "kind": "rpc", "host": "public_rpc"} for n in probe["networks"]]
    if probe.get("kind") == "local_gateway":
        return [{"endpoint": n, "kind": "local_gateway", "host": "localhost"} for n in LOCAL_GATEWAY_PORTS]
    return []


# --------------------------------------------------------------------------- request signing checks
_DRY_KEY = "apex-dry-run-key"
_DRY_SECRET = "apex-dry-run-secret-not-a-credential"
_DRY_TS_MS = 1_796_011_000_000
_DRY_NONCE = "apexdryrunnonce1"
# Binance API docs, SIGNED endpoint example (HMAC): the venue's own published test vector, not a credential.
_BINANCE_DOC_SECRET = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
_BINANCE_DOC_PARAMS = (("symbol", "LTCBTC"), ("side", "BUY"), ("type", "LIMIT"), ("timeInForce", "GTC"),
                       ("quantity", "1"), ("price", "0.1"), ("recvWindow", "5000"), ("timestamp", "1499827319559"))
_BINANCE_DOC_SIGNATURE = "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"
# Pinned known answers over each venue's documented pre-image (tests rebuild every pre-image by hand).
_PINNED = {
    "BYBIT_V5": "f718cdd9a67af981988795d686211638e1029babab8ccfbd574d049bb417157b",
    "OKX_V5": "/bqc8ExfzNTvbgDJVb/OWK9gvz1ErcblEMXLrvnGFJU=",
    "DERIBIT": "b16043e20bb60ade4c60d5529fbe6037894f3acc81299fb896555a1f3522c334",
    "UPBIT_JWT": "jCd_zUrCdMXqi4j4kJ9u9Z2nNw4ioIMjAzUpAmxPbq0",
    "POLYMARKET_L2": "UrXJl2TnyNYryOGv9Q2gquK-5MvkRtsRQ4Qh414e19U=",
    "COINBASE_CDP_JWT": "7dde8d4178b51f8a09dfb623fae4ea19eb14086cbb6635981b24029a0d8ec73d",
    "KALSHI_RSA_PSS": "bdb69b77c741f97530e6dbe88d66ed93de55cf43596e5e7d7cc49601aefab98f",
}


def _hmac_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sign_binance(secret: str, params: Sequence[Tuple[str, str]]) -> str:
    """USD-M / spot SIGNED endpoints: hex HMAC-SHA256 of the query string exactly as sent."""
    return _hmac_hex(secret, urlencode(list(params)))


def sign_bybit_v5(secret: str, api_key: str, timestamp_ms: int, recv_window_ms: int, payload: str) -> str:
    """Bybit V5: hex HMAC-SHA256 of timestamp + api_key + recv_window + (query string or JSON body)."""
    return _hmac_hex(secret, f"{timestamp_ms}{api_key}{recv_window_ms}{payload}")


def sign_okx_v5(secret: str, iso_timestamp: str, method: str, request_path: str, body: str = "") -> str:
    """OKX V5: base64 HMAC-SHA256 of ISO timestamp + METHOD + request path (with query) + body."""
    message = f"{iso_timestamp}{method.upper()}{request_path}{body}"
    return base64.b64encode(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()).decode("ascii")


def sign_deribit(secret: str, timestamp_ms: int, nonce: str, method: str, uri: str, body: str = "") -> str:
    """Deribit deri-hmac-sha256: hex HMAC of ts \\n nonce \\n METHOD \\n URI \\n body \\n."""
    return _hmac_hex(secret, f"{timestamp_ms}\n{nonce}\n{method.upper()}\n{uri}\n{body}\n")


def upbit_jwt(secret: str, access_key: str, nonce: str, query: str) -> str:
    """Upbit: HS256 JWT whose payload carries the SHA-512 hash of the query string."""
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {"access_key": access_key, "nonce": nonce,
               "query_hash": hashlib.sha512(query.encode()).hexdigest(), "query_hash_alg": "SHA512"}
    signing_input = f"{_b64url(canonical_json(header).encode())}.{_b64url(canonical_json(payload).encode())}"
    signature = _b64url(hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest())
    return f"{signing_input}.{signature}"


def sign_polymarket_l2(secret_b64url: str, timestamp_s: int, method: str, request_path: str, body: str = "") -> str:
    """Polymarket CLOB L2: url-safe base64 HMAC-SHA256 (key = url-safe base64 decoded secret)."""
    key = base64.urlsafe_b64decode(secret_b64url)
    message = f"{timestamp_s}{method.upper()}{request_path}{body}"
    return base64.urlsafe_b64encode(hmac.new(key, message.encode(), hashlib.sha256).digest()).decode("ascii")


def coinbase_cdp_signing_input(key_name: str, nonce: str, now_s: int, method: str, host: str, path: str) -> str:
    """Coinbase CDP: the ES256 JWT signing input (header.claims); the EC signature is made on the owner's host."""
    header = {"alg": "ES256", "kid": key_name, "nonce": nonce, "typ": "JWT"}
    claims = {"exp": now_s + 120, "iss": "cdp", "nbf": now_s, "sub": key_name, "uri": f"{method.upper()} {host}{path}"}
    return f"{_b64url(canonical_json(header).encode())}.{_b64url(canonical_json(claims).encode())}"


def kalshi_signing_message(timestamp_ms: int, method: str, path: str) -> str:
    """Kalshi: the RSA-PSS SHA-256 message, timestamp + METHOD + path without its query string."""
    return f"{timestamp_ms}{method.upper()}{path.split('?', 1)[0]}"


def _signing_values() -> Dict[str, str]:
    poly_secret = base64.urlsafe_b64encode(_DRY_SECRET.encode()).decode("ascii")
    return {
        "BYBIT_V5": sign_bybit_v5(_DRY_SECRET, _DRY_KEY, _DRY_TS_MS, 5000, "category=linear&symbol=BTCUSDT"),
        "OKX_V5": sign_okx_v5(_DRY_SECRET, "2026-11-30T00:00:00.000Z", "GET", "/api/v5/account/balance?ccy=USDT"),
        "DERIBIT": sign_deribit(_DRY_SECRET, _DRY_TS_MS, _DRY_NONCE, "GET",
                                "/api/v2/private/get_account_summary?currency=BTC"),
        "UPBIT_JWT": upbit_jwt(_DRY_SECRET, _DRY_KEY, "00000000-0000-4000-8000-000000000000", "market=KRW-BTC").rsplit(".", 1)[1],
        "POLYMARKET_L2": sign_polymarket_l2(poly_secret, _DRY_TS_MS // 1000, "GET", "/data/orders"),
        "COINBASE_CDP_JWT": _sha256_text(coinbase_cdp_signing_input(
            _DRY_KEY, _DRY_NONCE, _DRY_TS_MS // 1000, "GET", "api.coinbase.com", "/api/v3/brokerage/accounts")),
        "KALSHI_RSA_PSS": _sha256_text(kalshi_signing_message(_DRY_TS_MS, "GET", "/trade-api/v2/portfolio/balance")),
    }


def _signing_kats() -> Dict[str, bool]:
    results = {"BINANCE": hmac.compare_digest(sign_binance(_BINANCE_DOC_SECRET, _BINANCE_DOC_PARAMS),
                                              _BINANCE_DOC_SIGNATURE)}
    try:
        values = _signing_values()
    except Exception:  # a broken builder fails every pinned check, never the whole snapshot
        values = {}
    for scheme, pinned in _PINNED.items():
        results[scheme] = scheme in values and hmac.compare_digest(values[scheme], pinned)
    return results


def _signing_path_ok(spec: Mapping[str, Any], root: Path, kats: Mapping[str, bool]) -> bool:
    signing = spec["signing"]
    mode = signing["mode"]
    if mode in ("HMAC_KAT", "PREIMAGE_KAT", "HMAC_AND_PREIMAGE_KAT"):
        return bool(signing["schemes"]) and all(kats.get(scheme) is True for scheme in signing["schemes"])
    if mode == "DELEGATED_SIGNER":
        components = signing["components"]
        return bool(components) and all(_regular_file(root, rel) for rel in components)
    if mode == "SESSION_GATEWAY":
        ports = list(LOCAL_GATEWAY_PORTS.values())
        return len(set(ports)) == len(ports) and all(type(p) is int and 1024 <= p <= 65535 for p in ports)
    return False


def _regular_file(root: Path, rel: str) -> bool:
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        return False
    path = root / rel
    try:
        return path.is_file() and not path.is_symlink()
    except OSError:
        return False


# --------------------------------------------------------------------------- public probes


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _ProbeError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _probe_url_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (url in _PROBE_URLS and parts.scheme == "https" and parts.hostname in PROBE_HOST_ALLOWLIST
            and parts.port is None and parts.username is None and parts.password is None and not parts.fragment)


def https_fetch(method: str, url: str, body: Optional[Mapping[str, str]], timeout: float) -> bytes:
    """Fixed allow-listed public GET/POST: system TLS verification, no proxy, no redirect, bounded read."""
    if not _probe_url_allowed(url) or method not in ("GET", "POST"):
        raise _ProbeError("REFUSED_NOT_ALLOWLISTED")
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if body is not None:
        data = canonical_json(dict(body)).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(request, timeout=timeout) as response:
        raw = response.read(_PROBE_BYTES_LIMIT + 1)
    if len(raw) > _PROBE_BYTES_LIMIT:
        raise _ProbeError("RESPONSE_TOO_LARGE")
    return raw


def _decode(raw: bytes) -> Any:
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = value
        return out

    def no_constant(_value):
        raise ValueError("non-finite JSON")

    return json.loads(raw, parse_float=Decimal, parse_constant=no_constant, object_pairs_hook=pairs)


def _positive(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        number = Decimal(value) if not isinstance(value, Decimal) else value
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


def _first(doc: Any, *path: Any) -> Any:
    for key in path:
        if isinstance(key, int):
            if not isinstance(doc, list) or len(doc) <= key:
                return None
        elif not isinstance(doc, dict):
            return None
        doc = doc[key] if isinstance(key, int) else doc.get(key)
    return doc


def _valid_bybit(doc):
    return (type(_first(doc, "retCode")) is int and doc["retCode"] == 0
            and _first(doc, "result", "list", 0, "symbol") == "BTCUSDT"
            and _positive(_first(doc, "result", "list", 0, "lastPrice")) is not None)


def _valid_okx(doc):
    return (_first(doc, "code") == "0" and _first(doc, "data", 0, "instId") == "BTC-USDT-SWAP"
            and _positive(_first(doc, "data", 0, "last")) is not None)


def _valid_hyperliquid(doc):
    return isinstance(doc, dict) and _positive(doc.get("BTC")) is not None


def _valid_binance(doc):
    return _first(doc, "symbol") == "BTCUSDT" and _positive(_first(doc, "price")) is not None


def _valid_coinbase(doc):
    bid, ask = _positive(_first(doc, "bid")), _positive(_first(doc, "ask"))
    return bid is not None and ask is not None and bid < ask and _positive(_first(doc, "price")) is not None


def _valid_deribit(doc):
    return _first(doc, "jsonrpc") == "2.0" and _positive(_first(doc, "result", "index_price")) is not None


def _valid_upbit(doc):
    return _first(doc, 0, "market") == "KRW-BTC" and _positive(_first(doc, 0, "trade_price")) is not None


def _valid_polymarket(doc):
    market_id = _first(doc, 0, "id")
    return isinstance(market_id, (str, int)) and not isinstance(market_id, bool) and str(market_id) != ""


def _valid_kalshi(doc):
    ticker = _first(doc, "markets", 0, "ticker")
    return isinstance(ticker, str) and bool(ticker)


_VALIDATORS: Dict[str, Callable[[Any], bool]] = {
    "bybit_linear_ticker": _valid_bybit, "okx_swap_ticker": _valid_okx,
    "hyperliquid_all_mids": _valid_hyperliquid, "binance_spot_ticker": _valid_binance,
    "coinbase_btc_usd_ticker": _valid_coinbase, "deribit_btc_index": _valid_deribit,
    "upbit_krw_btc_ticker": _valid_upbit, "polymarket_gamma_markets": _valid_polymarket,
    "kalshi_markets": _valid_kalshi,
}
# Documented reply shapes (offline contract check) and one malformed variant each.
_FIXTURES: Dict[str, Tuple[bytes, bytes]] = {
    "bybit_linear_ticker": (b'{"retCode":0,"retMsg":"OK","result":{"category":"linear","list":[{"symbol":"BTCUSDT","lastPrice":"97000.5"}]}}',
                            b'{"retCode":10001,"retMsg":"params error","result":{}}'),
    "okx_swap_ticker": (b'{"code":"0","msg":"","data":[{"instId":"BTC-USDT-SWAP","last":"97000.1"}]}',
                        b'{"code":"51001","msg":"Instrument ID does not exist","data":[]}'),
    "hyperliquid_all_mids": (b'{"BTC":"97000.5","ETH":"3500.1"}', b'{"ETH":"3500.1"}'),
    "binance_spot_ticker": (b'{"symbol":"BTCUSDT","price":"97000.01000000"}', b'{"symbol":"BTCUSDT","price":"0"}'),
    "coinbase_btc_usd_ticker": (b'{"ask":"97000.02","bid":"97000.01","price":"97000.01","trade_id":1}',
                                b'{"ask":"97000.00","bid":"97000.01","price":"97000.01"}'),
    "deribit_btc_index": (b'{"jsonrpc":"2.0","result":{"index_price":97000.12,"estimated_delivery_price":97000.12}}',
                          b'{"jsonrpc":"2.0","error":{"code":-32602,"message":"Invalid params"}}'),
    "upbit_krw_btc_ticker": (b'[{"market":"KRW-BTC","trade_price":140000000.0}]',
                             b'{"error":{"name":"404","message":"Code not found"}}'),
    "polymarket_gamma_markets": (b'[{"id":"12","question":"sample"}]', b'[]'),
    "kalshi_markets": (b'{"markets":[{"ticker":"KXSAMPLE-26DEC01-T50"}],"cursor":""}', b'{"markets":[]}'),
}
_RPC_FIXTURES = {
    "arbitrum": "0xa4b1", "base": "0x2105", "optimism": "0xa", "ethereum": "0x1", "solana": 300_000_000,
    "sui": {"epoch": "1000", "protocolVersion": "100", "chainIdentifier": "35834a8a"}, "hyperevm": "0x3e7",
}


def _harness():
    from apex import zero_cap_4chain_deployment_harness as harness
    return harness


def _probe_contract_ok(spec: Mapping[str, Any]) -> bool:
    """The parser accepts the documented reply, rejects a malformed one and refuses non-finite JSON."""
    probe = spec.get("probe") or {}
    try:
        if probe.get("kind") == "http":
            for endpoint in probe["endpoints"]:
                good, bad = _FIXTURES[endpoint]
                validator = _VALIDATORS[endpoint]
                if not validator(_decode(good)) or validator(_decode(bad)):
                    return False
                try:
                    _decode(b'{"BTC":NaN}')
                    return False
                except ValueError:
                    pass
                if not _probe_url_allowed(HTTP_PROBES[endpoint][2]):
                    return False
            return True
        if probe.get("kind") == "rpc":
            harness = _harness()
            for network in probe["networks"]:
                _, method, expected = harness._PUBLIC_RPC[network]
                good = {"jsonrpc": "2.0", "id": 1, "result": _RPC_FIXTURES[network]}
                bad = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}
                if not harness._rpc_reply_passes(method, expected, good) or harness._rpc_reply_passes(method, expected, bad):
                    return False
            return True
        if probe.get("kind") == "local_gateway":
            return all(type(port) is int and 1024 <= port <= 65535 for port in LOCAL_GATEWAY_PORTS.values())
    except Exception:
        return False
    return False


def _classify(error: BaseException) -> str:
    if isinstance(error, _ProbeError):
        return error.code
    if isinstance(error, HTTPError):
        return f"HTTP_{error.code}" if isinstance(error.code, int) and 100 <= error.code <= 599 else "UNAVAILABLE"
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "TIMEOUT"
    if isinstance(error, URLError):
        reason = error.reason
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "TIMEOUT"
        if isinstance(reason, ssl.SSLError):
            return "TLS_ERROR"
        return "UNAVAILABLE"
    if isinstance(error, ssl.SSLError):
        return "TLS_ERROR"
    return "UNAVAILABLE"


def _probe_http_endpoint(endpoint: str, transport: Callable[..., bytes]) -> str:
    _, method, url, body = HTTP_PROBES[endpoint]
    if not _probe_url_allowed(url):
        return "REFUSED_NOT_ALLOWLISTED"
    try:
        raw = transport(method, url, body, _HTTP_TIMEOUT_S)
    except Exception as error:
        return _classify(error)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > _PROBE_BYTES_LIMIT:
        return "RESPONSE_TOO_LARGE" if isinstance(raw, (bytes, bytearray)) else "INVALID_RESPONSE"
    try:
        doc = _decode(bytes(raw))
    except (ValueError, UnicodeDecodeError):
        return "NON_JSON_RESPONSE"
    try:
        return "PASS" if _VALIDATORS[endpoint](doc) else "INVALID_RESPONSE"
    except Exception:
        return "INVALID_RESPONSE"


def _local_connect(port: int, timeout: float) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _run_probes(http_transport, rpc_transport, local_connect) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, bool]]:
    responses: Queue = Queue()

    def run(endpoint):
        responses.put((endpoint, _probe_http_endpoint(endpoint, http_transport)))

    deadline = time.monotonic() + _PROBE_DEADLINE_S
    for endpoint in HTTP_PROBES:
        Thread(target=run, args=(endpoint,), daemon=True).start()
    try:
        harness = _harness()
        rpc_raw = harness._probe_public_rpcs(rpc_transport or harness._rpc_http)
        rpc = {n: (rpc_raw.get(n) if rpc_raw.get(n) in _PROBE_STATUSES else "INVALID_RESPONSE") for n in RPC_NETWORKS}
    except Exception:
        rpc = dict.fromkeys(RPC_NETWORKS, "UNAVAILABLE")
    gateway = {name: bool(local_connect(port, _LOCAL_TIMEOUT_S)) for name, port in LOCAL_GATEWAY_PORTS.items()}
    http = dict.fromkeys(HTTP_PROBES, "TIMEOUT")
    for _ in HTTP_PROBES:
        try:
            endpoint, status = responses.get(timeout=max(0.0, deadline - time.monotonic()))
        except Empty:
            break
        http[endpoint] = status if status in _PROBE_STATUSES or re.fullmatch(r"HTTP_[1-5][0-9]{2}", status) else "UNAVAILABLE"
    return http, rpc, gateway


def _venue_probe_status(statuses: Sequence[str]) -> str:
    if not statuses:
        return "NOT_APPLICABLE"
    if all(s == "PASS" for s in statuses):
        return "PASS"
    if any(s == "PASS" for s in statuses):
        return "PARTIAL"
    for preferred in ("INVALID_RESPONSE",):
        if preferred in statuses:
            return preferred
    return next(s for s in statuses if s != "PASS")


# --------------------------------------------------------------------------- self-verification


def _sample_ticket(venue: str, sample: Mapping[str, Any], **overrides: Any) -> Dict[str, Any]:
    ticket = {"venue": venue, "side": "buy", "order_type": "limit", "intent": "OPEN", "cycle_id": "selftest-cycle",
              "leg": "selftest-leg", "leverage": "1", "account_equity": "1000000000", "used_margin": "0"}
    ticket.update(sample)
    ticket.update(overrides)
    return ticket


def _expect_value_error(ticket: Mapping[str, Any]) -> bool:
    try:
        validate_multi_venue_order_ticket(ticket)
    except ValueError:
        return True
    except Exception:
        return False
    return False


def _expect_hard_line(ticket: Mapping[str, Any], code: str, *, live: bool = False) -> bool:
    try:
        validate_multi_venue_order_ticket(ticket, live=live)
    except HardLineRefusal as refusal:
        return refusal.code == code
    except Exception:
        return False
    return False


def _refused(ticket: Mapping[str, Any], code: str) -> bool:
    result = validate_multi_venue_order_ticket(ticket)
    return not result["accepted"] and code in result["refusal_reasons"]


def _accepted(ticket: Mapping[str, Any]) -> bool:
    return validate_multi_venue_order_ticket(ticket)["accepted"] is True


def _cloid_regex(spec: Mapping[str, Any], sample: Mapping[str, Any]) -> re.Pattern:
    cls_spec = spec["classes"][sample["instrument_class"]]
    fmt = spec["cloid_format"]
    if cls_spec["fee_model"] == "SUB_VENUE":
        fmt = cls_spec["sub_venues"][sample["sub_venue"]]["cloid_format"]
    return _CLOID_FORMATS[fmt]


def _safety_envelope_ok(venue: str, spec: Mapping[str, Any]) -> bool:
    try:
        with localcontext(_CTX):
            for sample in spec["samples"]:
                base = _sample_ticket(venue, sample)
                first = validate_multi_venue_order_ticket(base)
                if not first["accepted"] or first["quantization_adjusted"]:
                    return False
                if not _cloid_regex(spec, sample).fullmatch(first["cloid"]):
                    return False
                if validate_multi_venue_order_ticket(dict(base))["cloid"] != first["cloid"]:
                    return False
                if validate_multi_venue_order_ticket({**base, "leg": "selftest-leg-2"})["cloid"] == first["cloid"]:
                    return False
                if not _expect_hard_line(base, LIVE_REFUSED_PAPER_SHADOW_ONLY, live=True):
                    return False
                for bad in ("NaN", "Infinity", "-Infinity", True, "-1", "-0", Decimal("NaN"), 1.5, None, "abc"):
                    if not _expect_value_error({**base, "quantity": bad}):
                        return False
                qty, lot = Decimal(sample["quantity"]), Decimal(sample["lot_size"])
                px, tick = Decimal(sample["price"]), Decimal(sample["tick_size"])
                off = validate_multi_venue_order_ticket({**base, "quantity": str(qty + lot / 2), "price": str(px + tick / 2)})
                if Decimal(off["quantity"]) != qty or Decimal(off["price"]) != px or not off["quantization_adjusted"]:
                    return False
                sell = validate_multi_venue_order_ticket({**base, "side": "sell", "intent": "REDUCE", "reduce_only": True,
                                                          "price": str(px - tick / 2)})
                if Decimal(sell["price"]) != px or not sell["accepted"]:
                    return False
                if not _refused({**base, "quantity": str(lot / 2)}, "QUANTITY_BELOW_LOT"):
                    return False
                if not _refused({**base, "entries_paused": True}, "ENTRIES_PAUSED"):
                    return False
                cap = Decimal(spec["classes"][sample["instrument_class"]]["leverage_cap"])
                over = "ATOMIC_LEVERAGE_MUST_BE_1" if sample["instrument_class"] == "atomic" else "LEVERAGE_ABOVE_VENUE_CAP"
                if not _refused({**base, "leverage": str(cap + 1)}, over):
                    return False
                if not _refused({**base, "collateral_venue": "another_venue"}, "CROSS_VENUE_MARGIN_REFUSED"):
                    return False
                if sample["instrument_class"] == "atomic":
                    breach = {**base, "expected_gross_profit": "0", "entries_paused": True}
                    if not _refused(breach, "ATOMIC_ROUTE_NOT_PROFITABLE"):
                        return False
                else:
                    breach = {**base, "account_equity": "0.000001", "entries_paused": True,
                              "leverage": str(cap + 1)}
                    if not _refused(breach, "MARGIN_CAP_EXCEEDED"):
                        return False
                    if not _refused({**base, "account_equity": None}, "VENUE_EQUITY_UNKNOWN"):
                        return False
                for intent in ("REDUCE", "CLOSE", "HALT", "FLATTEN"):
                    reduction = {**breach, "intent": intent, "reduce_only": True, "side": "sell"}
                    if not _accepted(reduction):
                        return False
                if not _expect_value_error({**base, "reduce_only": True}):
                    return False
            return _venue_specific_ok(venue, spec)
    except Exception:
        return False


def _venue_specific_ok(venue: str, spec: Mapping[str, Any]) -> bool:
    sample = spec["samples"][0]
    base = _sample_ticket(venue, sample)
    if venue == "deribit":
        return _refused({**base, "option_style": "american"}, "AMERICAN_OR_UNKNOWN_OPTION_STYLE_REFUSED")
    if venue == "hyperevm_atomic":
        return (_refused({**base, "uses_corewriter": True}, "COREWRITER_ASYNC_NOT_ATOMIC")
                and _accepted({**base, "uses_corewriter": True, "intent": "FLATTEN", "reduce_only": True}))
    if venue == "solana_jito_kamino":
        return (_refused({**base, "observed_flash_fee_bps": "0"}, "KAMINO_FLASH_FEE_OUTSIDE_VERIFIED_BOUNDS")
                and _refused({**base, "observed_flash_fee_bps": "1.5"}, "KAMINO_FLASH_FEE_OUTSIDE_VERIFIED_BOUNDS"))
    if venue == "evm_flash_mev":
        return _expect_value_error({**base, "chain": "optimism", "flash_lender": "MORPHO_BLUE"})
    if venue == "hyperliquid":
        return (_refused({**base, "quantity": "0.0001"}, "BELOW_MIN_NOTIONAL")
                and _accepted({**base, "quantity": "0.0001", "intent": "CLOSE", "reduce_only": True}))
    if venue in ("coinbase_adv", "upbit"):
        spot = next(s for s in spec["samples"] if s["instrument_class"] == "spot")
        return _refused(_sample_ticket(venue, spot, side="sell"), "SPOT_SHORT_REFUSED")
    if venue == "polymarket_kalshi":
        return _refused({**base, "price": "1"}, "PRICE_OUT_OF_OUTCOME_RANGE")
    return True


def _fee_of(venue: str, sample: Mapping[str, Any], **overrides: Any) -> Decimal:
    return Decimal(validate_multi_venue_order_ticket(_sample_ticket(venue, sample, **overrides))["fee_amount"])


# Known-answer fees: (venue, sample index, overrides, expected fee in quote units).
_FEE_KATS: Dict[str, Tuple[Tuple[int, Dict[str, Any], str], ...]] = {
    "evm_flash_mev": ((0, {}, "0"), (0, {"flash_lender": "AAVE_V3"}, "17.5")),
    "solana_jito_kamino": ((0, {}, "0.75"), (0, {"flash_lender": "MARGINFI_V2"}, "0")),
    "sui_atomic_ptb": ((0, {}, "0"),),
    "hyperevm_atomic": ((0, {}, "1.2"), (0, {"flash_lender": "MORPHO_BLUE"}, "0")),
    "bybit_v5": ((0, {}, "0.5335"), (0, {"order_type": "post_only"}, "0.194")),
    "okx_v5": ((0, {}, "0.485"), (0, {"order_type": "post_only"}, "0.194")),
    "hyperliquid": ((0, {}, "0.4365"), (0, {"order_type": "post_only"}, "0.1455"),
                    (1, {}, "0.0405"), (1, {"order_type": "post_only"}, "0.0135"),
                    (1, {"growth_mode": False}, "0.405"), (2, {}, "0.021")),
    "binance_usdm": ((0, {}, "0.0970"),),
    "coinbase_adv": ((0, {}, "0.582"), (1, {}, "0.388"), (1, {"order_type": "post_only"}, "0")),
    "deribit": ((0, {}, "0.0003"), (0, {"price": "0.0020"}, "0.00025"), (1, {}, "0.3395"), (2, {}, "0.035")),
    "ibkr": ((0, {}, "1.00"), (0, {"quantity": "1000", "account_equity": "1000000000"}, "5.000"),
             (0, {"quantity": "1", "price": "50.00", "commission_max_pct": "0.01"}, "0.5"), (1, {}, "2.25")),
    "upbit": ((0, {}, "70"),),
    "polymarket_kalshi": ((0, {}, "0.055"), (0, {"order_type": "post_only"}, "0"), (1, {}, "0.11"),
                          (1, {"order_type": "post_only"}, "0.03")),
    "defi_yield_rails": ((0, {}, "0"), (0, {"protocol": "PENDLE_PT", "schedule_fee_bp": "3"}, "3"), (1, {}, "0")),
}


def _fee_model_ok(venue: str, spec: Mapping[str, Any]) -> bool:
    try:
        with localcontext(_CTX):
            cases = _FEE_KATS.get(venue, ())
            if not cases:
                return False
            for index, overrides, expected in cases:
                if _fee_of(venue, spec["samples"][index], **overrides) != Decimal(expected):
                    return False
            for cls_spec in spec["classes"].values():
                if cls_spec["fee_model"] not in _FEE_MODELS:
                    return False
            if venue == "upbit" and not _expect_value_error(_sample_ticket(venue, {
                    k: v for k, v in spec["samples"][0].items() if k != "schedule_fee_bp"})):
                return False
            return True
    except Exception:
        return False


def _registry_contract_ok(venue: str, spec: Mapping[str, Any]) -> bool:
    try:
        if spec["status"] != ACTIVE or spec["tier"] not in (1, 2, 3) or type(spec["rollout_order"]) is not int:
            return False
        if not spec["strategies"] or not spec["instructions"] or not spec["samples"]:
            return False
        env = spec["env"]
        names = [n for group in env.values() for n in group] if isinstance(env, dict) else list(env)
        if not names or len(set(names)) != len(names) or not all(_ENV_NAME.fullmatch(n) for n in names):
            return False
        if spec["cloid_format"] != "SUB_VENUE" and spec["cloid_format"] not in _CLOID_FORMATS:
            return False
        for cls_spec in spec["classes"].values():
            for key in ("maker_bp", "taker_bp", "leverage_cap"):
                value = _exact(key, cls_spec[key])
                if key == "leverage_cap" and value < _D1:
                    return False
            if cls_spec["fee_model"] == "FLASH" and not all(l in FLASH_LENDERS for l in cls_spec["lenders"]):
                return False
            for sub in (cls_spec.get("sub_venues") or {}).values():
                _exact("maker_bp", sub["maker_bp"]), _exact("taker_bp", sub["taker_bp"])
                if sub["cloid_format"] not in _CLOID_FORMATS:
                    return False
        if MARGIN_CAP != Decimal("0.80"):
            return False
        text = " ".join(spec["instructions"]) + " ".join(spec.get("notes", ()))
        return is_viewer_safe(text)
    except Exception:
        return False


def _hard_lines_ok(venue: str, spec: Mapping[str, Any], isolation_ok: bool) -> bool:
    if not isolation_ok:
        return False
    try:
        base = _sample_ticket(venue, spec["samples"][0])
        checks = (
            _expect_hard_line({**base, "protocols": ["raydium", "drift"]}, DRIFT_PERMANENTLY_HARD_BLOCKED),
            _expect_hard_line({**base, "route": "Drift-perp-leg", "intent": "FLATTEN", "reduce_only": True},
                              DRIFT_PERMANENTLY_HARD_BLOCKED),
            _expect_hard_line({**base, "account_plane": "INTAFACED_CUSTOMER"}, THREE_PLANE_ISOLATION_REFUSED),
            _expect_hard_line({**base, "account_plane": "INTAFACED_BUILDER_FEE"}, THREE_PLANE_ISOLATION_REFUSED),
            _expect_hard_line({**base, "builder_fee_bp": "0.5"}, BUILDER_FEE_REFUSED),
            _expect_hard_line({**base, "venue": "drift"}, DRIFT_PERMANENTLY_HARD_BLOCKED),
        )
        if not all(checks):
            return False
        try:
            validate_venue_allocation({venue: "0.5", "drift": "0.1"})
            return False
        except HardLineRefusal as refusal:
            if refusal.code != DRIFT_PERMANENTLY_HARD_BLOCKED:
                return False
        return validate_venue_allocation({venue: "0.5"})["total"] == "0.5"
    except Exception:
        return False


def _guard_ok(venue: str) -> bool:
    try:
        if venue == "drift":
            ticket = {"venue": "drift", "instrument": "SOL-PERP", "instrument_class": "perp", "side": "sell",
                      "quantity": "1", "price": "150", "tick_size": "0.01", "lot_size": "0.01",
                      "cycle_id": "selftest-cycle", "leg": "selftest-leg"}
            for intent in INTENTS:
                reduce_only = intent in REDUCING_INTENTS
                for live in (False, True):
                    if not _expect_hard_line({**ticket, "intent": intent, "reduce_only": reduce_only},
                                             DRIFT_PERMANENTLY_HARD_BLOCKED, live=live):
                        return False
            try:
                public_probe_plan("drift")
                return False
            except HardLineRefusal:
                pass
            try:
                validate_venue_allocation({"drift": "0.01"})
                return False
            except HardLineRefusal as refusal:
                return refusal.code == DRIFT_PERMANENTLY_HARD_BLOCKED
        if venue == "icmarkets_mt5":
            spec = VENUES[venue]
            base = _sample_ticket(venue, spec["samples"][0], leverage="1")
            shadow = validate_multi_venue_order_ticket(base)
            if not shadow["accepted"] or shadow["mode"] != "SHADOW" or Decimal(shadow["fee_amount"]) != Decimal("0.35"):
                return False
            if not _CLOID_FORMATS["MT5_COMMENT31"].fullmatch(shadow["cloid"]):
                return False
            for intent in INTENTS:
                reduce_only = intent in REDUCING_INTENTS
                if not _expect_hard_line({**base, "intent": intent, "reduce_only": reduce_only},
                                         LIVE_REFUSED_PAPER_SHADOW_ONLY, live=True):
                    return False
            alloc = validate_venue_allocation({"icmarkets_mt5": "0.01"})
            return alloc.get("allocations", {}).get("icmarkets_mt5") == "0.01"
    except Exception:
        return False
    return False


# Built from parts so this file never matches its own scan.
_INTAFACED_IMPORT = re.compile(r"^[ \t]*(?:from|import)[ \t]+" + "inta" + r"faced\b", re.MULTILINE)
_INTAFACED_HOST = re.compile(r"(?:https?|wss?)://(?:[A-Za-z0-9-]+\.)*" + "inta" + r"faced\.com\b", re.IGNORECASE)


def _isolation() -> Dict[str, Any]:
    """Static checks of this module and its CLI: no apex.live import, no Intafaced import or host."""
    sources = {"module": Path(__file__).resolve(), "cli": ROOT / "scripts/run_multi_venue_preflight.py"}
    no_live, no_intafaced, readable = True, True, True
    for path in sources.values():
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError, UnicodeDecodeError):
            readable = False
            continue
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            if any(name == "apex.live" or name.startswith("apex.live.") for name in names):
                no_live = False
        if _INTAFACED_IMPORT.search(text) or _INTAFACED_HOST.search(text):
            no_intafaced = False
    refusals_ok = all(_expect_hard_line(
        {"venue": "hyperliquid", "account_plane": plane}, THREE_PLANE_ISOLATION_REFUSED)
        for plane in ("INTAFACED_CUSTOMER", "INTAFACED_BUILDER_FEE", "CUSTOMER_FUNDS"))
    builder_ok = _expect_hard_line({"venue": "hyperliquid", "builder_address": "set"}, BUILDER_FEE_REFUSED)
    verified = no_live and no_intafaced and readable and refusals_ok and builder_ok
    return {
        "apex_account_plane": APEX_ACCOUNT_PLANE,
        "shares_intafaced_builder_fee_address": False,
        "apex_pays_builder_fee": False,
        "reads_customer_orders": False,
        "holds_customer_funds": False,
        "no_apex_live_imports": no_live,
        "no_intafaced_imports_or_hosts": no_intafaced,
        "sources_readable": readable,
        "foreign_planes_refused": refusals_ok,
        "builder_fee_refused": builder_ok,
        "verified": verified,
    }


# --------------------------------------------------------------------------- snapshot


def _env_names(spec: Mapping[str, Any]) -> Tuple[List[str], Dict[str, List[str]]]:
    env = spec.get("env") or ()
    if isinstance(env, dict):
        groups = {key: list(names) for key, names in env.items()}
        return [n for names in groups.values() for n in names], groups
    return list(env), {}


def _present(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name)
    return isinstance(value, str) and bool(value.strip())


def _fee_table(spec: Mapping[str, Any]) -> Dict[str, Any]:
    table: Dict[str, Any] = {}
    for cls_name, cls_spec in spec.get("classes", {}).items():
        row = {"fee_model": cls_spec["fee_model"], "fee_source": cls_spec["fee_source"],
               "leverage_cap": cls_spec["leverage_cap"]}
        if cls_spec["fee_model"] in ("BPS", "HIP3", "DERIBIT_OPTION"):
            row.update(maker_bp=cls_spec["maker_bp"], taker_bp=cls_spec["taker_bp"])
        if cls_spec["fee_model"] == "HIP3":
            with localcontext(_CTX):
                for mode, factor in (("growth", HIP3_GROWTH_FACTOR), ("standard", _D1)):
                    for side in ("maker", "taker"):
                        row[f"{mode}_{side}_bp"] = _s(Decimal(cls_spec[f"{side}_bp"]) * HIP3_FEE_MULTIPLIER * factor)
        if cls_spec["fee_model"] == "FLASH":
            row["lenders"] = {name: FLASH_LENDERS[name]["fee_bp"] if FLASH_LENDERS[name]["fee_bp"] is not None
                              else "OBSERVED_0_TO_1" for name in cls_spec["lenders"]}
        if cls_spec["fee_model"] == "SUB_VENUE":
            row["sub_venues"] = {name: {"fee_model": sub["fee_model"], "maker_bp": sub["maker_bp"],
                                        "taker_bp": sub["taker_bp"], "fee_source": sub["fee_source"]}
                                 for name, sub in cls_spec["sub_venues"].items()}
        if cls_spec["fee_model"] == "YIELD":
            row["protocols"] = dict(YIELD_PROTOCOLS)
        table[cls_name] = row
    return table


def build_multi_venue_golive_snapshot(probe_public_apis: bool = False, now_ms: Optional[int] = None, *,
                                      env: Optional[Mapping[str, str]] = None, root: Optional[Path] = None,
                                      http_transport: Optional[Callable[..., bytes]] = None,
                                      rpc_transport: Optional[Callable[..., Any]] = None,
                                      local_connect: Optional[Callable[[int, float], bool]] = None) -> Dict[str, Any]:
    """Self-verify every venue, optionally probe the public read-only APIs, and seal the result."""
    if type(probe_public_apis) is not bool:
        raise ValueError("probe_public_apis: MUST_BE_BOOL")
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("now_ms: MUST_BE_NON_NEGATIVE_INT")
    env = os.environ if env is None else env
    base = Path(root).resolve() if root is not None else ROOT
    http_status: Dict[str, str] = dict.fromkeys(HTTP_PROBES, "NOT_REQUESTED")
    rpc_status: Dict[str, str] = dict.fromkeys(RPC_NETWORKS, "NOT_REQUESTED")
    gateway: Dict[str, Optional[bool]] = dict.fromkeys(LOCAL_GATEWAY_PORTS, None)
    if probe_public_apis:
        http_status, rpc_status, gateway = _run_probes(http_transport or https_fetch, rpc_transport,
                                                       local_connect or _local_connect)

    isolation = _isolation()
    kats = _signing_kats()
    rows: List[Dict[str, Any]] = []
    for venue in ACTIVE_VENUES:
        spec = VENUES[venue]
        probe = spec["probe"]
        if probe["kind"] == "http":
            endpoint_status = {e: http_status[e] for e in probe["endpoints"]}
        elif probe["kind"] == "rpc":
            endpoint_status = {n: rpc_status[n] for n in probe["networks"]}
        else:
            endpoint_status = {}
        if not probe_public_apis:
            venue_probe = "NOT_REQUESTED"
        elif probe["kind"] == "local_gateway":
            venue_probe = "GATEWAY_LISTENING" if any(gateway.values()) else "GATEWAY_NOT_RUNNING"
        else:
            venue_probe = _venue_probe_status(list(endpoint_status.values()))
        contract_ok = _probe_contract_ok(spec) and "INVALID_RESPONSE" not in endpoint_status.values()
        checks = {
            "registry_contract_valid": _registry_contract_ok(venue, spec),
            "safety_envelope_verified": _safety_envelope_ok(venue, spec),
            "fee_model_verified": _fee_model_ok(venue, spec),
            "signing_path_verified": _signing_path_ok(spec, base, kats),
            "public_probe_contract_verified": contract_ok,
            "hard_lines_verified": _hard_lines_ok(venue, spec, isolation["verified"]),
        }
        passed = sum(1 for ok in checks.values() if ok)
        with localcontext(_CTX):
            pct = Decimal(passed) * 100 / Decimal(len(ENGINEERING_CHECKS))
        names, groups = _env_names(spec)
        present = {name: _present(env, name) for name in names}
        if groups:
            sub_connected = {key: all(present[n] for n in group) for key, group in groups.items()}
            connected = any(sub_connected.values())
        else:
            sub_connected = {}
            connected = all(present.values())
        signing = spec["signing"]
        rows.append({
            "venue_id": venue, "display_name": spec["display_name"], "tier": spec["tier"], "status": ACTIVE,
            "rollout_order": spec["rollout_order"], "venue_kind": spec["venue_kind"],
            "instrument_classes": sorted(spec["classes"]), "fee_schedule": _fee_table(spec),
            "margin_cap": str(MARGIN_CAP), "cloid_format": spec["cloid_format"],
            "signing_mode": signing["mode"], "signing_schemes": list(signing.get("schemes", ())),
            "signing_components": list(signing.get("components", ())),
            "engineering_checks": checks, "engineering_checks_passed": passed,
            "engineering_checks_total": len(ENGINEERING_CHECKS), "engineering_readiness_pct": _pct2(pct),
            "required_env_vars": names, "env_vars_present": present, "sub_venue_connected": sub_connected,
            "account_connected": connected, "account_connection_verified": False,
            "public_api_probe": venue_probe, "public_probe_endpoints": endpoint_status,
            "public_probe_hosts": sorted({p["host"] for p in public_probe_plan(venue)}),
            "local_gateway_ports_listening": dict(gateway) if probe["kind"] == "local_gateway" else {},
            "enabled_strategies": list(spec["strategies"]), "connection_instructions": list(spec["instructions"]),
            "notes": list(spec.get("notes", ())),
        })
    guards = []
    for venue in GUARD_VENUES:
        spec = VENUES[venue]
        guards.append({
            "venue_id": venue, "display_name": spec["display_name"], "tier": None, "status": spec["status"],
            "rollout_order": None, "venue_kind": spec["venue_kind"], "guard_verified": _guard_ok(venue),
            "engineering_readiness_pct": None, "required_env_vars": [], "account_connected": False,
            "account_connection_verified": False,
            "public_api_probe": "REFUSED_HARD_BLOCKED" if spec["status"] == HARD_BLOCKED else "LOCAL_MT5_BRIDGE_DISARMED",
            "enabled_strategies": [], "notes": list(spec["notes"]),
        })

    with localcontext(_CTX):
        avg = sum(Decimal(r["engineering_readiness_pct"]) for r in rows) / Decimal(len(rows))
    ready = sum(1 for r in rows if r["engineering_readiness_pct"] == "100.00")
    probed = [r for r in rows if r["public_probe_endpoints"]]
    endpoints = list(http_status.values()) + list(rpc_status.values())
    guards_ok = all(g["guard_verified"] for g in guards)
    summary = {
        "active_venues_count": len(rows), "blocked_venues_count": sum(g["status"] == HARD_BLOCKED for g in guards),
        "demo_only_venues_count": sum(g["status"] == DEMO_ONLY for g in guards),
        "live_authorized_disarmed_venues_count": sum(g["status"] == LIVE_AUTHORIZED_DISARMED for g in guards),
        "total_venue_rows": len(rows) + len(guards),
        "avg_engineering_readiness_pct": _pct2(avg), "venues_100pct_engineering_ready": ready,
        "venues_account_connected": sum(1 for r in rows if r["account_connected"]),
        "guards_verified": sum(1 for g in guards if g["guard_verified"]), "guards_total": len(guards),
        "three_plane_isolation_verified": isolation["verified"],
        "only_real_account_connection_remaining": ready == len(rows) and guards_ok and isolation["verified"],
        "public_api_probes_requested": probe_public_apis,
        "public_api_probes_passed": sum(1 for r in probed if r["public_api_probe"] == "PASS"),
        "public_api_probes_total": len(probed),
        "public_api_endpoints_passed": sum(1 for s in endpoints if s == "PASS"),
        "public_api_endpoints_total": len(endpoints),
        "local_gateway_listening": any(bool(v) for v in gateway.values()),
        "rollout_order": [r["venue_id"] for r in rows],
        "tiers": {str(t): [r["venue_id"] for r in rows if r["tier"] == t] for t in (1, 2, 3)},
    }
    snapshot = {
        "schema": SCHEMA, "generated_at_ms": now_ms, "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True,
        "user_agent": USER_AGENT, "margin_cap_per_venue": str(MARGIN_CAP), "cross_venue_margin": False,
        "engineering_checks": list(ENGINEERING_CHECKS), "venues": rows, "guards": guards,
        "probe": {"requested": probe_public_apis, "http_endpoints": http_status, "rpc_networks": rpc_status,
                  "host_allowlist": sorted(PROBE_HOST_ALLOWLIST), "http_mirrors_or_alternate_hosts": False,
                  "rpc_probe_source": "WAVE_38A_HARNESS_PRIMARY_THEN_ONE_FIXED_PUBLIC_FALLBACK"},
        "three_plane_isolation": isolation, "summary": summary,
    }
    if not is_viewer_safe(snapshot):
        raise ValueError("SNAPSHOT_NOT_VIEWER_SAFE")
    snapshot["snapshot_sha256"] = _sha256_text(canonical_json(snapshot))
    return snapshot


# --------------------------------------------------------------------------- viewer safety, seal, write
_UNSAFE_TEXT = (
    re.compile(r"0x[0-9a-fA-F]{40}"),
    re.compile(r"(?<![0-9A-Za-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![0-9A-Za-z])"),
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://"),
    re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]|\\\\|(?:^|[\s\"'])/(?:home|Users|usr|etc|var|tmp|mnt|opt|root|srv)/"),
)


def is_viewer_safe(value: Any) -> bool:
    """True when no string (key or value) looks like a wallet address, Base58 key, URL or OS path."""
    if isinstance(value, str):
        return not any(pattern.search(value) for pattern in _UNSAFE_TEXT)
    if isinstance(value, Mapping):
        return all(is_viewer_safe(k) and is_viewer_safe(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(is_viewer_safe(item) for item in value)
    return value is None or isinstance(value, (bool, int))


def verify_snapshot(snapshot: Any) -> bool:
    """Recompute the seal and re-check the invariants a snapshot may never break."""
    try:
        if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
            return False
        body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
        if not hmac.compare_digest(str(snapshot.get("snapshot_sha256")), _sha256_text(canonical_json(body))):
            return False
        if (snapshot["paper_shadow_only"] is not True or snapshot["live_order_capable"] is not False
                or snapshot["execution_mode"] != EXECUTION_MODE or snapshot["margin_cap_per_venue"] != "0.80"):
            return False
        if any(r["account_connection_verified"] is not False for r in snapshot["venues"] + snapshot["guards"]):
            return False
        if [g["venue_id"] for g in snapshot["guards"]] != list(GUARD_VENUES):
            return False
        return is_viewer_safe(body)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def write_snapshot(root: Path | str, snapshot: Mapping[str, Any]) -> Path:
    """Atomically write a verified snapshot to state/multi_venue_golive_connector.json only."""
    from apex.fsutil import write_durable

    base = Path(root).resolve()
    path = base / STATE_PATH
    state = path.parent
    if not verify_snapshot(snapshot) or state != base / "state":
        raise ValueError("Snapshot or destination rejected")
    if state.exists() and (state.is_symlink() or state.resolve() != state or not state.is_dir()):
        raise ValueError("Snapshot destination rejected")
    if path.exists() and (path.is_symlink() or not path.is_file()):
        raise ValueError("Snapshot destination rejected")
    write_durable(path, dict(snapshot), indent=2, backup=False)
    return path


__all__: Sequence[str] = (
    "PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE", "EXECUTION_MODE", "SCHEMA", "USER_AGENT", "STATE_PATH",
    "MARGIN_CAP", "VENUES", "ACTIVE_VENUES", "GUARD_VENUES", "FLASH_LENDERS", "HTTP_PROBES",
    "PROBE_HOST_ALLOWLIST", "ENGINEERING_CHECKS", "HardLineRefusal",
    "validate_multi_venue_order_ticket", "validate_venue_allocation", "public_probe_plan",
    "build_multi_venue_golive_snapshot", "verify_snapshot", "write_snapshot", "is_viewer_safe", "https_fetch",
    "sign_binance", "sign_bybit_v5", "sign_okx_v5", "sign_deribit", "upbit_jwt", "sign_polymarket_l2",
    "coinbase_cdp_signing_input", "kalshi_signing_message",
)
