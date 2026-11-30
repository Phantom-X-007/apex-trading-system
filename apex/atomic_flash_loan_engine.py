"""Wave 36-A: one engine for five legal atomic flash-loan patterns (Lane A, paper/shadow only).

Nothing here sends a transaction, signs, holds a key, opens a connection or reads a wall clock. Every
decision takes the caller's ``now_ms``. ``time.perf_counter_ns`` only times the kernels for the
telemetry block, and no decision reads it.

Patterns
--------
FL01_MULTI_DEX_ATOMIC_ARB
    Borrow x, run a 2-4 hop cycle, repay x + fee in the same transaction. The core_bridge cycle
    kernels pick x* by exact integer golden-section search (Solana: ``fast_optimal_cycle_borrow``,
    behind the ``fast_cycle_fee_prescreen`` fast reject. EVM, Sui and HyperEVM:
    ``fast_optimal_multichain_cycle_borrow``). The chosen x* is then repriced hop by hop through the
    single-pool kernels, and any disagreement fails closed.
FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ
    Borrow the debt asset, repay an underwater borrower (HF < 1) or an opted-in Morpho
    pre-liquidation (LTV > preLLTV), sell the seized collateral through an exact pool quote and
    repay. The repay size is searched over [1, close-factor cap]. Felix (Liquity V2) needs no
    flash loan: the stability pool absorbs the debt and the liquidator keeps the collateral gas
    compensation. Euler V2 uses EVC deferred liquidity checks in place of a flash lender.
FL03_ONE_TX_COLLATERAL_ROTATION_AND_DELEVERAGE
    ROTATE: borrow the whole debt, repay, withdraw collateral A, swap A to B, deposit B, re-borrow
    debt + fee, repay. DELEVERAGE: borrow X, repay X, withdraw S, swap S to the debt asset, repay
    X + fee. Fires on a yield-spread flip, or as a risk reduction on R2 box stress
    (>= 100 / 130 bp), a jump-rate borrow spike or a 5-sigma depeg.
FL04_ONE_TX_DELTA_NEUTRAL_YIELD_LOOP_AND_UNWIND
    ENTER: borrow F = E (L - 1), swap E + F into the yield asset, deposit, borrow F + fee, repay.
    Leverage is 2x-5x on a same-family pair, and the entry needs
    yield - borrow (L - 1) / L - amortised cost > hurdle. UNWIND reverses the entry in one
    transaction and is always a risk reduction.
FL05_HYPEREVM_COREWRITER_DEPEG_AND_BASIS
    A HyperEVM pool prices USDe, feUSD, USDb, HYPE or kHYPE away from the HyperCore mark read
    through the L1 read precompile. Borrow on HyperLend or Morpho, buy the cheap side and exit on
    another HyperEVM pool. A CoreWriter action leaves the same transaction but settles later on
    HyperCore, so it can hedge leftover inventory and can never repay the loan. That leftover is
    charged a z-sigma delay buffer plus the HyperCore taker fee.

The atomic revert gate (every entry)
------------------------------------
    gross_profit > flash_fee + gas_cost + priority_tip + safety_margin      (strict, integer base units)

The gate runs twice: as exact Python ints and through the Rust-backed integer kernel
``core_bridge.fast_jito_ev_lamports``, called as (gross - fee) - tip - gas > safety. A mismatch fails
closed. Gas, tip and safety margin are given in the borrowed token's base units.

Risk reductions are never blocked
---------------------------------
A risk reduction is FL03 DELEVERAGE, an FL03 rotation forced by a risk trigger or by
``is_risk_reduction=True``, or an FL04 UNWIND. Entry throttles, R2 stress gates, quote freshness and
the HyperEVM small-block cap become warnings for these. Two checks still apply: the flash principal
plus fee is repaid from the transaction's own proceeds, and residual equity stays at or above zero.
When a full-size reduction is insolvent, the engine halves the size up to 10 times. If no size is
solvent, it reports the plan and escalates to the reduce-only HALT/FLATTEN path.

Exactness and failure modes
---------------------------
Amounts are exact ints in each token's base units and are passed to the kernels unchanged. Prices
and rates enter as Decimal or decimal strings and become exact rationals (``fractions.Fraction``).
Every floor, ceiling and threshold comparison is exact. Reported ratios (health factor, bps) use a
private 50-digit Decimal context. Every refusal is fail-closed and returns REFUSED with a reason
code; the engine never raises. The engine refuses bools, floats, NaN, Inf, negative amounts, stale
or future quotes, unknown lenders, Drift (hard-blocked always), Kamino reserves at 0 bp
(unverified), Kamino reserves disabled at u64::MAX and Kamino fees above the 1 bp ceiling, retail
sandwiching, front-running and dependence on pending customer transactions.

Snapshot
--------
``build_snapshot(now_ms=...)`` evaluates the built-in fixtures across all five patterns and all four
chain families. It records the routed backend of all 13 kernels and the kernel latency, and seals
the output with ``snapshot_sha256``. The seal is SHA-256 over sorted, compact ASCII JSON without
the seal itself. ``deterministic_content_sha256`` omits the runtime blocks (backend, latency), so
a Rust run and a Python run of the same inputs give the same value.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import math
import re
import sys
import time
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from apex import core_bridge as _cb

SCHEMA = "apex.atomic_flash_loan_engine.v1"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"

PATTERN_FL01 = "FL01_MULTI_DEX_ATOMIC_ARB"
PATTERN_FL02 = "FL02_ATOMIC_FLASH_LIQUIDATION_AND_PRELIQ"
PATTERN_FL03 = "FL03_ONE_TX_COLLATERAL_ROTATION_AND_DELEVERAGE"
PATTERN_FL04 = "FL04_ONE_TX_DELTA_NEUTRAL_YIELD_LOOP_AND_UNWIND"
PATTERN_FL05 = "FL05_HYPEREVM_COREWRITER_DEPEG_AND_BASIS"
PATTERN_IDS = (PATTERN_FL01, PATTERN_FL02, PATTERN_FL03, PATTERN_FL04, PATTERN_FL05)

VERDICT_EXECUTE = "EXECUTE_SHADOW"
VERDICT_REVERT = "REVERT_NO_TRADE"
VERDICT_NO_ACTION = "NO_ACTION"
VERDICT_REFUSED = "REFUSED"
VERDICTS = (VERDICT_EXECUTE, VERDICT_REVERT, VERDICT_NO_ACTION, VERDICT_REFUSED)

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN, Emin=-999_999, Emax=999_999, capitals=1, clamp=0,
               traps=[InvalidOperation, DivisionByZero, Overflow])
_U64_MAX = (1 << 64) - 1
_U128_MAX = (1 << 128) - 1
_I64_MAX = (1 << 63) - 1
_COST_MAX = 1 << 96                                   # a gas, tip or margin figure beyond this is a unit error
_BPS = 10_000
_DAY_MS = 86_400_000
_MISSING = object()

KAMINO_SF_SCALE = 1 << 60                             # Kamino flashLoanFeeSf is a Q60 fraction
KAMINO_FLASH_DISABLED_SF = _U64_MAX                   # u64::MAX: the reserve has flash loans switched off
KAMINO_FEE_CEILING_BPS = 1                            # the verified Kamino market fee is at most 1 bp
HYPEREVM_SMALL_BLOCK_SAFE_GAS = 2_700_000             # repo convention (cross_exchange_edge_loophole_matrix)
MAX_COREWRITER_DELAY_MS = 10_000                      # likewise: the longest HyperCore settlement delay modelled
R2_STRESS_BP = Decimal(100)                           # box rate - T-bill >= 100 bp: no new financed entries
R2_CRISIS_BP = Decimal(130)                           # >= 130 bp: unwind levered books
DEPEG_SIGMA_GUARD = Decimal(5)
AAVE_CLOSE_FACTOR_HF_THRESHOLD = Fraction(95, 100)    # Aave V3: 100 % close factor below HF 0.95, else 50 %
MORPHO_LIF_CURSOR = Fraction(3, 10)                   # Morpho Blue: LIF = min(1.15, 1 / (0.3 LLTV + 0.7))
MORPHO_MAX_LIF = Fraction(115, 100)
MAX_PARTIAL_HALVINGS = 10
_SEARCH_MAX_ROUNDS = 200

_EVM_KINDS = ("evm_v3_v4", "curve_stableswap", "woofi_pmm")
CHAIN_FAMILIES = ("EVM", "SOLANA", "SUI", "HYPEREVM")
CHAINS: Dict[str, Dict[str, Any]] = {
    "ARBITRUM": {"family": "EVM", "kernel_set": "multichain_amm", "hop_kinds": _EVM_KINDS, "tx_gas_cap": None,
                 "cap_rule": "", "hard_cap": False, "max_quote_age_ms": 1_000, "reverted_tx_burns_gas": True,
                 "atomic_unit": "one EVM transaction"},
    "BASE": {"family": "EVM", "kernel_set": "multichain_amm", "hop_kinds": _EVM_KINDS, "tx_gas_cap": None,
             "cap_rule": "", "hard_cap": False, "max_quote_age_ms": 2_000, "reverted_tx_burns_gas": True,
             "atomic_unit": "one EVM transaction"},
    "OPTIMISM": {"family": "EVM", "kernel_set": "multichain_amm", "hop_kinds": _EVM_KINDS, "tx_gas_cap": None,
                 "cap_rule": "", "hard_cap": False, "max_quote_age_ms": 2_000, "reverted_tx_burns_gas": True,
                 "atomic_unit": "one EVM transaction"},
    "ETHEREUM": {"family": "EVM", "kernel_set": "multichain_amm", "hop_kinds": _EVM_KINDS, "tx_gas_cap": 16_777_216,
                 "cap_rule": "EIP-7825 per-transaction gas cap (2^24)", "hard_cap": True, "max_quote_age_ms": 12_000,
                 "reverted_tx_burns_gas": True, "atomic_unit": "one EVM transaction"},
    "SOLANA": {"family": "SOLANA", "kernel_set": "solana_amm", "hop_kinds": ("cpmm", "clmm", "dlmm"), "tx_gas_cap": 1_400_000,
               "cap_rule": "Solana per-transaction compute-unit limit", "hard_cap": True, "max_quote_age_ms": 800,
               "reverted_tx_burns_gas": False, "atomic_unit": "one transaction inside a Jito bundle (all or nothing)"},
    "SUI": {"family": "SUI", "kernel_set": "multichain_amm", "hop_kinds": ("sui_deepbook_clob", "evm_v3_v4"), "tx_gas_cap": None,
            "cap_rule": "", "hard_cap": False, "max_quote_age_ms": 1_000, "reverted_tx_burns_gas": True,
            "atomic_unit": "one programmable transaction block (hot-potato flash loan)"},
    "HYPEREVM": {"family": "HYPEREVM", "kernel_set": "multichain_amm", "hop_kinds": _EVM_KINDS,
                 "tx_gas_cap": HYPEREVM_SMALL_BLOCK_SAFE_GAS,
                 "cap_rule": "HyperEVM small-block safe gas 2,700,000 (repo convention; confirm against the live small-block limit)",
                 "hard_cap": False, "max_quote_age_ms": 2_000, "reverted_tx_burns_gas": True,
                 "atomic_unit": "one HyperEVM small-block transaction"},
}
CHAIN_NOTES = {
    "SUI": "Cetus concentrated liquidity is quoted on the Q96 kernel after an exact << 32 rescale of its Q64 sqrt price; "
           "per-step rounding must be checked against the on-chain quote before promotion.",
    "HYPEREVM": "A transaction above the small-block cap waits for a 30M-gas big block about once a minute: refused for "
                "entries, a warning for risk reductions.",
    "SOLANA": "gas_used is compute units. The profit gate assumes the transaction travels in a Jito bundle, so a failing "
              "bundle is dropped and pays nothing.",
}

_EVM4 = ("ARBITRUM", "BASE", "OPTIMISM", "ETHEREUM")
LENDERS: Dict[str, Dict[str, Any]] = {
    "AAVE_V3": {"chains": _EVM4, "fee_model": "FIXED_BPS", "fee_bps": 5, "zero_fee_verified": False,
                "note": "FLASHLOAN_PREMIUM_TOTAL 0.05 %; governance can change it, so a different observed premium is refused"},
    "BALANCER_V2": {"chains": _EVM4, "fee_model": "FIXED_BPS", "fee_bps": 0, "zero_fee_verified": True,
                    "note": "Vault flash loans; protocol flash fee 0"},
    "MORPHO_BLUE": {"chains": ("ETHEREUM", "BASE", "HYPEREVM"), "fee_model": "FIXED_BPS", "fee_bps": 0, "zero_fee_verified": True,
                    "note": "flashLoan charges no fee"},
    "HYPERLEND": {"chains": ("HYPEREVM",), "fee_model": "FIXED_BPS", "fee_bps": 4, "zero_fee_verified": False,
                  "note": "Aave V3 fork on HyperEVM; 4 bp as carried in the repo"},
    "EULER_EVC_DEFERRED": {"chains": ("ETHEREUM", "BASE"), "fee_model": "FIXED_BPS", "fee_bps": 0, "zero_fee_verified": True,
                           "note": "EVC.batch defers liquidity checks to the end of the batch: no outside lender"},
    "KAMINO": {"chains": ("SOLANA",), "fee_model": "KAMINO_RESERVE_SF", "fee_bps": None, "zero_fee_verified": False,
               "note": "fee from the reserve's flashLoanFeeSf (Q60): 0 refused as unverified, u64::MAX refused as disabled, "
                       "above 1 bp refused"},
    "MARGINFI_V2": {"chains": ("SOLANA",), "fee_model": "FIXED_BPS", "fee_bps": 0, "zero_fee_verified": True,
                    "note": "verified 0 bp flash loans"},
    "DEEPBOOK_V3": {"chains": ("SUI",), "fee_model": "FIXED_BPS", "fee_bps": 0, "zero_fee_verified": True,
                    "note": "FlashLoan hot potato must be returned inside the same PTB"},
}
HARD_BLOCKED_PROTOCOLS = ("DRIFT",)

LIQUIDATION_PROTOCOLS: Dict[str, Dict[str, Any]] = {
    "AAVE_V3": {"chains": _EVM4, "model": "AAVE"},
    "HYPERLEND": {"chains": ("HYPEREVM",), "model": "AAVE"},
    "MORPHO_BLUE": {"chains": ("ETHEREUM", "BASE", "HYPEREVM"), "model": "MORPHO"},
    "EULER_V2": {"chains": ("ETHEREUM", "BASE"), "model": "EULER_EVC"},
    "KAMINO_LEND": {"chains": ("SOLANA",), "model": "GENERIC"},
    "BUCKET_CDP": {"chains": ("SUI",), "model": "GENERIC"},
    "FELIX_CDP": {"chains": ("HYPEREVM",), "model": "LIQUITY_V2_SP"},
}

ASSET_FAMILY = {
    "USDC": "USD", "USDT0": "USD", "USDe": "USD", "sUSDe": "USD", "PT_sUSDe": "USD", "feUSD": "USD", "USDb": "USD",
    "USDB": "USD", "WETH": "ETH", "wstETH": "ETH", "HYPE": "HYPE", "WHYPE": "HYPE", "kHYPE": "HYPE", "SOL": "SOL",
    "JitoSOL": "SOL", "SUI": "SUI",
}
ROTATION_ASSETS = ("USDC", "USDT0", "sUSDe", "PT_sUSDe", "wstETH", "WETH", "kHYPE", "HYPE")
FL05_ASSETS = ("USDe", "feUSD", "USDb", "HYPE", "kHYPE")
FL05_LENDERS = ("HYPERLEND", "MORPHO_BLUE")

_EDGE_SOURCES = {
    PATTERN_FL01: ("STATE_DISLOCATION", "CONSENTED_BACKRUN"),
    PATTERN_FL02: ("PROTOCOL_LIQUIDATION",),
    PATTERN_FL03: ("OWN_POSITION",),
    PATTERN_FL04: ("OWN_POSITION",),
    PATTERN_FL05: ("VERIFIED_CORE_REFERENCE_DISLOCATION",),
}
_FORBIDDEN_SOURCES = {
    "SANDWICH": "RETAIL_SANDWICH_FORBIDDEN",
    "RETAIL_SANDWICH": "RETAIL_SANDWICH_FORBIDDEN",
    "FRONT_RUN": "FRONT_RUN_FORBIDDEN",
    "FRONTRUN": "FRONT_RUN_FORBIDDEN",
    "JIT_AROUND_USER_ORDER": "FRONT_RUN_FORBIDDEN",
    "CUSTOMER_ORDER_FLOW": "CUSTOMER_FLOW_FORBIDDEN",
}

PATTERNS: Dict[str, Dict[str, Any]] = {
    PATTERN_FL01: {"title": "Multi-DEX atomic arbitrage", "chains": tuple(CHAINS), "directional_capital": "0",
                   "summary": "Optimal flash borrow x* across a 2-4 hop cycle, repriced hop by hop, behind the strict revert gate."},
    PATTERN_FL02: {"title": "Atomic flash liquidation and pre-liquidation", "chains": tuple(CHAINS), "directional_capital": "0",
                   "summary": "Repay an underwater (or opted-in pre-liquidation) borrower, sell the seized collateral, repay in one tx."},
    PATTERN_FL03: {"title": "One-tx collateral rotation and deleverage", "chains": tuple(CHAINS), "directional_capital": "0",
                   "summary": "Swap collateral or cut debt with no idle cash buffer; risk reductions are never blocked."},
    PATTERN_FL04: {"title": "One-tx delta-neutral yield loop and unwind", "chains": tuple(CHAINS), "directional_capital": "0",
                   "summary": "2x-5x same-family loop entered and unwound in one tx each; the unwind is never blocked."},
    PATTERN_FL05: {"title": "HyperEVM CoreWriter depeg and basis capture", "chains": ("HYPEREVM",), "directional_capital": "0",
                   "summary": "A HyperEVM price away from the HyperCore mark, captured atomically; CoreWriter only hedges what is left."},
}

FLASH_LOAN_BOUNDARY_NOTE = (
    "A flash loan lives inside one atomic transaction: one EVM transaction, one Solana transaction in a Jito bundle, one Sui "
    "PTB or one HyperEVM small-block transaction. The principal and fee return to the lender before the transaction ends, or "
    "the whole transaction reverts. That suits edges that open and close inside the transaction. Multi-DEX arbitrage, "
    "liquidations (repay, seize, sell, repay), collateral rotation and deleverage, and one-transaction loop entry and unwind "
    "(one transaction instead of four to eight borrow-swap-supply rounds) all qualify. A flash loan cannot finance anything held "
    "after the transaction ends. Overnight directional trend, funding or basis carry, and any other multi-block position need "
    "real collateral or term debt. A loop entered with a flash loan is then held against the lending market's debt, not the "
    "flash loan, and its own equity is at risk (depeg, borrow-rate spikes). The flash loan only removes the need for an idle "
    "cash buffer and the repeated rounds. CoreWriter actions settle on HyperCore after the HyperEVM transaction, so they can "
    "never repay a flash loan."
)
REVERT_COST_NOTE = (
    "The off-chain revert gate refuses submission, which costs nothing. An on-chain revert protects the principal, but a "
    "reverting transaction that lands still burns gas on EVM chains, Sui and HyperEVM. A Jito bundle with a reverting "
    "transaction is dropped and pays nothing."
)
COREWRITER_SETTLEMENT_NOTE = (
    "CoreWriter actions are sent from inside the HyperEVM transaction but execute on HyperCore later, with a delay of up to "
    "10 s as modelled here. The flash loan is repaid only from HyperEVM legs. A HyperCore perp short through CoreWriter hedges "
    "only the leftover inventory, and that inventory is charged z * sigma_1d * sqrt(delay / 1 day) plus the HyperCore taker fee "
    "before the gate."
)
KERNEL_LIMITS_NOTE = (
    "Both cycle kernels take the flash principal as a u64, and Solana amounts are u64 throughout. That is about 18.4 whole "
    "tokens of an 18-decimal asset, so FL01 and FL05 cycles borrow the 6-decimal stable leg to scale. Single-pool EVM and Sui "
    "quotes take u128 amounts."
)
KERNEL_NAME_MAP = {
    "cpmm": "core_bridge.fast_cpmm_quote", "clmm": "core_bridge.fast_clmm_multi_tick_quote",
    "dlmm": "core_bridge.fast_dlmm_bin_quote", "solana_prescreen": "core_bridge.fast_cycle_fee_prescreen",
    "solana_cycle": "core_bridge.fast_optimal_cycle_borrow", "evm_v3_v4": "core_bridge.fast_evm_v3_v4_quote",
    "curve_stableswap": "core_bridge.fast_curve_stableswap_quote", "woofi_pmm": "core_bridge.fast_woofi_pmm_quote",
    "sui_deepbook_clob": "core_bridge.fast_sui_deepbook_clob_quote",
    "multichain_cycle": "core_bridge.fast_optimal_multichain_cycle_borrow",
    "revert_gate": "core_bridge.fast_jito_ev_lamports",
}

_SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\- ]{0,63}")
_SAFE_MESSAGE = re.compile(r"[A-Za-z0-9 _%.,:;()=<>*/+'\-]{1,160}")


# ------------------------------------------------------------------------------------------------ exact values and validation
class _Refuse(Exception):
    """A fail-closed refusal carrying reason codes. Never escapes an evaluator."""

    def __init__(self, *codes: str):
        super().__init__(codes[0] if codes else "REFUSED")
        self.codes = codes or ("REFUSED",)


def _key(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")


def _get(src: Any, name: str, default: Any = _MISSING) -> Any:
    if not isinstance(src, Mapping):
        raise _Refuse("INVALID_REQUEST")
    if name in src:
        return src[name]
    if default is _MISSING:
        raise _Refuse(f"MISSING_{_key(name)}")
    return default


def _int(src: Any, name: str, *, lo: int = 0, hi: int = _U128_MAX, default: Any = _MISSING) -> int:
    """An exact int (never a bool, float, Decimal or subclass) within [lo, hi]."""
    v = _get(src, name, default)
    if type(v) is not int:
        raise _Refuse(f"INVALID_{_key(name)}")
    if not lo <= v <= hi:
        raise _Refuse(f"OUT_OF_RANGE_{_key(name)}")
    return v


def _to_dec(v: Any) -> Optional[Decimal]:
    """A finite Decimal from an int, a Decimal or a decimal string; None for anything else (bool, float, NaN, Inf, huge)."""
    if type(v) is int:
        if abs(v) > 10 ** 40:
            return None
        d = Decimal(v)
    elif type(v) is Decimal:
        d = v
    elif type(v) is str and 0 < len(v) <= 80:
        try:
            d = Decimal(v.strip())
        except (InvalidOperation, ValueError):
            return None
    else:
        return None
    if not d.is_finite():
        return None
    if d != 0 and not -40 <= d.adjusted() <= 40:
        return None
    return d


def _dec(src: Any, name: str, *, lo: Optional[Decimal] = None, hi: Optional[Decimal] = None, lo_open: bool = False,
         default: Any = _MISSING) -> Decimal:
    d = _to_dec(_get(src, name, default))
    if d is None:
        raise _Refuse(f"INVALID_{_key(name)}")
    if lo is not None and (d < lo or (lo_open and d == lo)):
        raise _Refuse(f"OUT_OF_RANGE_{_key(name)}")
    if hi is not None and d > hi:
        raise _Refuse(f"OUT_OF_RANGE_{_key(name)}")
    return d


def _bool(src: Any, name: str, default: Any = _MISSING) -> bool:
    v = _get(src, name, default)
    if type(v) is not bool:
        raise _Refuse(f"INVALID_{_key(name)}")
    return v


def _enum(src: Any, name: str, allowed: Sequence[str], default: Any = _MISSING) -> str:
    v = _get(src, name, default)
    if type(v) is not str or v.strip().upper() not in allowed:
        raise _Refuse(f"INVALID_{_key(name)}")
    return v.strip().upper()


def _asset(src: Any, name: str, allowed: Optional[Sequence[str]] = None) -> str:
    v = _get(src, name)
    if type(v) is not str or v not in ASSET_FAMILY or (allowed is not None and v not in allowed):
        raise _Refuse(f"INVALID_{_key(name)}")
    return v


def _safe_label(v: Any) -> bool:
    return type(v) is str and _SAFE_LABEL.fullmatch(v) is not None and "0x" not in v.lower()


def _is_drift(v: Any) -> bool:
    return isinstance(v, str) and "drift" in v.lower()


def _mapping(src: Any, name: str) -> Mapping:
    v = _get(src, name)
    if not isinstance(v, Mapping):
        raise _Refuse(f"INVALID_{_key(name)}")
    return v


def _frac(d: Decimal) -> Fraction:
    return Fraction(d)


def _dfr(x: Fraction, places: int = 8) -> str:
    """An exact rational shown as a fixed-point string from the private 50-digit context."""
    with localcontext(_CTX):
        try:
            d = Decimal(x.numerator) / Decimal(x.denominator)
            d = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
        except (InvalidOperation, Overflow, DivisionByZero):
            return "OUT_OF_DISPLAY_RANGE"
    return format(d, "f")


def _units_price(px: Decimal, base_decimals: int, quote_decimals: int) -> Fraction:
    """Quote base units per base-token base unit, from a human price (quote per base)."""
    return _frac(px) * Fraction(10 ** quote_decimals, 10 ** base_decimals)


def _ceil(x: Fraction) -> int:
    return -((-x.numerator) // x.denominator)


def _floor(x: Fraction) -> int:
    return x.numerator // x.denominator


# ------------------------------------------------------------------------------------------------ Rust kernels and telemetry
def _route_label(v: Any) -> str:
    return "rust" if v == "rust" else "python"


def rust_kernel_status() -> Dict[str, Any]:
    """Which engine core_bridge routes each of its 13 kernels to right now (3 speed-stack, 5 Solana AMM, 5 multi-chain)."""
    try:
        st = _cb.hot_path_status()
    except Exception:                                   # a broken build reports as all-Python, never raises
        st = {}
    sol = st.get("solana_amm") if isinstance(st.get("solana_amm"), Mapping) else {}
    mc = st.get("multichain_amm") if isinstance(st.get("multichain_amm"), Mapping) else {}
    speed = st.get("kernels") if isinstance(st.get("kernels"), Mapping) else {}
    kernels: Dict[str, str] = {}
    for name in sorted(_cb.SPEED_STACK_KERNELS):
        kernels[f"speed_stack.{name}"] = _route_label(speed.get(name))
    for name in sorted(_cb.SOLANA_AMM_KERNELS):
        kernels[f"solana_amm.{name}"] = _route_label((sol.get("kernels") or {}).get(name))
    for name in sorted(_cb.MULTICHAIN_AMM_KERNELS):
        kernels[f"multichain_amm.{name}"] = _route_label((mc.get("kernels") or {}).get(name))
    rust = sum(1 for v in kernels.values() if v == "rust")
    version = st.get("rust_version")
    return {
        "rust_built": st.get("rust_built") is True,
        "rust_enabled": st.get("rust_enabled") is True,
        "rust_version": version if _safe_label(version) else None,
        "kernels": kernels,
        "rust_kernel_count": rust,
        "kernel_count": len(kernels),
        "active_backend": "rust" if rust == len(kernels) else ("python" if rust == 0 else "mixed"),
        "contract_versions": {"speed_stack": _cb.SPEED_STACK_CONTRACT_VERSION, "solana_amm": _cb.SOLANA_AMM_CONTRACT_VERSION,
                              "multichain_amm": _cb.MULTICHAIN_AMM_CONTRACT_VERSION},
    }


class _Run:
    """One evaluation's kernel calls: which kernels ran, where core_bridge routed them, and their summed latency."""

    __slots__ = ("routes", "used", "ns", "kernel_message")

    def __init__(self) -> None:
        self.routes = rust_kernel_status()["kernels"]
        self.used: set = set()
        self.ns = 0
        self.kernel_message: Optional[str] = None

    def call(self, key: str, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        self.used.add(key)
        t0 = time.perf_counter_ns()
        try:
            return fn(*args, **kwargs)
        finally:
            self.ns += time.perf_counter_ns() - t0

    def note_error(self, exc: BaseException) -> None:
        msg = str(exc)
        if self.kernel_message is None and _SAFE_MESSAGE.fullmatch(msg) and "0x" not in msg.lower():
            self.kernel_message = msg

    def runtime(self) -> Dict[str, Any]:
        used = {k: self.routes.get(k, "python") for k in sorted(self.used)}
        kinds = set(used.values())
        active = "none" if not used else ("rust" if kinds == {"rust"} else "python" if kinds == {"python"} else "mixed")
        return {"kernels": used, "active_backend": active, "kernel_latency_us": _dfr(Fraction(self.ns, 1000), 3)}


# ------------------------------------------------------------------------------------------------ pools
_HOP_KERNELS: Dict[str, Tuple[str, Callable, str]] = {
    "cpmm": ("solana_amm.cpmm_quote", _cb.fast_cpmm_quote, "amount_out_net"),
    "clmm": ("solana_amm.clmm_quote", _cb.fast_clmm_multi_tick_quote, "amount_out_net"),
    "dlmm": ("solana_amm.dlmm_quote", _cb.fast_dlmm_bin_quote, "amount_out_net"),
    "evm_v3_v4": ("multichain_amm.evm_v3_v4", _cb.fast_evm_v3_v4_quote, "amount_out"),
    "curve_stableswap": ("multichain_amm.curve_stableswap", _cb.fast_curve_stableswap_quote, "amount_out"),
    "woofi_pmm": ("multichain_amm.woofi_pmm", _cb.fast_woofi_pmm_quote, "amount_out"),
    "sui_deepbook_clob": ("multichain_amm.sui_deepbook_clob", _cb.fast_sui_deepbook_clob_quote, "amount_out"),
}


def _clean_hop(hop: Any, chain: str) -> Dict[str, Any]:
    """The kernel arguments of one pool (with its kind), its venue label checked and stripped."""
    if type(hop) is not dict or len(hop) > 24 or any(type(k) is not str for k in hop):
        raise _Refuse("INVALID_HOP")
    kind = hop.get("kind")
    if type(kind) is not str or kind not in _HOP_KERNELS:
        raise _Refuse("INVALID_HOP_KIND")
    if kind not in CHAINS[chain]["hop_kinds"]:
        raise _Refuse("HOP_KIND_NOT_ON_CHAIN")
    venue = hop.get("venue", "unlabelled")
    if _is_drift(venue):
        raise _Refuse("DRIFT_PROTOCOL_HARD_BLOCKED")
    if not _safe_label(venue):
        raise _Refuse("INVALID_HOP_VENUE")
    return {k: v for k, v in hop.items() if k != "venue"}


def _try_quote(run: _Run, hop: Dict[str, Any], amount: int) -> Optional[int]:
    """The exact amount a pool delivers for `amount` in, or None when it refuses or cannot fill in full."""
    key, fn, field = _HOP_KERNELS[hop["kind"]]
    args = {k: v for k, v in hop.items() if k != "kind"}
    try:
        q = run.call(key, fn, amount, **args)
    except TypeError as exc:
        raise _Refuse("INVALID_HOP_ARGS") from exc
    except ValueError as exc:
        run.note_error(exc)
        return None
    except Exception as exc:                            # a kernel bug is a refusal, never a crash
        raise _Refuse("KERNEL_ERROR") from exc
    if not isinstance(q, Mapping) or q.get("exhausted") is True:
        return None
    out = q.get(field)
    if type(out) is not int or out < 0:
        raise _Refuse("KERNEL_INVALID_OUTPUT")
    return out


def _quote(run: _Run, hop: Dict[str, Any], amount: int, code: str = "HOP_REFUSED_OR_PARTIAL_FILL") -> int:
    out = _try_quote(run, hop, amount)
    if out is None:
        raise _Refuse(code)
    return out


# ------------------------------------------------------------------------------------------------ flash terms
class _Terms:
    __slots__ = ("lender", "num", "den", "referral_bps")

    def __init__(self, lender: str, num: int, den: int, referral_bps: int = 0):
        self.lender, self.num, self.den, self.referral_bps = lender, num, den, referral_bps

    def fee(self, borrow: int) -> int:
        """ceil(borrow * num / den) plus a referral share ceil(fee * bps / 10^4) on top (the Solana kernel's rule)."""
        protocol = -((-borrow * self.num) // self.den)
        return protocol + -((-protocol * self.referral_bps) // _BPS)

    def fee_bps(self) -> str:
        return _dfr(Fraction(self.num, self.den) * (1 + Fraction(self.referral_bps, _BPS)) * _BPS, 6)

    def describe(self) -> Dict[str, Any]:
        return {"lender": self.lender, "fee_num": str(self.num), "fee_den": str(self.den), "referral_bps": self.referral_bps,
                "effective_fee_bps": self.fee_bps()}


_NO_FLASH = _Terms("NONE_FLASH_NOT_REQUIRED", 0, 1)


def _flash_terms(req: Mapping, chain: str, allowed: Optional[Sequence[str]] = None) -> _Terms:
    lender = _get(req, "lender")
    if _is_drift(lender):
        raise _Refuse("DRIFT_PROTOCOL_HARD_BLOCKED")
    if type(lender) is not str or lender not in LENDERS:
        raise _Refuse("UNKNOWN_FLASH_LENDER")
    spec = LENDERS[lender]
    if chain not in spec["chains"] or (allowed is not None and lender not in allowed):
        raise _Refuse("LENDER_NOT_ON_CHAIN")
    if spec["fee_model"] == "KAMINO_RESERVE_SF":
        sf = _int(req, "kamino_flash_loan_fee_sf", lo=0, hi=_U64_MAX)
        if sf == KAMINO_FLASH_DISABLED_SF:
            raise _Refuse("KAMINO_RESERVE_FLASH_DISABLED")
        if sf == 0:
            raise _Refuse("KAMINO_ZERO_BP_UNVERIFIED")
        if sf > KAMINO_SF_SCALE:
            raise _Refuse("KAMINO_FEE_ABOVE_100_PCT")
        referral = _int(req, "kamino_referral_bps", lo=0, hi=_BPS, default=0)
        if sf * (_BPS + referral) > KAMINO_SF_SCALE * KAMINO_FEE_CEILING_BPS:
            raise _Refuse("KAMINO_FEE_ABOVE_1BP_CEILING")
        return _Terms(lender, sf, KAMINO_SF_SCALE, referral)
    fee_bps = spec["fee_bps"]
    observed = req.get("observed_flash_fee_bps", _MISSING)
    if observed is not _MISSING:
        d = _to_dec(observed)
        if d is None or d < 0:
            raise _Refuse("INVALID_OBSERVED_FLASH_FEE_BPS")
        if d == 0 and not spec["zero_fee_verified"]:
            raise _Refuse("ZERO_FEE_UNVERIFIED")
        if d != fee_bps:
            raise _Refuse("FLASH_FEE_UNVERIFIED_MISMATCH")
    return _Terms(lender, fee_bps, _BPS)


# ------------------------------------------------------------------------------------------------ shared gates
class _Meta:
    __slots__ = ("pattern", "scenario_id", "chain", "family", "lender", "protocol", "risk_reduction", "warnings", "now_ms")

    def __init__(self, pattern: str):
        self.pattern = pattern
        self.scenario_id = "INVALID"
        self.chain: Optional[str] = None
        self.family: Optional[str] = None
        self.lender: Optional[str] = None
        self.protocol: Optional[str] = None
        self.risk_reduction = False
        self.warnings: List[str] = []
        self.now_ms = 0


def _start(meta: _Meta, req: Any, now_ms: Any) -> None:
    if not isinstance(req, Mapping):
        raise _Refuse("INVALID_REQUEST")
    sid = req.get("scenario_id", "unnamed")
    if not _safe_label(sid):
        raise _Refuse("INVALID_SCENARIO_ID")
    meta.scenario_id = sid
    if type(now_ms) is not int or not 0 <= now_ms <= _I64_MAX:
        raise _Refuse("INVALID_NOW_MS")
    meta.now_ms = now_ms
    chain = req.get("chain")
    if type(chain) is not str or chain not in CHAINS:
        raise _Refuse("UNKNOWN_CHAIN")
    meta.chain, meta.family = chain, CHAINS[chain]["family"]
    for field in ("lender", "protocol", "venue"):
        if _is_drift(req.get(field)):
            raise _Refuse("DRIFT_PROTOCOL_HARD_BLOCKED")
    src = req.get("opportunity_source", _EDGE_SOURCES[meta.pattern][0])
    if type(src) is not str:
        raise _Refuse("INVALID_OPPORTUNITY_SOURCE")
    src = src.strip().upper()
    if src in _FORBIDDEN_SOURCES:
        raise _Refuse(_FORBIDDEN_SOURCES[src])
    if src not in _EDGE_SOURCES[meta.pattern]:
        raise _Refuse("OPPORTUNITY_SOURCE_NOT_ALLOWED")
    pending = req.get("depends_on_pending_user_tx", False)
    if type(pending) is not bool:
        raise _Refuse("INVALID_DEPENDS_ON_PENDING_USER_TX")
    if pending:
        raise _Refuse("FRONT_RUN_FORBIDDEN")


def _soft(meta: _Meta, fn: Callable[[], Any], fallback: Any) -> Any:
    """Strict for entries; for a risk reduction a bad advisory field becomes a warning and `fallback`."""
    try:
        return fn()
    except _Refuse as r:
        if not meta.risk_reduction:
            raise
        meta.warnings.append(f"{r.codes[0]}_IGNORED_FOR_RISK_REDUCTION")
        return fallback


def _costs(req: Mapping, meta: _Meta) -> Tuple[int, int, int]:
    return tuple(_soft(meta, lambda k=k: _int(req, k, hi=_COST_MAX), 0)            # type: ignore[return-value]
                 for k in ("gas_cost_units", "priority_tip_units", "safety_margin_units"))


def _freshness(req: Mapping, meta: _Meta, key: str, reasons: List[str], max_age_key: str = "max_quote_age_ms") -> None:
    """A quote or oracle time against the caller's clock: stale or future is a refusal for entries and a warning for risk reductions."""
    chain_max = CHAINS[meta.chain]["max_quote_age_ms"] if max_age_key == "max_quote_age_ms" else 2_000
    try:
        max_age = _int(req, max_age_key, lo=1, hi=max(chain_max, 1), default=chain_max)
        ts = _int(req, key, lo=0, hi=_I64_MAX)
    except _Refuse as r:
        if meta.risk_reduction:
            meta.warnings.append(f"{r.codes[0]}_IGNORED_FOR_RISK_REDUCTION")
            return
        raise
    if ts > meta.now_ms:
        code = f"FUTURE_{_key(key)}"
    elif meta.now_ms - ts > max_age:
        code = f"STALE_{_key(key)}"
    else:
        return
    if meta.risk_reduction:
        meta.warnings.append(f"{code}_IGNORED_FOR_RISK_REDUCTION")
    else:
        reasons.append(code)


def _throttle(req: Mapping, meta: _Meta, reasons: List[str]) -> None:
    try:
        remaining = _int(req, "entry_throttle_remaining", lo=0, hi=_U64_MAX, default=1)
    except _Refuse as r:
        if meta.risk_reduction:
            meta.warnings.append(f"{r.codes[0]}_IGNORED_FOR_RISK_REDUCTION")
            return
        raise
    if remaining == 0:
        if meta.risk_reduction:
            meta.warnings.append("ENTRY_THROTTLE_EXHAUSTED_IGNORED_FOR_RISK_REDUCTION")
        else:
            reasons.append("ENTRY_THROTTLE_EXHAUSTED")


def _gas(req: Mapping, meta: _Meta, reasons: List[str]) -> int:
    gas_used = _soft(meta, lambda: _int(req, "gas_used", lo=1, hi=_U64_MAX), 0)
    spec = CHAINS[meta.chain]
    cap = spec["tx_gas_cap"]
    if cap is not None and gas_used > cap:
        if spec["hard_cap"]:
            reasons.append("TX_EXCEEDS_PROTOCOL_GAS_LIMIT")
            if meta.risk_reduction:
                reasons.append("ESCALATE_REDUCE_ONLY_HALT_FLATTEN")
        elif meta.risk_reduction:
            meta.warnings.append("HYPEREVM_SMALL_BLOCK_GAS_CAP_EXCEEDED_ROUTES_TO_BIG_BLOCK")
        else:
            reasons.append("HYPEREVM_SMALL_BLOCK_GAS_CAP")
    return gas_used


def _risk_triggers(req: Mapping, meta: _Meta, yield_ref_bps: Optional[Decimal], reasons: List[str],
                   lenient: bool) -> List[str]:
    """R2 box stress, jump-rate borrow spike, borrow above yield and the 5-sigma depeg guard, from optional telemetry.
    Bad telemetry refuses an entry, and is a warning when `lenient` (a risk reduction must never wait on it)."""
    out: List[str] = []

    def guarded(fn: Callable[[], None]) -> None:
        try:
            fn()
        except _Refuse as r:
            if lenient:
                meta.warnings.append(f"{r.codes[0]}_IGNORED_FOR_RISK_REDUCTION")
            else:
                reasons.append(r.codes[0])

    def r2() -> None:
        if "box_stress_bp" in req:
            stress = _dec(req, "box_stress_bp", lo=Decimal(-10_000), hi=Decimal(100_000))
            if stress >= R2_CRISIS_BP:
                out.append("R2_BOX_CRISIS")
            elif stress >= R2_STRESS_BP:
                out.append("R2_BOX_STRESS")

    def jump() -> None:
        if "utilization_bps" in req or "kink_bps" in req:
            util = _dec(req, "utilization_bps", lo=Decimal(0), hi=Decimal(_BPS))
            kink = _dec(req, "kink_bps", lo=Decimal(0), hi=Decimal(_BPS))
            if util > kink:
                out.append("JUMP_RATE_BORROW_SPIKE")
        if "borrow_apy_bps" in req and yield_ref_bps is not None:
            if _dec(req, "borrow_apy_bps", lo=Decimal(0), hi=Decimal(1_000_000)) > yield_ref_bps:
                out.append("BORROW_ABOVE_YIELD")

    def depeg() -> None:
        if "depeg" in req:
            dp = _mapping(req, "depeg")
            peg = _dec(dp, "peg_price", lo=Decimal(0), lo_open=True)
            obs = _dec(dp, "observed_price", lo=Decimal(0), lo_open=True)
            sigma = _dec(dp, "sigma", lo=Decimal(0), lo_open=True)
            if abs(_frac(obs) - _frac(peg)) >= _frac(DEPEG_SIGMA_GUARD) * _frac(sigma):
                out.append("DEPEG_5_SIGMA")

    for fn in (r2, jump, depeg):
        guarded(fn)
    return out


_RISK_TRIGGERS = ("R2_BOX_STRESS", "R2_BOX_CRISIS", "JUMP_RATE_BORROW_SPIKE", "BORROW_ABOVE_YIELD", "DEPEG_5_SIGMA")


def _revert_gate(run: _Run, gross: int, fee: int, gas: int, tip: int, safety: int) -> Dict[str, Any]:
    """gross_profit > flash_fee + gas_cost + priority_tip + safety_margin, exact ints, cross-checked by the integer kernel."""
    required = fee + gas + tip + safety
    exact = gross > required
    passed, net = run.call("speed_stack.jito_ev", _cb.fast_jito_ev_lamports, gross - fee, tip, gas, 0, safety)
    if net == _cb.JITO_EV_INVALID:
        raise _Refuse("REVERT_GATE_KERNEL_INVALID")
    if bool(passed) is not exact or net != gross - fee - gas - tip:
        raise _Refuse("REVERT_GATE_PARITY_MISMATCH")
    return {
        "rule": "gross_profit > flash_fee + gas_cost + priority_tip + safety_margin",
        "passed": exact,
        "gross_profit_units": str(gross),
        "flash_fee_units": str(fee),
        "gas_cost_units": str(gas),
        "priority_tip_units": str(tip),
        "safety_margin_units": str(safety),
        "required_units": str(required),
        "net_profit_units": str(net),
        "margin_over_required_units": str(gross - required),
        "kernel": "speed_stack.jito_ev",
    }


def _economics(principal: int, fee: int, gross: int, gate: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    out = {
        "principal_units": str(principal),
        "flash_fee_units": str(fee),
        "gross_profit_units": str(gross),
        "net_profit_units": gate["net_profit_units"],
        "revert_gate": gate,
        "loss_if_gate_fails_units": "0",
    }
    out.update(extra)
    return out


def _out(meta: _Meta, run: _Run, verdict: str, reasons: Sequence[str], *, economics: Optional[Dict[str, Any]] = None,
         detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    d = dict(detail or {})
    if run.kernel_message is not None and verdict in (VERDICT_REVERT, VERDICT_REFUSED):
        d.setdefault("kernel_message", run.kernel_message)
    return {
        "pattern": meta.pattern,
        "scenario_id": meta.scenario_id,
        "chain": meta.chain,
        "chain_family": meta.family,
        "lender": meta.lender,
        "protocol": meta.protocol,
        "verdict": verdict,
        "reasons": sorted(set(reasons)),
        "warnings": sorted(set(meta.warnings)),
        "is_risk_reduction": meta.risk_reduction,
        "directional_capital_units": "0",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "economics": economics,
        "detail": d,
        "runtime": run.runtime(),
    }


def _guarded(pattern: str, body: Callable[[_Meta, _Run], Dict[str, Any]]) -> Dict[str, Any]:
    meta, run = _Meta(pattern), _Run()
    try:
        return body(meta, run)
    except _Refuse as r:
        return _out(meta, run, VERDICT_REFUSED, r.codes)
    except Exception:                                   # fail closed: an evaluator never raises
        return _out(meta, run, VERDICT_REFUSED, ("INTERNAL_ERROR_FAIL_CLOSED",))


def _argmax_int(f: Callable[[int], Optional[int]], lo: int, hi: int) -> Tuple[Optional[int], Optional[int], int]:
    """(x, f(x)) maximising an integer function on [lo, hi]: a discrete golden-section search with None as minus
    infinity (infeasibility grows with size), then every point of the last small bracket and both ends. Ties go
    to the smaller x."""
    cache: Dict[int, Optional[int]] = {}

    def g(x: int) -> Optional[int]:
        if x not in cache:
            cache[x] = f(x)
        return cache[x]

    a, b, rounds = lo, hi, 0
    while b - a > 4 and rounds < _SEARCH_MAX_ROUNDS:
        rounds += 1
        m1 = a + (b - a) * 382 // 1000
        m2 = max(a + (b - a) * 618 // 1000, m1 + 1)
        v1, v2 = g(m1), g(m2)
        if v2 is None:
            b = m2 if v1 is not None else m1
        elif v1 is None or v2 > v1:
            a = m1
        else:
            b = m2
    best_x, best_v = None, None
    for x in [*range(a, b + 1), lo, hi]:
        v = g(x)
        if v is not None and (best_v is None or v > best_v or (v == best_v and x < best_x)):
            best_x, best_v = x, v
    return best_x, best_v, len(cache)


def _max_repayable(out: int, terms: _Terms, cap: int) -> int:
    """The largest x <= cap with x + flash_fee(x) <= out (both sides exact ints; x + fee(x) is increasing)."""
    lo, hi = 0, min(cap, out)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if mid + terms.fee(mid) <= out:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _reduce(run: _Run, hop: Dict[str, Any], terms: _Terms, coll: int, debt: int, p_units: Fraction, lt_bps: int,
            sell_requested: int) -> Dict[str, Any]:
    """One-tx deleverage or unwind: borrow X, repay X of debt, withdraw S, sell S, repay X + fee. Solvent when the
    withdrawal leaves HF >= 1 (or no debt) and residual equity >= 0; an insolvent size is halved up to 10 times."""
    sell, halvings, last = sell_requested, 0, None
    while True:
        out = _try_quote(run, hop, sell) if sell > 0 else None
        if out is not None:
            repay = _max_repayable(out, terms, debt)
            fee = terms.fee(repay)
            surplus = out - repay - fee
            coll_after, debt_after = coll - sell, debt - repay
            value_after = coll_after * p_units
            equity_after = value_after + surplus - debt_after
            hf_after = None if debt_after == 0 else value_after * lt_bps / (debt_after * _BPS)
            hf_before = coll * p_units * lt_bps / (debt * _BPS)
            solvent = repay > 0 and equity_after >= 0 and (hf_after is None or hf_after >= 1)
            last = {
                "sell_units": sell, "proceeds_units": out, "repay_units": repay, "flash_fee_units": fee, "surplus_units": surplus,
                "collateral_after_units": coll_after, "debt_after_units": debt_after, "equity_after": equity_after,
                "hf_after": hf_after, "solvent": solvent, "halvings": halvings,
                "health_improves": hf_after is None or hf_after >= hf_before,
            }
            if solvent:
                return last
        if halvings >= MAX_PARTIAL_HALVINGS or sell <= 1:
            return last or {"sell_units": sell, "solvent": False, "halvings": halvings}
        sell //= 2
        halvings += 1


def _reduction_payload(r: Dict[str, Any], requested: int) -> Dict[str, Any]:
    hf = r.get("hf_after")
    return {
        "requested_sell_units": str(requested),
        "executed_sell_units": str(r["sell_units"]),
        "partial_halvings": r["halvings"],
        "proceeds_units": str(r.get("proceeds_units", 0)),
        "repay_units": str(r.get("repay_units", 0)),
        "surplus_to_owner_units": str(r.get("surplus_units", 0)),
        "collateral_after_units": str(r.get("collateral_after_units", 0)),
        "debt_after_units": str(r.get("debt_after_units", 0)),
        "residual_equity_after_units": _dfr(r["equity_after"], 6) if "equity_after" in r else None,
        "health_factor_after": "NO_DEBT" if hf is None and r.get("solvent") else (_dfr(hf, 12) if hf is not None else None),
        "health_factor_improves": r.get("health_improves"),
    }


def _reduction_warnings(meta: _Meta, r: Dict[str, Any]) -> None:
    """A solvent reduction is never blocked; one that leaves a lower health factor is flagged for the owner."""
    if r.get("solvent") and r.get("health_improves") is False:
        meta.warnings.append("DELEVERAGE_LOWERS_HEALTH_FACTOR")


def _solvency_gate(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"rule": "flash principal + fee repaid from the tx's own proceeds, HF after withdrawal >= 1, residual equity >= 0",
            "passed": bool(r.get("solvent"))}


# ------------------------------------------------------------------------------------------------ FL01
def _solana_prescreen(run: _Run, hops: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The Q64 fee-adjusted spot product of a CPMM / CLMM cycle (None when a hop is not one, or a field is not an int)."""
    rows = []
    for h in hops:
        if h["kind"] == "cpmm":
            rin, rout, num, den = (h.get(k) for k in ("reserve_in", "reserve_out", "fee_num", "fee_den"))
            if not all(type(v) is int and v > 0 for v in (rin, rout, den)) or type(num) is not int:
                return None
            rows.append(((rout << 64) // rin, num, den))
        elif h["kind"] == "clmm":
            s, fee_ppm, a_to_b = h.get("sqrt_price_x64"), h.get("fee_ppm"), h.get("a_to_b")
            if type(s) is not int or s <= 0 or type(fee_ppm) is not int or type(a_to_b) is not bool:
                return None
            rows.append((((s * s) >> 64) if a_to_b else ((1 << 192) // (s * s)), fee_ppm, 1_000_000))
        else:
            return None
    if any(p == 0 or p > _U128_MAX for p, _, _ in rows):
        return None
    try:
        r = run.call("solana_amm.cycle_prescreen", _cb.fast_cycle_fee_prescreen, rows)
    except ValueError as exc:
        run.note_error(exc)
        return None
    return {"passed": r["passed"] is True, "product_q64": str(r["product_q64"])}


def evaluate_fl01_multi_dex_arb(req: Mapping, *, now_ms: int) -> Dict[str, Any]:
    def body(meta: _Meta, run: _Run) -> Dict[str, Any]:
        _start(meta, req, now_ms)
        terms = _flash_terms(req, meta.chain)
        meta.lender = terms.lender
        raw = _get(req, "hops")
        if type(raw) not in (list, tuple) or not 2 <= len(raw) <= 4:
            raise _Refuse("INVALID_HOPS")
        hops = [_clean_hop(h, meta.chain) for h in raw]
        borrow_max = _int(req, "borrow_max", lo=1, hi=_U64_MAX)
        borrow_min = _int(req, "borrow_min", lo=0, hi=borrow_max, default=0)
        gas, tip, safety = _costs(req, meta)
        reasons: List[str] = []
        gas_used = _gas(req, meta, reasons)
        _freshness(req, meta, "quote_ts_ms", reasons)
        _throttle(req, meta, reasons)
        if reasons:
            return _out(meta, run, VERDICT_REFUSED, reasons)
        detail: Dict[str, Any] = {"hop_kinds": [h["kind"] for h in hops], "flash_terms": terms.describe(), "gas_used": str(gas_used)}
        solana = CHAINS[meta.chain]["kernel_set"] == "solana_amm"
        try:
            if solana:
                pre = _solana_prescreen(run, hops)
                detail["prescreen"] = pre or {"used": False}
                if pre is not None and not pre["passed"]:
                    return _out(meta, run, VERDICT_REVERT, ("PRESCREEN_NO_POSITIVE_CYCLE",), detail=detail)
                r = run.call("solana_amm.cycle_borrow", _cb.fast_optimal_cycle_borrow, hops, terms.num, terms.den, borrow_max,
                             borrow_min=borrow_min, flash_referral_bps=terms.referral_bps)
            else:
                r = run.call("multichain_amm.cycle_borrow", _cb.fast_optimal_multichain_cycle_borrow, hops, terms.num, terms.den,
                             borrow_max, borrow_min=borrow_min)
        except ValueError as exc:
            run.note_error(exc)
            code = "NO_FEASIBLE_BORROW" if "no borrow in the range" in str(exc) else "KERNEL_REFUSED_CYCLE"
            return _out(meta, run, VERDICT_REVERT if code == "NO_FEASIBLE_BORROW" else VERDICT_REFUSED, (code,), detail=detail)
        except TypeError as exc:
            raise _Refuse("INVALID_HOP_ARGS") from exc
        borrow, out, fee = r["borrow"], r["amount_out"], r["flash_fee"]
        if not all(type(v) is int and v >= 0 for v in (borrow, out, fee)):
            raise _Refuse("KERNEL_INVALID_OUTPUT")
        detail["search_evaluations"] = r.get("evaluations")
        if solana:
            cf = r.get("closed_form_borrow")
            detail["closed_form_borrow"] = None if cf is None else str(cf)
        if borrow == 0:
            gate = _revert_gate(run, 0, 0, gas, tip, safety)
            return _out(meta, run, VERDICT_REVERT, ("ZERO_OPTIMAL_BORROW", "ATOMIC_REVERT_GATE_FAILED"),
                        economics=_economics(0, 0, 0, gate), detail=detail)
        amount = borrow
        legs = []
        for h in hops:
            nxt = _quote(run, h, amount, "CYCLE_REPRICE_REFUSED")
            legs.append({"kind": h["kind"], "amount_in_units": str(amount), "amount_out_units": str(nxt)})
            amount = nxt
        if amount != out:
            raise _Refuse("CYCLE_REPRICE_PARITY_MISMATCH")
        if fee != terms.fee(borrow):
            raise _Refuse("FLASH_FEE_PARITY_MISMATCH")
        detail["legs"] = legs
        gross = out - borrow
        gate = _revert_gate(run, gross, fee, gas, tip, safety)
        verdict = VERDICT_EXECUTE if gate["passed"] else VERDICT_REVERT
        reasons = ["ATOMIC_REVERT_GATE_PASSED"] if gate["passed"] else ["ATOMIC_REVERT_GATE_FAILED"]
        return _out(meta, run, verdict, reasons, economics=_economics(borrow, fee, gross, gate, amount_out_units=str(out)),
                    detail=detail)

    return _guarded(PATTERN_FL01, body)


# ------------------------------------------------------------------------------------------------ FL02
def _liquidation_terms(model: str, pos: Mapping, coll_value: Fraction, debt: int) -> Optional[Dict[str, Any]]:
    """The liquidation in force (mode, seize multiplier, close factor) or None when the position is healthy."""
    if model in ("AAVE", "GENERIC", "EULER_EVC"):
        lt = _int(pos, "liquidation_threshold_bps", lo=1, hi=_BPS)
        hf = coll_value * lt / (debt * _BPS)
        if hf >= 1:
            return {"mode": "HEALTHY", "hf": hf}
        if model == "AAVE":
            bonus = _int(pos, "liquidation_bonus_bps", lo=1, hi=2_500)
            cf = 5_000 if hf >= AAVE_CLOSE_FACTOR_HF_THRESHOLD else _BPS
            mult = Fraction(_BPS + bonus, _BPS)
        elif model == "GENERIC":
            bonus = _int(pos, "liquidation_bonus_bps", lo=1, hi=2_500)
            cf = _int(pos, "close_factor_bps", lo=1, hi=_BPS)
            mult = Fraction(_BPS + bonus, _BPS)
        else:
            max_discount = _int(pos, "max_discount_bps", lo=1, hi=2_000)
            discount = min(Fraction(max_discount), (1 - hf) * _BPS)
            cf, mult = _BPS, Fraction(_BPS) / (_BPS - discount)
        return {"mode": "LIQUIDATION", "hf": hf, "close_factor": Fraction(cf, _BPS), "mult": mult}
    if model == "MORPHO":
        lltv = _int(pos, "lltv_bps", lo=1, hi=_BPS - 1)
        hf = coll_value * lltv / (debt * _BPS)
        if hf < 1:
            lif = min(MORPHO_MAX_LIF, 1 / (MORPHO_LIF_CURSOR * Fraction(lltv, _BPS) + 1 - MORPHO_LIF_CURSOR))
            return {"mode": "LIQUIDATION", "hf": hf, "close_factor": Fraction(1), "mult": lif}
        if "preliq" not in pos:
            return {"mode": "HEALTHY", "hf": hf}
        pre = _mapping(pos, "preliq")
        pre_lltv = _int(pre, "pre_lltv_bps", lo=1, hi=lltv - 1)
        lcf1, lcf2 = _int(pre, "pre_lcf_1_bps", lo=1, hi=_BPS), _int(pre, "pre_lcf_2_bps", lo=1, hi=_BPS)
        lif1, lif2 = _int(pre, "pre_lif_1_bps", lo=_BPS, hi=2 * _BPS), _int(pre, "pre_lif_2_bps", lo=_BPS, hi=2 * _BPS)
        if lcf1 > lcf2 or lif1 > lif2 or lif2 * lltv > _BPS * _BPS:
            raise _Refuse("INVALID_PRELIQ_PARAMS")
        ltv = Fraction(debt) / coll_value
        if ltv * _BPS <= pre_lltv:
            return {"mode": "HEALTHY", "hf": hf}
        q = (ltv * _BPS - pre_lltv) / (lltv - pre_lltv)
        return {"mode": "PRELIQUIDATION", "hf": hf, "close_factor": (lcf1 + q * (lcf2 - lcf1)) / _BPS,
                "mult": (lif1 + q * (lif2 - lif1)) / _BPS, "requires_borrower_opt_in": True}
    raise _Refuse("UNKNOWN_LIQUIDATION_MODEL")


def evaluate_fl02_flash_liquidation(req: Mapping, *, now_ms: int) -> Dict[str, Any]:
    def body(meta: _Meta, run: _Run) -> Dict[str, Any]:
        _start(meta, req, now_ms)
        protocol = _get(req, "protocol")
        if _is_drift(protocol):
            raise _Refuse("DRIFT_PROTOCOL_HARD_BLOCKED")
        if type(protocol) is not str or protocol not in LIQUIDATION_PROTOCOLS:
            raise _Refuse("UNKNOWN_LIQUIDATION_PROTOCOL")
        spec = LIQUIDATION_PROTOCOLS[protocol]
        if meta.chain not in spec["chains"]:
            raise _Refuse("PROTOCOL_NOT_ON_CHAIN")
        meta.protocol, model = protocol, spec["model"]
        terms = _NO_FLASH if model == "LIQUITY_V2_SP" else _flash_terms(req, meta.chain)
        meta.lender = terms.lender
        pos = _mapping(req, "position")
        coll = _int(pos, "collateral_units", lo=1)
        debt = _int(pos, "debt_units", lo=1)
        price = _dec(pos, "collateral_price", lo=Decimal(0), lo_open=True)
        p_units = _units_price(price, _int(pos, "collateral_decimals", hi=36), _int(pos, "debt_decimals", hi=36))
        hop = _clean_hop(_get(req, "swap_hop"), meta.chain)
        gas, tip, safety = _costs(req, meta)
        reasons: List[str] = []
        gas_used = _gas(req, meta, reasons)
        _freshness(req, meta, "quote_ts_ms", reasons)
        _freshness(req, meta, "oracle_ts_ms", reasons)
        _throttle(req, meta, reasons)
        if reasons:
            return _out(meta, run, VERDICT_REFUSED, reasons)
        coll_value = coll * p_units
        detail: Dict[str, Any] = {"model": model, "flash_terms": terms.describe(), "gas_used": str(gas_used),
                                  "collateral_value_debt_units": _dfr(coll_value, 6)}
        if model == "LIQUITY_V2_SP":
            mcr = _int(pos, "mcr_bps", lo=_BPS, hi=3 * _BPS)
            icr = coll_value / debt
            detail.update(icr=_dfr(icr, 12), mcr_bps=mcr, mode="LIQUIDATION" if icr * _BPS < mcr else "HEALTHY")
            if icr * _BPS >= mcr:
                return _out(meta, run, VERDICT_NO_ACTION, ("POSITION_HEALTHY",), detail=detail)
            comp_bps = _int(pos, "coll_gas_comp_bps", lo=0, hi=_BPS, default=50)
            cap = _int(pos, "coll_gas_comp_cap_units", lo=0, default=_U128_MAX)
            fixed = _int(pos, "fixed_gas_comp_out_units", lo=0, default=0)
            reward = min(coll * comp_bps // _BPS, cap)
            proceeds = (_quote(run, hop, reward) if reward > 0 else 0) + fixed
            detail.update(reward_collateral_units=str(reward), stability_pool_absorbs_debt=True,
                          note="Liquity V2 normal mode: the stability pool absorbs the debt; no flash loan is needed")
            gate = _revert_gate(run, proceeds, 0, gas, tip, safety)
            verdict = VERDICT_EXECUTE if gate["passed"] else VERDICT_REVERT
            return _out(meta, run, verdict, ["ATOMIC_REVERT_GATE_PASSED" if gate["passed"] else "ATOMIC_REVERT_GATE_FAILED"],
                        economics=_economics(0, 0, proceeds, gate, proceeds_units=str(proceeds)), detail=detail)
        liq = _liquidation_terms(model, pos, coll_value, debt)
        detail.update(mode=liq["mode"], health_factor=_dfr(liq["hf"], 12))
        if liq["mode"] == "HEALTHY":
            return _out(meta, run, VERDICT_NO_ACTION, ("POSITION_HEALTHY",), detail=detail)
        mult = liq["mult"]
        max_repay = min(debt, _floor(debt * liq["close_factor"]), _floor(coll * p_units / mult))
        user_cap = _int(req, "repay_max_units", lo=1, default=_U128_MAX)
        max_repay = min(max_repay, user_cap)
        detail.update(close_factor=_dfr(liq["close_factor"], 6), seize_multiplier=_dfr(mult, 8), max_repay_units=str(max_repay))
        if liq.get("requires_borrower_opt_in"):
            detail["requires_borrower_opt_in"] = True
        if max_repay < 1:
            return _out(meta, run, VERDICT_NO_ACTION, ("REPAY_BELOW_ONE_UNIT",), detail=detail)

        def profit(x: int) -> Optional[int]:
            seized = _floor(x * mult / p_units)
            if seized <= 0 or seized > coll:
                return None
            out = _try_quote(run, hop, seized)
            return None if out is None else out - x - terms.fee(x)

        repay, _, evals = _argmax_int(profit, 1, max_repay)
        detail["search_evaluations"] = evals
        if repay is None:
            return _out(meta, run, VERDICT_REVERT, ("NO_FEASIBLE_REPAY",), detail=detail)
        seized = _floor(repay * mult / p_units)
        proceeds = _quote(run, hop, seized)
        fee = terms.fee(repay)
        detail.update(repay_units=str(repay), seized_collateral_units=str(seized), proceeds_units=str(proceeds))
        gross = proceeds - repay
        gate = _revert_gate(run, gross, fee, gas, tip, safety)
        verdict = VERDICT_EXECUTE if gate["passed"] else VERDICT_REVERT
        return _out(meta, run, verdict, ["ATOMIC_REVERT_GATE_PASSED" if gate["passed"] else "ATOMIC_REVERT_GATE_FAILED"],
                    economics=_economics(repay, fee, gross, gate, proceeds_units=str(proceeds)), detail=detail)

    return _guarded(PATTERN_FL02, body)


# ------------------------------------------------------------------------------------------------ FL03
def evaluate_fl03_collateral_rotation(req: Mapping, *, now_ms: int) -> Dict[str, Any]:
    def body(meta: _Meta, run: _Run) -> Dict[str, Any]:
        _start(meta, req, now_ms)
        mode = _enum(req, "mode", ("ROTATE", "DELEVERAGE"))
        explicit = _bool(req, "is_risk_reduction", default=False)
        terms = _flash_terms(req, meta.chain)
        meta.lender = terms.lender
        pos = _mapping(req, "position")
        from_asset = _asset(pos, "collateral_asset")
        coll = _int(pos, "collateral_units", lo=1)
        debt = _int(pos, "debt_units", lo=0)
        ddec = _int(pos, "debt_decimals", hi=36)
        p_from = _units_price(_dec(pos, "collateral_price", lo=Decimal(0), lo_open=True), _int(pos, "collateral_decimals", hi=36), ddec)
        lt_from = _int(pos, "liquidation_threshold_bps", lo=1, hi=_BPS)
        hop = _clean_hop(_get(req, "swap_hop"), meta.chain)
        reasons: List[str] = []
        meta.risk_reduction = explicit or mode == "DELEVERAGE"
        try:
            yield_from: Optional[Decimal] = _dec(req, "yield_from_apy_bps", lo=Decimal(-100_000), hi=Decimal(1_000_000),
                                                 default="0")
        except _Refuse as r:                             # decided below, once the risk triggers are known
            yield_from = None
            reasons.append(r.codes[0])
        triggers = _risk_triggers(req, meta, yield_from, reasons, lenient=meta.risk_reduction)
        if any(t in _RISK_TRIGGERS for t in triggers):
            meta.risk_reduction = True
        if meta.risk_reduction:
            for code in [r for r in reasons if r.startswith(("INVALID_", "OUT_OF_RANGE_", "MISSING_"))]:
                reasons.remove(code)
                meta.warnings.append(f"{code}_IGNORED_FOR_RISK_REDUCTION")
        gas, tip, safety = _costs(req, meta)
        hf_now = None if debt == 0 else coll * p_from * lt_from / (debt * _BPS)
        detail: Dict[str, Any] = {"mode": mode, "triggers": sorted(set(triggers)), "collateral_asset": from_asset,
                                  "flash_terms": terms.describe(),
                                  "health_factor_before": "NO_DEBT" if hf_now is None else _dfr(hf_now, 12)}
        if mode == "DELEVERAGE":
            frac_bps = _int(req, "deleverage_fraction_bps", lo=1, hi=_BPS, default=_BPS)
            gas_used = _gas(req, meta, reasons)
            _freshness(req, meta, "quote_ts_ms", reasons)
            _throttle(req, meta, reasons)
            if reasons:
                return _out(meta, run, VERDICT_REFUSED, reasons, detail=detail)
            if debt == 0:
                return _out(meta, run, VERDICT_NO_ACTION, ("NO_DEBT_TO_REDUCE",), detail=detail)
            requested = coll * frac_bps // _BPS
            r = _reduce(run, hop, terms, coll, debt, p_from, lt_from, requested)
            detail.update(_reduction_payload(r, requested), gas_used=str(gas_used))
            _reduction_warnings(meta, r)
            gate = _solvency_gate(r)
            if not gate["passed"]:
                return _out(meta, run, VERDICT_REVERT, ("ATOMIC_SOLVENCY_FAILED", "ESCALATE_REDUCE_ONLY_HALT_FLATTEN"),
                            economics={"solvency_gate": gate}, detail=detail)
            reason = "PARTIAL_DELEVERAGE_SOLVENT" if r["halvings"] else "DELEVERAGE_SOLVENT"
            return _out(meta, run, VERDICT_EXECUTE, (reason, "RISK_REDUCTION_IMMUNITY"),
                        economics={"principal_units": str(r["repay_units"]), "flash_fee_units": str(r["flash_fee_units"]),
                                   "solvency_gate": gate, "gas_cost_units": str(gas), "priority_tip_units": str(tip)},
                        detail=detail)
        to_asset = _asset(pos, "target_asset", ROTATION_ASSETS)
        if from_asset not in ROTATION_ASSETS or to_asset == from_asset:
            raise _Refuse("INVALID_ROTATION_PAIR")
        p_to = _units_price(_dec(pos, "target_price", lo=Decimal(0), lo_open=True), _int(pos, "target_decimals", hi=36), ddec)
        lt_to = _int(pos, "target_liquidation_threshold_bps", lo=1, hi=_BPS)
        max_ltv_to = _int(pos, "target_max_ltv_bps", lo=1, hi=lt_to)
        yield_to = _soft(meta, lambda: _dec(req, "yield_to_apy_bps", lo=Decimal(-100_000), hi=Decimal(1_000_000), default="0"),
                         None)
        hurdle = _soft(meta, lambda: _dec(req, "rotation_hurdle_bps", lo=Decimal(0), hi=Decimal(100_000), default="50"), None)
        flip = None not in (yield_to, yield_from, hurdle) and yield_to - yield_from > hurdle
        if flip:
            triggers.append("YIELD_SPREAD_FLIP")
        detail.update(target_asset=to_asset, triggers=sorted(set(triggers)))
        gas_used = _gas(req, meta, reasons)
        _freshness(req, meta, "quote_ts_ms", reasons)
        _throttle(req, meta, reasons)
        if reasons:
            return _out(meta, run, VERDICT_REFUSED, reasons, detail=detail)
        if not meta.risk_reduction and not flip:
            return _out(meta, run, VERDICT_NO_ACTION, ("NO_ROTATION_TRIGGER",), detail=detail)
        out_to = _try_quote(run, hop, coll)
        if out_to is None:
            return _out(meta, run, VERDICT_REVERT, ("ROTATION_ROUTE_REFUSED_OR_PARTIAL", "ESCALATE_REDUCE_ONLY_HALT_FLATTEN"
                                                    if meta.risk_reduction else "ATOMIC_REVERT_GATE_FAILED"), detail=detail)
        fee = terms.fee(debt)
        new_debt = debt + fee
        v_from, v_to = coll * p_from, out_to * p_to
        hf_new = None if new_debt == 0 else v_to * lt_to / (new_debt * _BPS)
        equity_new = v_to - new_debt
        borrow_ok = new_debt <= v_to * max_ltv_to / _BPS
        solvent = equity_new >= 0 and borrow_ok and (hf_new is None or hf_new >= 1)
        detail.update(gas_used=str(gas_used), target_units=str(out_to), new_debt_units=str(new_debt),
                      health_factor_after="NO_DEBT" if hf_new is None else _dfr(hf_new, 12),
                      residual_equity_after_units=_dfr(equity_new, 6), reborrow_within_max_ltv=borrow_ok,
                      swap_value_loss_units=_dfr(v_from - v_to, 6))
        solvency = {"rule": "re-borrow of debt + fee within max LTV, HF after >= 1, residual equity >= 0", "passed": solvent}
        if meta.risk_reduction:
            if not solvent:
                return _out(meta, run, VERDICT_REVERT, ("ATOMIC_SOLVENCY_FAILED", "ESCALATE_REDUCE_ONLY_HALT_FLATTEN"),
                            economics={"solvency_gate": solvency}, detail=detail)
            return _out(meta, run, VERDICT_EXECUTE, ("ROTATION_SOLVENT", "RISK_REDUCTION_IMMUNITY"),
                        economics={"principal_units": str(debt), "flash_fee_units": str(fee), "solvency_gate": solvency,
                                   "gas_cost_units": str(gas), "priority_tip_units": str(tip)}, detail=detail)
        hf_floor = _frac(_dec(req, "hf_floor", lo=Decimal(1), hi=Decimal(10), default="1.10"))
        if not solvent or (hf_new is not None and hf_new < hf_floor):
            return _out(meta, run, VERDICT_REVERT, ("ROTATION_BELOW_HF_FLOOR_OR_INSOLVENT",),
                        economics={"solvency_gate": solvency}, detail=detail)
        horizon = _int(req, "horizon_days", lo=1, hi=3_650, default=30)
        benefit = _floor(v_to * _frac(yield_to - yield_from) * horizon / (_BPS * 365))
        swap_loss = _ceil(v_from - v_to)
        gross = benefit - swap_loss
        detail.update(horizon_days=horizon, yield_benefit_units=str(benefit))
        gate = _revert_gate(run, gross, fee, gas, tip, safety)
        verdict = VERDICT_EXECUTE if gate["passed"] else VERDICT_REVERT
        return _out(meta, run, verdict, ["ATOMIC_REVERT_GATE_PASSED" if gate["passed"] else "ATOMIC_REVERT_GATE_FAILED"],
                    economics=_economics(debt, fee, gross, gate, solvency_gate=solvency), detail=detail)

    return _guarded(PATTERN_FL03, body)


# ------------------------------------------------------------------------------------------------ FL04
def _iterative_rounds(leverage: Fraction, ltv: Fraction) -> Optional[int]:
    """Borrow-swap-supply rounds a manual loop needs: the least n with (1 - ltv^(n+1)) / (1 - ltv) >= leverage."""
    power = ltv
    for n in range(1, 65):
        power *= ltv
        if (1 - power) / (1 - ltv) >= leverage:
            return n
    return None


def evaluate_fl04_yield_loop(req: Mapping, *, now_ms: int) -> Dict[str, Any]:
    def body(meta: _Meta, run: _Run) -> Dict[str, Any]:
        _start(meta, req, now_ms)
        mode = _enum(req, "mode", ("ENTER", "UNWIND"))
        meta.risk_reduction = mode == "UNWIND"
        terms = _flash_terms(req, meta.chain)
        meta.lender = terms.lender
        coll_asset, debt_asset = _asset(req, "collateral_asset"), _asset(req, "debt_asset")
        if ASSET_FAMILY[coll_asset] != ASSET_FAMILY[debt_asset] or coll_asset == debt_asset:
            raise _Refuse("NOT_DELTA_NEUTRAL_PAIR")
        cdec, ddec = _int(req, "collateral_decimals", hi=36), _int(req, "debt_decimals", hi=36)
        p_units = _units_price(_dec(req, "collateral_price", lo=Decimal(0), lo_open=True), cdec, ddec)
        lt = _int(req, "liquidation_threshold_bps", lo=1, hi=_BPS)
        hop = _clean_hop(_get(req, "swap_hop"), meta.chain)
        gas, tip, safety = _costs(req, meta)
        yield_apy = _soft(meta, lambda: _dec(req, "yield_apy_bps", lo=Decimal(-100_000), hi=Decimal(1_000_000)), None)
        reasons: List[str] = []
        detail: Dict[str, Any] = {"mode": mode, "pair": f"{coll_asset}/{debt_asset}", "family": ASSET_FAMILY[coll_asset],
                                  "flash_terms": terms.describe()}
        if mode == "UNWIND":
            emergency = _soft(meta, lambda: _bool(req, "emergency_unwind", default=False), True)
            coll = _int(req, "collateral_units", lo=1)
            debt = _int(req, "debt_units", lo=1)
            triggers = _risk_triggers(req, meta, yield_apy, reasons, lenient=True)
            hf = coll * p_units * lt / (debt * _BPS)
            floor_hf = _to_dec(req.get("hf_safety_floor", "1.05"))
            if floor_hf is not None and hf < _frac(floor_hf):
                triggers.append("HF_BELOW_SAFETY_FLOOR")
            gas_used = _gas(req, meta, reasons)
            _freshness(req, meta, "quote_ts_ms", reasons)
            _throttle(req, meta, reasons)
            detail.update(emergency_unwind=emergency, triggers=sorted(set(triggers)), health_factor_before=_dfr(hf, 12),
                          gas_used=str(gas_used))
            if reasons:
                return _out(meta, run, VERDICT_REFUSED, reasons, detail=detail)
            r = _reduce(run, hop, terms, coll, debt, p_units, lt, coll)
            detail.update(_reduction_payload(r, coll))
            _reduction_warnings(meta, r)
            gate = _solvency_gate(r)
            if not gate["passed"]:
                return _out(meta, run, VERDICT_REVERT, ("ATOMIC_SOLVENCY_FAILED", "ESCALATE_REDUCE_ONLY_HALT_FLATTEN"),
                            economics={"solvency_gate": gate}, detail=detail)
            reason = "PARTIAL_UNWIND_SOLVENT" if r["halvings"] else "FULL_UNWIND_SOLVENT"
            return _out(meta, run, VERDICT_EXECUTE, (reason, "RISK_REDUCTION_IMMUNITY"),
                        economics={"principal_units": str(r["repay_units"]), "flash_fee_units": str(r["flash_fee_units"]),
                                   "solvency_gate": gate, "gas_cost_units": str(gas), "priority_tip_units": str(tip)},
                        detail=detail)
        equity = _int(req, "equity_units", lo=1)
        leverage = _frac(_dec(req, "leverage", lo=Decimal(2), hi=Decimal(5)))
        borrow_apy = _dec(req, "borrow_apy_bps", lo=Decimal(0), hi=Decimal(1_000_000))
        max_ltv = _int(req, "max_ltv_bps", lo=1, hi=lt)
        hurdle = _frac(_dec(req, "min_hurdle_bps", lo=Decimal(0), hi=Decimal(100_000), default="100"))
        hf_floor = _frac(_dec(req, "hf_floor", lo=Decimal(1), hi=Decimal(10), default="1.10"))
        horizon = _int(req, "horizon_days", lo=1, hi=3_650, default=30)
        _dec(req, "box_stress_bp", lo=Decimal(-10_000), hi=Decimal(100_000))        # a financed entry needs fresh R2 telemetry
        triggers = _risk_triggers(req, meta, yield_apy, reasons, lenient=False)
        for t in triggers:
            reasons.append(f"{t}_ENTRY_BLOCKED")
        gas_used = _gas(req, meta, reasons)
        _freshness(req, meta, "quote_ts_ms", reasons)
        _throttle(req, meta, reasons)
        detail.update(triggers=sorted(set(triggers)), gas_used=str(gas_used), target_leverage=_dfr(leverage, 4))
        if reasons:
            return _out(meta, run, VERDICT_REFUSED, reasons, detail=detail)
        flash = _floor(equity * (leverage - 1))
        fee = terms.fee(flash)
        swap_in = equity + flash
        coll_out = _try_quote(run, hop, swap_in)
        if coll_out is None:
            return _out(meta, run, VERDICT_REVERT, ("LOOP_ROUTE_REFUSED_OR_PARTIAL",), detail=detail)
        value = coll_out * p_units
        debt = flash + fee
        ltv = debt / value
        hf = value * lt / (debt * _BPS)
        lev_eff = value / (value - debt) if value > debt else None
        swap_cost = swap_in - value
        swap_cost_pos = max(swap_cost, Fraction(0))
        amort_bps = (fee + swap_cost_pos + gas + tip) / value * _BPS * Fraction(365, horizon)
        carry_bps = _frac(yield_apy) - _frac(borrow_apy) * ltv - amort_bps
        detail.update(flash_principal_units=str(flash), swap_in_units=str(swap_in), collateral_units=str(coll_out),
                      debt_after_units=str(debt), ltv=_dfr(ltv, 8), health_factor_after=_dfr(hf, 12),
                      effective_leverage=None if lev_eff is None else _dfr(lev_eff, 6), swap_cost_units=_dfr(swap_cost, 6),
                      amortised_cost_bps=_dfr(amort_bps, 4), net_carry_bps=_dfr(carry_bps, 4),
                      roe_bps=None if lev_eff is None else _dfr(carry_bps * lev_eff, 4), own_equity_units=str(equity),
                      carry_rule="yield_apy - borrow_apy * (lev - 1) / lev - amortised_flash_cost > min_hurdle_bps")
        rounds = _iterative_rounds(leverage, Fraction(max_ltv, _BPS))
        per_round = _int(req, "gas_per_loop_iteration", lo=1, hi=_U64_MAX) if "gas_per_loop_iteration" in req else 0
        detail["iterative_rounds_replaced"] = rounds
        if rounds is not None and per_round:
            detail["iterative_gas_units"] = str(rounds * per_round)
            detail["gas_savings_x"] = _dfr(Fraction(rounds * per_round, gas_used), 2)
        if ltv * _BPS > max_ltv:
            return _out(meta, run, VERDICT_REVERT, ("ATOMIC_BORROW_ABOVE_MAX_LTV_WOULD_REVERT",), detail=detail)
        if hf < hf_floor:
            return _out(meta, run, VERDICT_REVERT, ("HF_BELOW_SAFETY_FLOOR",), detail=detail)
        gross = _floor(value * (_frac(yield_apy) - _frac(borrow_apy) * ltv) * horizon / (_BPS * 365)) - _ceil(swap_cost_pos)
        gate = _revert_gate(run, gross, fee, gas, tip, safety)
        passed_hurdle = carry_bps > hurdle
        detail["hurdle_passed"] = passed_hurdle
        ok = gate["passed"] and passed_hurdle
        reasons = ["ATOMIC_REVERT_GATE_PASSED" if gate["passed"] else "ATOMIC_REVERT_GATE_FAILED"]
        if not passed_hurdle:
            reasons.append("NET_CARRY_BELOW_HURDLE")
        return _out(meta, run, VERDICT_EXECUTE if ok else VERDICT_REVERT, reasons,
                    economics=_economics(flash, fee, gross, gate, own_equity_units=str(equity)), detail=detail)

    return _guarded(PATTERN_FL04, body)


# ------------------------------------------------------------------------------------------------ FL05
def evaluate_fl05_hyperevm_corewriter(req: Mapping, *, now_ms: int) -> Dict[str, Any]:
    def body(meta: _Meta, run: _Run) -> Dict[str, Any]:
        _start(meta, req, now_ms)
        if meta.chain != "HYPEREVM":
            raise _Refuse("FL05_HYPEREVM_ONLY")
        terms = _flash_terms(req, meta.chain, FL05_LENDERS)
        meta.lender = terms.lender
        asset = _asset(req, "asset", FL05_ASSETS)
        direction = _enum(req, "direction", ("DISCOUNT", "PREMIUM"))
        mode = _enum(req, "settlement_mode", ("ATOMIC_EVM_EXIT", "COREWRITER_HEDGED_RESIDUAL"))
        if mode == "COREWRITER_HEDGED_RESIDUAL" and direction != "DISCOUNT":
            raise _Refuse("COREWRITER_MODE_DISCOUNT_ONLY")
        adec, qdec = _int(req, "asset_decimals", hi=36), _int(req, "quote_decimals", hi=36)
        mark = _dec(req, "core_mark_px", lo=Decimal(0), lo_open=True)
        min_disloc = _frac(_dec(req, "min_verified_dislocation_bps", lo=Decimal(0), hi=Decimal(5_000), default="10"))
        entry = _clean_hop(_get(req, "entry_hop"), meta.chain)
        exit_ = _clean_hop(_get(req, "exit_hop"), meta.chain)
        borrow_max = _int(req, "borrow_max", lo=1, hi=_U64_MAX)
        gas, tip, safety = _costs(req, meta)
        reasons: List[str] = []
        gas_used = _gas(req, meta, reasons)
        _freshness(req, meta, "quote_ts_ms", reasons)
        _freshness(req, meta, "core_mark_ts_ms", reasons, "max_core_mark_age_ms")
        _throttle(req, meta, reasons)
        if mode == "COREWRITER_HEDGED_RESIDUAL":
            delay = _int(req, "corewriter_delay_ms", lo=0, hi=_U64_MAX)
            if delay > MAX_COREWRITER_DELAY_MS:
                reasons.append("COREWRITER_DELAY_ABOVE_MAX")
            sigma = _dec(req, "core_sigma_1d", lo=Decimal(0), lo_open=True, hi=Decimal(5))
            z = _dec(req, "buffer_z", lo=Decimal(1), hi=Decimal(10), default="3")
            taker_bps = _dec(req, "core_taker_fee_bps", lo=Decimal(0), hi=Decimal(100), default="4.5")
        if reasons:
            return _out(meta, run, VERDICT_REFUSED, reasons)
        mark_units = _units_price(mark, adec, qdec)
        detail: Dict[str, Any] = {"asset": asset, "direction": direction, "settlement_mode": mode, "flash_terms": terms.describe(),
                                  "gas_used": str(gas_used), "core_reference": "L1 read precompile mark",
                                  "core_mark_px": format(mark, "f")}
        try:
            r = run.call("multichain_amm.cycle_borrow", _cb.fast_optimal_multichain_cycle_borrow, [entry, exit_], terms.num,
                         terms.den, borrow_max)
        except ValueError as exc:
            run.note_error(exc)
            return _out(meta, run, VERDICT_REVERT, ("NO_FEASIBLE_BORROW",), detail=detail)
        except TypeError as exc:
            raise _Refuse("INVALID_HOP_ARGS") from exc
        borrow = r["borrow"]
        if mode == "COREWRITER_HEDGED_RESIDUAL" and "borrow_units" in req:
            borrow = _int(req, "borrow_units", lo=1, hi=borrow_max)
        if type(borrow) is not int or borrow <= 0:
            return _out(meta, run, VERDICT_REVERT, ("ZERO_OPTIMAL_BORROW",), detail=detail)
        first = _quote(run, entry, borrow, "ENTRY_LEG_REFUSED")
        if direction == "DISCOUNT":                      # borrow quote, buy the asset cheap
            px_exec = Fraction(borrow * 10 ** adec, first * 10 ** qdec) if first else None
            disloc = None if px_exec is None else (_frac(mark) - px_exec) / _frac(mark) * _BPS
        else:                                            # borrow the asset, sell it rich
            px_exec = Fraction(first * 10 ** adec, borrow * 10 ** qdec)
            disloc = (px_exec - _frac(mark)) / _frac(mark) * _BPS
        detail.update(borrow_units=str(borrow), entry_out_units=str(first),
                      entry_exec_px=None if px_exec is None else _dfr(px_exec, 8),
                      dislocation_bps=None if disloc is None else _dfr(disloc, 4), min_verified_dislocation_bps=_dfr(min_disloc, 4))
        if disloc is None or disloc < min_disloc:
            return _out(meta, run, VERDICT_NO_ACTION, ("DISLOCATION_NOT_VERIFIED_BY_CORE_MARK",), detail=detail)
        fee = terms.fee(borrow)
        if mode == "ATOMIC_EVM_EXIT":
            back = _quote(run, exit_, first, "EXIT_LEG_REFUSED")
            if back != r["amount_out"] or fee != r["flash_fee"]:
                raise _Refuse("CYCLE_REPRICE_PARITY_MISMATCH")
            gross = back - borrow
            detail.update(exit_out_units=str(back), corewriter_leg=None)
            gate = _revert_gate(run, gross, fee, gas, tip, safety)
            verdict = VERDICT_EXECUTE if gate["passed"] else VERDICT_REVERT
            return _out(meta, run, verdict, ["ATOMIC_REVERT_GATE_PASSED" if gate["passed"] else "ATOMIC_REVERT_GATE_FAILED"],
                        economics=_economics(borrow, fee, gross, gate), detail=detail)
        need = borrow + fee
        full = _try_quote(run, exit_, first)
        if full is None or full < need:
            return _out(meta, run, VERDICT_REVERT, ("FLASH_NOT_REPAYABLE_FROM_ATOMIC_LEGS",), detail=detail)
        lo, hi = 0, first                                # least S with exit(S) >= principal + fee
        while lo < hi:
            mid = (lo + hi) // 2
            q = _try_quote(run, exit_, mid) if mid > 0 else 0
            if q is not None and q >= need:
                hi = mid
            else:
                lo = mid + 1
        sold = lo
        back = _quote(run, exit_, sold, "EXIT_LEG_REFUSED") if sold > 0 else 0
        residual = first - sold
        residual_value = _floor(residual * mark_units)
        with localcontext(_CTX):
            root = (Decimal(delay) / Decimal(_DAY_MS)).sqrt()
        buffer = _ceil(Fraction(residual_value) * _frac(z) * _frac(sigma) * _frac(root))
        hedge_fee = _ceil(Fraction(residual_value) * _frac(taker_bps) / _BPS)
        gross = (back - borrow) + residual_value - buffer - hedge_fee
        detail.update(exit_sold_units=str(sold), exit_out_units=str(back), corewriter_leg={
            "async_settlement": True, "repays_flash": False, "hedge": "HyperCore perp short via CoreWriter",
            "residual_asset_units": str(residual), "residual_value_units": str(residual_value),
            "delay_ms": delay, "core_sigma_1d": format(sigma, "f"), "buffer_z": format(z, "f"),
            "delay_buffer_units": str(buffer), "hedge_taker_fee_bps": format(taker_bps, "f"), "hedge_fee_units": str(hedge_fee),
        })
        gate = _revert_gate(run, gross, fee, gas, tip, safety)
        verdict = VERDICT_EXECUTE if gate["passed"] else VERDICT_REVERT
        return _out(meta, run, verdict, ["ATOMIC_REVERT_GATE_PASSED" if gate["passed"] else "ATOMIC_REVERT_GATE_FAILED"],
                    economics=_economics(borrow, fee, gross, gate), detail=detail)

    return _guarded(PATTERN_FL05, body)


_EVALUATORS: Dict[str, Callable[..., Dict[str, Any]]] = {
    PATTERN_FL01: evaluate_fl01_multi_dex_arb,
    PATTERN_FL02: evaluate_fl02_flash_liquidation,
    PATTERN_FL03: evaluate_fl03_collateral_rotation,
    PATTERN_FL04: evaluate_fl04_yield_loop,
    PATTERN_FL05: evaluate_fl05_hyperevm_corewriter,
}


def evaluate(req: Mapping, *, now_ms: int) -> Dict[str, Any]:
    """One request, dispatched on its "pattern". Never raises: anything malformed is REFUSED."""
    pattern = req.get("pattern") if isinstance(req, Mapping) else None
    if type(pattern) is not str or pattern not in _EVALUATORS:
        return _out(_Meta("UNKNOWN_PATTERN"), _Run(), VERDICT_REFUSED, ("UNKNOWN_PATTERN",))
    return _EVALUATORS[pattern](req, now_ms=now_ms)


# ------------------------------------------------------------------------------------------------ fixtures
_MC_MIN_S96, _MC_MAX_S96 = _cb.MC_MIN_SQRT_PRICE_X96 + 1, _cb.MC_MAX_SQRT_PRICE_X96 - 1
_Q64 = 1 << 64


def _sqrt_x96(px: str, dec0: int, dec1: int) -> int:
    """sqrtPriceX96 for a human price of token0 in token1."""
    r = Fraction(Decimal(px)) * Fraction(10 ** dec1, 10 ** dec0)
    return math.isqrt((r.numerator << 192) // r.denominator)


def _v3(px: str, dec0: int, dec1: int, liquidity: int, zero_for_one: bool, fee_ppm: int, venue: str) -> Dict[str, Any]:
    return {"kind": "evm_v3_v4", "venue": venue, "sqrt_price_x96": _sqrt_x96(px, dec0, dec1), "liquidity": liquidity,
            "ticks": (), "zero_for_one": zero_for_one, "fee_ppm": fee_ppm, "hook_fee_ppm": 0,
            "sqrt_price_limit_x96": _MC_MIN_S96 if zero_for_one else _MC_MAX_S96}


def _curve(balances: Tuple[int, ...], coin_in: int, coin_out: int, a_precise: int, fee_ppm: int, muls: Tuple[int, ...],
           venue: str) -> Dict[str, Any]:
    return {"kind": "curve_stableswap", "venue": venue, "balances": balances, "coin_in": coin_in, "coin_out": coin_out,
            "a_precise": a_precise, "fee_ppm": fee_ppm, "precision_multipliers": muls}


def _cpmm(rin: int, rout: int, venue: str, fee_num: int = 25, fee_den: int = _BPS) -> Dict[str, Any]:
    return {"kind": "cpmm", "venue": venue, "reserve_in": rin, "reserve_out": rout, "fee_num": fee_num, "fee_den": fee_den}


def _book(levels: Tuple[Tuple[str, int], ...], sell_base: bool, base_dec: int, quote_dec: int, fee_ppm: int,
          lot: int, min_size: int, venue: str) -> Dict[str, Any]:
    rows = []
    for px, qty in levels:
        r = Fraction(Decimal(px)) * Fraction(10 ** quote_dec, 10 ** base_dec)
        rows.append((r.numerator * _Q64 // r.denominator, qty))
    return {"kind": "sui_deepbook_clob", "venue": venue, "levels": tuple(rows), "sell_base": sell_base,
            "taker_fee_ppm": fee_ppm, "lot_size": lot, "min_size": min_size}


def default_scenarios(now_ms: int) -> List[Dict[str, Any]]:
    """Deterministic illustrative fixtures: all five patterns, all four chain families, executable, reverted,
    no-action and refused cases. Pools are synthetic (not market data); every number is in base units."""
    ts = now_ms - 200
    e18, e9, e6 = 10 ** 18, 10 ** 9, 10 ** 6
    costs = {"gas_cost_units": 2 * e6, "priority_tip_units": 1 * e6, "safety_margin_units": 5 * e6}
    usd_curve_a = _curve((10_000_000 * e6, 10_000_000 * e18), 0, 1, 20_000, 400, (10 ** 12, 1), "Curve USDC-USDe")
    usd_curve_b = _curve((8_000_000 * e18, 12_000_000 * e6), 0, 1, 5_000, 400, (1, 10 ** 12), "Curve USDe-USDC")
    flat_b = _curve((10_000_000 * e18, 10_000_000 * e6), 0, 1, 20_000, 400, (1, 10 ** 12), "Curve USDe-USDC balanced")
    sol_a = _cpmm(3_000_000 * e6, 20_000 * e9, "Raydium CPMM SOL-USDC")
    sol_b = _cpmm(20_000 * e9, 3_045_000 * e6, "PumpSwap SOL-USDC")
    kamino_1bp = KAMINO_SF_SCALE // _BPS
    hype_liq = math.isqrt(50_000 * e18 * 2_000_000 * e6)
    eth_liq = math.isqrt(20_000 * e18 * 60_000_000 * e6)
    s = []
    fl01 = {"pattern": PATTERN_FL01, "opportunity_source": "STATE_DISLOCATION", "quote_ts_ms": ts, **costs}
    s.append({**fl01, "scenario_id": "fl01-arbitrum-curve-usde-balancer", "chain": "ARBITRUM", "lender": "BALANCER_V2",
              "hops": [usd_curve_a, usd_curve_b], "borrow_max": 2_000_000 * e6, "gas_used": 420_000})
    s.append({**fl01, "scenario_id": "fl01-solana-cpmm-sol-kamino", "chain": "SOLANA", "lender": "KAMINO",
              "kamino_flash_loan_fee_sf": kamino_1bp, "hops": [sol_a, sol_b], "borrow_max": 1_000_000 * e6, "gas_used": 380_000})
    s.append({**fl01, "scenario_id": "fl01-sui-deepbook-cetus", "chain": "SUI", "lender": "DEEPBOOK_V3",
              "hops": [_book((("3.000", 20_000 * e9), ("3.004", 20_000 * e9), ("3.010", 40_000 * e9)), False, 9, 6, 1_000,
                             10 ** 8, e9, "DeepBook V3 SUI-USDC"),
                       _v3("3.050", 9, 6, math.isqrt(2_000_000 * e9 * 6_100_000 * e6), True, 2_500, "Cetus SUI-USDC")],
              "borrow_max": 300_000 * e6, "gas_used": 900_000})
    s.append({**fl01, "scenario_id": "fl01-hyperevm-v3-hype-morpho", "chain": "HYPEREVM", "lender": "MORPHO_BLUE",
              "hops": [_v3("39.60", 18, 6, hype_liq, False, 3_000, "HyperSwap V3 HYPE-USDT0"),
                       _v3("40.40", 18, 6, hype_liq, True, 3_000, "ProjectX HYPE-USDT0")],
              "borrow_max": 1_000_000 * e6, "gas_used": 450_000})
    s.append({**fl01, "scenario_id": "fl01-base-balanced-aave-revert", "chain": "BASE", "lender": "AAVE_V3",
              "hops": [usd_curve_a, flat_b], "borrow_max": 2_000_000 * e6, "gas_used": 420_000})
    s.append({**fl01, "scenario_id": "fl01-solana-drift-blocked", "chain": "SOLANA", "lender": "DRIFT",
              "hops": [sol_a, sol_b], "borrow_max": 1_000_000 * e6, "gas_used": 380_000})
    s.append({**fl01, "scenario_id": "fl01-solana-kamino-zero-bp", "chain": "SOLANA", "lender": "KAMINO",
              "kamino_flash_loan_fee_sf": 0, "hops": [sol_a, sol_b], "borrow_max": 1_000_000 * e6, "gas_used": 380_000})
    s.append({**fl01, "scenario_id": "fl01-solana-kamino-disabled", "chain": "SOLANA", "lender": "KAMINO",
              "kamino_flash_loan_fee_sf": KAMINO_FLASH_DISABLED_SF, "hops": [sol_a, sol_b], "borrow_max": 1_000_000 * e6,
              "gas_used": 380_000})
    s.append({**fl01, "scenario_id": "fl01-ethereum-sandwich-refused", "chain": "ETHEREUM", "lender": "BALANCER_V2",
              "opportunity_source": "SANDWICH", "hops": [usd_curve_a, usd_curve_b], "borrow_max": 2_000_000 * e6,
              "gas_used": 420_000})

    fl02 = {"pattern": PATTERN_FL02, "opportunity_source": "PROTOCOL_LIQUIDATION", "quote_ts_ms": ts, "oracle_ts_ms": ts, **costs}
    weth_usdc = _v3("3000", 18, 6, eth_liq, True, 500, "Uniswap V3 WETH-USDC")
    s.append({**fl02, "scenario_id": "fl02-arbitrum-aave-weth", "chain": "ARBITRUM", "protocol": "AAVE_V3", "lender": "AAVE_V3",
              "position": {"collateral_units": 100 * e18, "debt_units": 250_000 * e6, "collateral_price": "3000",
                           "collateral_decimals": 18, "debt_decimals": 6, "liquidation_threshold_bps": 8_250,
                           "liquidation_bonus_bps": 500},
              "swap_hop": weth_usdc, "gas_used": 900_000})
    s.append({**fl02, "scenario_id": "fl02-base-morpho-preliq", "chain": "BASE", "protocol": "MORPHO_BLUE", "lender": "MORPHO_BLUE",
              "position": {"collateral_units": 100 * e18, "debt_units": 255_000 * e6, "collateral_price": "3000",
                           "collateral_decimals": 18, "debt_decimals": 6, "lltv_bps": 8_600,
                           "preliq": {"pre_lltv_bps": 8_000, "pre_lcf_1_bps": 500, "pre_lcf_2_bps": 5_000,
                                      "pre_lif_1_bps": 10_100, "pre_lif_2_bps": 10_400}},
              "swap_hop": weth_usdc, "gas_used": 700_000})
    s.append({**fl02, "scenario_id": "fl02-ethereum-euler-evc", "chain": "ETHEREUM", "protocol": "EULER_V2",
              "lender": "EULER_EVC_DEFERRED",
              "position": {"collateral_units": 100 * e18, "debt_units": 258_000 * e6, "collateral_price": "3000",
                           "collateral_decimals": 18, "debt_decimals": 6, "liquidation_threshold_bps": 8_500,
                           "max_discount_bps": 1_500},
              "swap_hop": weth_usdc, "gas_used": 1_100_000})
    s.append({**fl02, "scenario_id": "fl02-solana-kamino-lend-marginfi", "chain": "SOLANA", "protocol": "KAMINO_LEND",
              "lender": "MARGINFI_V2",
              "position": {"collateral_units": 2_000 * e9, "debt_units": 260_000 * e6, "collateral_price": "150",
                           "collateral_decimals": 9, "debt_decimals": 6, "liquidation_threshold_bps": 8_500,
                           "liquidation_bonus_bps": 500, "close_factor_bps": 2_000},
              "swap_hop": _cpmm(100_000 * e9, 15_000_000 * e6, "Orca SOL-USDC"), "gas_used": 600_000})
    s.append({**fl02, "scenario_id": "fl02-sui-bucket-deepbook", "chain": "SUI", "protocol": "BUCKET_CDP", "lender": "DEEPBOOK_V3",
              "position": {"collateral_units": 100_000 * e9, "debt_units": 275_000 * e6, "collateral_price": "3.00",
                           "collateral_decimals": 9, "debt_decimals": 6, "liquidation_threshold_bps": 9_090,
                           "liquidation_bonus_bps": 500, "close_factor_bps": 5_000},
              "swap_hop": _book((("3.000", 30_000 * e9), ("2.995", 30_000 * e9), ("2.990", 50_000 * e9)), True, 9, 6, 1_000,
                                10 ** 8, e9, "DeepBook V3 SUI-USDB"),
              "gas_used": 1_200_000})
    s.append({**fl02, "scenario_id": "fl02-hyperevm-hyperlend-hype", "chain": "HYPEREVM", "protocol": "HYPERLEND",
              "lender": "HYPERLEND",
              "position": {"collateral_units": 5_000 * e18, "debt_units": 160_000 * e6, "collateral_price": "40",
                           "collateral_decimals": 18, "debt_decimals": 6, "liquidation_threshold_bps": 7_900,
                           "liquidation_bonus_bps": 700},
              "swap_hop": _v3("40.00", 18, 6, hype_liq, True, 3_000, "HyperSwap V3 HYPE-USDT0"), "gas_used": 1_400_000})
    s.append({**fl02, "scenario_id": "fl02-hyperevm-felix-no-flash", "chain": "HYPEREVM", "protocol": "FELIX_CDP",
              "position": {"collateral_units": 1_000 * e18, "debt_units": 37_000 * e18, "collateral_price": "40",
                           "collateral_decimals": 18, "debt_decimals": 18, "mcr_bps": 11_000, "coll_gas_comp_bps": 50,
                           "coll_gas_comp_cap_units": 2 * e18},
              "swap_hop": _v3("40.00", 18, 6, hype_liq, True, 3_000, "HyperSwap V3 HYPE-USDT0"), "gas_used": 600_000})
    s.append({**fl02, "scenario_id": "fl02-arbitrum-aave-healthy", "chain": "ARBITRUM", "protocol": "AAVE_V3", "lender": "AAVE_V3",
              "position": {"collateral_units": 100 * e18, "debt_units": 200_000 * e6, "collateral_price": "3000",
                           "collateral_decimals": 18, "debt_decimals": 6, "liquidation_threshold_bps": 8_250,
                           "liquidation_bonus_bps": 500},
              "swap_hop": weth_usdc, "gas_used": 900_000})

    fl03 = {"pattern": PATTERN_FL03, "opportunity_source": "OWN_POSITION", "quote_ts_ms": ts, **costs}
    susde_pt = _curve((5_000_000 * e18, 6_000_000 * e18), 0, 1, 20_000, 200, (11_800, 9_700), "Pendle PT-sUSDe pool")
    s.append({**fl03, "scenario_id": "fl03-ethereum-rotate-susde-to-pt", "chain": "ETHEREUM", "lender": "MORPHO_BLUE",
              "mode": "ROTATE", "yield_from_apy_bps": "400", "yield_to_apy_bps": "950", "box_stress_bp": "35",
              "position": {"collateral_asset": "sUSDe", "collateral_units": 500_000 * e18, "collateral_price": "1.18",
                           "collateral_decimals": 18, "debt_units": 400_000 * e6, "debt_decimals": 6,
                           "liquidation_threshold_bps": 9_200, "target_asset": "PT_sUSDe", "target_price": "0.97",
                           "target_decimals": 18, "target_liquidation_threshold_bps": 9_100, "target_max_ltv_bps": 8_900},
              "swap_hop": susde_pt, "gas_used": 1_300_000})
    khype_pool = _curve((4_000_000 * e18, 6_000_000 * e18), 0, 1, 10_000, 300, (1, 1), "Curve kHYPE-HYPE")
    s.append({**fl03, "scenario_id": "fl03-hyperevm-khype-depeg-deleverage", "chain": "HYPEREVM", "lender": "HYPERLEND",
              "mode": "DELEVERAGE", "deleverage_fraction_bps": 6_000, "box_stress_bp": "145", "entry_throttle_remaining": 0,
              "quote_ts_ms": now_ms - 3_600_000,
              "depeg": {"peg_price": "1.00", "observed_price": "0.97", "sigma": "0.004"},
              "position": {"collateral_asset": "kHYPE", "collateral_units": 10_000 * e18, "collateral_price": "0.97",
                           "collateral_decimals": 18, "debt_units": 8_500 * e18, "debt_decimals": 18,
                           "liquidation_threshold_bps": 9_300},
              "swap_hop": khype_pool, "gas_used": 3_100_000,
              "gas_cost_units": 2 * e18 // 100, "priority_tip_units": e18 // 100, "safety_margin_units": 0})
    s.append({**fl03, "scenario_id": "fl03-sui-deleverage-r2-stress", "chain": "SUI", "lender": "DEEPBOOK_V3",
              "mode": "DELEVERAGE", "deleverage_fraction_bps": 3_000, "box_stress_bp": "104",
              "position": {"collateral_asset": "SUI", "collateral_units": 100_000 * e9, "collateral_price": "3.00",
                           "collateral_decimals": 9, "debt_units": 200_000 * e6, "debt_decimals": 6,
                           "liquidation_threshold_bps": 9_090},
              "swap_hop": _book((("3.000", 30_000 * e9), ("2.995", 30_000 * e9), ("2.990", 50_000 * e9)), True, 9, 6, 1_000,
                                10 ** 8, e9, "DeepBook V3 SUI-USDB"),
              "gas_used": 900_000})
    s.append({**fl03, "scenario_id": "fl03-ethereum-rotate-no-trigger", "chain": "ETHEREUM", "lender": "MORPHO_BLUE",
              "mode": "ROTATE", "yield_from_apy_bps": "400", "yield_to_apy_bps": "430", "box_stress_bp": "35",
              "position": {"collateral_asset": "sUSDe", "collateral_units": 500_000 * e18, "collateral_price": "1.18",
                           "collateral_decimals": 18, "debt_units": 400_000 * e6, "debt_decimals": 6,
                           "liquidation_threshold_bps": 9_200, "target_asset": "PT_sUSDe", "target_price": "0.97",
                           "target_decimals": 18, "target_liquidation_threshold_bps": 9_100, "target_max_ltv_bps": 8_900},
              "swap_hop": susde_pt, "gas_used": 1_300_000})

    fl04 = {"pattern": PATTERN_FL04, "opportunity_source": "OWN_POSITION", "quote_ts_ms": ts, **costs}
    usdc_susde = _curve((20_000_000 * e6, 17_000_000 * e18), 0, 1, 20_000, 100, (10 ** 12 * 10_000, 11_800), "Curve USDC-sUSDe")
    s.append({**fl04, "scenario_id": "fl04-ethereum-enter-susde-5x", "chain": "ETHEREUM", "lender": "MORPHO_BLUE", "mode": "ENTER",
              "collateral_asset": "sUSDe", "debt_asset": "USDC", "collateral_decimals": 18, "debt_decimals": 6,
              "collateral_price": "1.18", "liquidation_threshold_bps": 9_200, "max_ltv_bps": 9_000, "equity_units": 100_000 * e6,
              "leverage": "5", "yield_apy_bps": "1200", "borrow_apy_bps": "700", "box_stress_bp": "35",
              "utilization_bps": "8200", "kink_bps": "9000", "swap_hop": usdc_susde, "gas_used": 600_000,
              "gas_per_loop_iteration": 450_000})
    hype_khype = _curve((6_000_000 * e18, 6_000_000 * e18), 0, 1, 20_000, 100, (1, 1), "Curve HYPE-kHYPE")
    s.append({**fl04, "scenario_id": "fl04-hyperevm-enter-blocked-r2", "chain": "HYPEREVM", "lender": "HYPERLEND", "mode": "ENTER",
              "collateral_asset": "kHYPE", "debt_asset": "HYPE", "collateral_decimals": 18, "debt_decimals": 18,
              "collateral_price": "1.0", "liquidation_threshold_bps": 9_300, "max_ltv_bps": 9_000, "equity_units": 1_000 * e18,
              "leverage": "3", "yield_apy_bps": "900", "borrow_apy_bps": "300", "box_stress_bp": "112",
              "swap_hop": hype_khype, "gas_used": 700_000,
              "gas_cost_units": e18 // 100, "priority_tip_units": e18 // 100, "safety_margin_units": e18 // 100})
    s.append({**fl04, "scenario_id": "fl04-hyperevm-emergency-unwind", "chain": "HYPEREVM", "lender": "HYPERLEND", "mode": "UNWIND",
              "emergency_unwind": True, "collateral_asset": "kHYPE", "debt_asset": "HYPE", "collateral_decimals": 18,
              "debt_decimals": 18, "collateral_price": "1.0", "liquidation_threshold_bps": 9_300, "collateral_units": 3_000 * e18,
              "debt_units": 2_000 * e18, "yield_apy_bps": "400", "borrow_apy_bps": "1500", "box_stress_bp": "140",
              "entry_throttle_remaining": 0, "quote_ts_ms": now_ms + 60_000,
              "swap_hop": _curve((6_000_000 * e18, 6_000_000 * e18), 0, 1, 20_000, 100, (1, 1), "Curve kHYPE-HYPE"),
              "gas_used": 2_900_000, "gas_cost_units": e18 // 100, "priority_tip_units": e18 // 100, "safety_margin_units": 0})
    s.append({**fl04, "scenario_id": "fl04-solana-enter-jitosol-3x", "chain": "SOLANA", "lender": "KAMINO",
              "kamino_flash_loan_fee_sf": kamino_1bp, "mode": "ENTER", "collateral_asset": "JitoSOL", "debt_asset": "SOL",
              "collateral_decimals": 9, "debt_decimals": 9, "collateral_price": "1.25", "liquidation_threshold_bps": 9_000,
              "max_ltv_bps": 8_500, "equity_units": 1_000 * e9, "leverage": "3", "yield_apy_bps": "780", "borrow_apy_bps": "520",
              "box_stress_bp": "35", "swap_hop": _cpmm(5_000_000 * e9, 4_000_000 * e9, "Sanctum JitoSOL", 1, _BPS),
              "gas_used": 900_000, "gas_per_loop_iteration": 350_000,
              "gas_cost_units": e9 // 1_000, "priority_tip_units": e9 // 1_000, "safety_margin_units": e9 // 100})
    s.append({**fl04, "scenario_id": "fl04-sui-enter-not-delta-neutral", "chain": "SUI", "lender": "DEEPBOOK_V3", "mode": "ENTER",
              "collateral_asset": "SUI", "debt_asset": "USDC", "collateral_decimals": 9, "debt_decimals": 6,
              "collateral_price": "3.0", "liquidation_threshold_bps": 8_000, "max_ltv_bps": 7_000, "equity_units": 10_000 * e6,
              "leverage": "3", "yield_apy_bps": "500", "borrow_apy_bps": "300", "box_stress_bp": "35",
              "swap_hop": _book((("3.000", 30_000 * e9),), False, 9, 6, 1_000, 10 ** 8, e9, "DeepBook V3 SUI-USDC"),
              "gas_used": 800_000})

    fl05 = {"pattern": PATTERN_FL05, "chain": "HYPEREVM", "opportunity_source": "VERIFIED_CORE_REFERENCE_DISLOCATION",
            "quote_ts_ms": ts, "core_mark_ts_ms": now_ms - 500, **costs}
    usde_cheap = _curve((6_000_000 * e6, 14_000_000 * e18), 0, 1, 5_000, 300, (10 ** 12, 1), "Curve USDT0-USDe")
    usde_exit = _v3("0.9995", 18, 6, math.isqrt(20_000_000 * e18 * 20_000_000 * e6), True, 100, "HyperSwap V3 USDe-USDT0")
    s.append({**fl05, "scenario_id": "fl05-usde-discount-atomic-exit", "lender": "MORPHO_BLUE", "asset": "USDe",
              "direction": "DISCOUNT", "settlement_mode": "ATOMIC_EVM_EXIT", "asset_decimals": 18, "quote_decimals": 6,
              "core_mark_px": "0.9995", "entry_hop": usde_cheap, "exit_hop": usde_exit, "borrow_max": 2_000_000 * e6,
              "gas_used": 520_000})
    hype_cheap = _v3("39.40", 18, 6, hype_liq, False, 3_000, "HyperSwap V3 HYPE-USDT0")
    hype_exit = _v3("39.90", 18, 6, hype_liq, True, 3_000, "ProjectX HYPE-USDT0")
    s.append({**fl05, "scenario_id": "fl05-hype-discount-corewriter-hedge", "lender": "HYPERLEND", "asset": "HYPE",
              "direction": "DISCOUNT", "settlement_mode": "COREWRITER_HEDGED_RESIDUAL", "asset_decimals": 18,
              "quote_decimals": 6, "core_mark_px": "40.00", "entry_hop": hype_cheap, "exit_hop": hype_exit,
              "borrow_max": 1_000_000 * e6, "gas_used": 640_000, "corewriter_delay_ms": 5_000, "core_sigma_1d": "0.05",
              "buffer_z": "3", "core_taker_fee_bps": "4.5"})
    s.append({**fl05, "scenario_id": "fl05-hype-gas-above-small-block", "lender": "HYPERLEND", "asset": "HYPE",
              "direction": "DISCOUNT", "settlement_mode": "ATOMIC_EVM_EXIT", "asset_decimals": 18, "quote_decimals": 6,
              "core_mark_px": "40.00", "entry_hop": hype_cheap, "exit_hop": hype_exit, "borrow_max": 1_000_000 * e6,
              "gas_used": 2_900_000})
    s.append({**fl05, "scenario_id": "fl05-stale-core-mark", "lender": "MORPHO_BLUE", "asset": "USDe", "direction": "DISCOUNT",
              "settlement_mode": "ATOMIC_EVM_EXIT", "asset_decimals": 18, "quote_decimals": 6, "core_mark_px": "0.9995",
              "core_mark_ts_ms": now_ms - 60_000, "entry_hop": usde_cheap, "exit_hop": usde_exit, "borrow_max": 2_000_000 * e6,
              "gas_used": 520_000})
    return s


# ------------------------------------------------------------------------------------------------ snapshot
def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj)).hexdigest()


def _deterministic_view(snap: Mapping) -> Dict[str, Any]:
    body = {k: copy.deepcopy(v) for k, v in snap.items()
            if k not in ("snapshot_sha256", "deterministic_content_sha256", "rust_core", "telemetry")}
    for d in body.get("decisions", []):
        if isinstance(d, dict):
            d.pop("runtime", None)
    return body


def _summary(decisions: Sequence[Mapping]) -> Dict[str, Any]:
    by_verdict = {v: 0 for v in VERDICTS}
    by_pattern: Dict[str, Dict[str, int]] = {p: {v: 0 for v in VERDICTS} for p in PATTERN_IDS}
    by_family: Dict[str, Dict[str, int]] = {f: {v: 0 for v in VERDICTS} for f in CHAIN_FAMILIES}
    for d in decisions:
        v = d.get("verdict")
        if v not in by_verdict:
            continue
        by_verdict[v] += 1
        if d.get("pattern") in by_pattern:
            by_pattern[d["pattern"]][v] += 1
        if d.get("chain_family") in by_family:
            by_family[d["chain_family"]][v] += 1
    reasons = [r for d in decisions for r in d.get("reasons", [])]
    return {
        "decision_count": len(decisions),
        "by_verdict": by_verdict,
        "by_pattern": by_pattern,
        "by_chain_family": by_family,
        "patterns_covered": sorted(p for p, c in by_pattern.items() if sum(c.values())),
        "patterns_executable": sorted(p for p, c in by_pattern.items() if c[VERDICT_EXECUTE]),
        "chain_families_covered": sorted(f for f, c in by_family.items() if sum(c.values())),
        "chain_families_executable": sorted(f for f, c in by_family.items() if c[VERDICT_EXECUTE]),
        "risk_reductions_executed": sum(1 for d in decisions if d.get("is_risk_reduction") and d.get("verdict") == VERDICT_EXECUTE),
        "drift_hard_blocked": reasons.count("DRIFT_PROTOCOL_HARD_BLOCKED"),
        "kamino_refusals": sum(1 for r in reasons if r.startswith("KAMINO_")),
        "illegitimate_edge_refusals": sum(1 for r in reasons if r in set(_FORBIDDEN_SOURCES.values())),
        "internal_errors": reasons.count("INTERNAL_ERROR_FAIL_CLOSED"),
    }


def build_snapshot(requests: Optional[Sequence[Mapping]] = None, *, now_ms: int) -> Dict[str, Any]:
    """Evaluate `requests` (the built-in fixtures when None) at the caller's clock and seal the result."""
    if type(now_ms) is not int or not 0 <= now_ms <= _I64_MAX:
        raise ValueError("now_ms must be an int of epoch milliseconds")
    reqs = default_scenarios(now_ms) if requests is None else list(requests)
    status = rust_kernel_status()
    decisions = [evaluate(r, now_ms=now_ms) for r in reqs]
    latency_us = sum((Fraction(Decimal(d["runtime"]["kernel_latency_us"])) for d in decisions
                      if d["runtime"]["kernel_latency_us"] != "OUT_OF_DISPLAY_RANGE"), Fraction(0))
    snap: Dict[str, Any] = {
        "schema": SCHEMA,
        "generated_at_ms": now_ms,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "patterns": {k: {**v, "chains": list(v["chains"])} for k, v in PATTERNS.items()},
        "chains": {k: {"family": v["family"], "kernel_set": v["kernel_set"], "hop_kinds": list(v["hop_kinds"]),
                       "tx_gas_cap": v["tx_gas_cap"], "cap_rule": v["cap_rule"], "max_quote_age_ms": v["max_quote_age_ms"],
                       "reverted_tx_burns_gas": v["reverted_tx_burns_gas"], "atomic_unit": v["atomic_unit"],
                       "note": CHAIN_NOTES.get(k, "")} for k, v in CHAINS.items()},
        "lenders": {k: {"chains": list(v["chains"]), "fee_model": v["fee_model"], "fee_bps": v["fee_bps"],
                        "zero_fee_verified": v["zero_fee_verified"], "note": v["note"]} for k, v in LENDERS.items()},
        "hard_blocked_protocols": list(HARD_BLOCKED_PROTOCOLS),
        "kamino_rules": {"sf_scale": str(KAMINO_SF_SCALE), "disabled_sf": str(KAMINO_FLASH_DISABLED_SF),
                         "fee_ceiling_bps": KAMINO_FEE_CEILING_BPS, "zero_bp": "refused as unverified"},
        "kernel_name_map": dict(KERNEL_NAME_MAP),
        "kernel_limits_note": KERNEL_LIMITS_NOTE,
        "flash_loan_boundary_note": FLASH_LOAN_BOUNDARY_NOTE,
        "revert_cost_note": REVERT_COST_NOTE,
        "corewriter_settlement_note": COREWRITER_SETTLEMENT_NOTE,
        "decisions": decisions,
        "summary": _summary(decisions),
        "rust_core": status,
        "telemetry": {"total_kernel_latency_us": _dfr(latency_us, 3), "active_backend": status["active_backend"],
                      "rust_kernels": f"{status['rust_kernel_count']}/{status['kernel_count']}"},
    }
    snap["deterministic_content_sha256"] = _sha(_deterministic_view(snap))
    snap["snapshot_sha256"] = _sha({k: v for k, v in snap.items() if k != "snapshot_sha256"})
    return snap


def verify_snapshot(snap: Any) -> bool:
    """True when both seals match the content (detects corruption or tampering; authorises nothing)."""
    try:
        if not isinstance(snap, Mapping) or snap.get("schema") != SCHEMA:
            return False
        seal, det = snap.get("snapshot_sha256"), snap.get("deterministic_content_sha256")
        if type(seal) is not str or type(det) is not str:
            return False
        ok_seal = hmac.compare_digest(seal, _sha({k: v for k, v in snap.items() if k != "snapshot_sha256"}))
        ok_det = hmac.compare_digest(det, _sha(_deterministic_view(snap)))
        return ok_seal and ok_det
    except (TypeError, ValueError):
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Wave 36-A atomic flash-loan engine (paper/shadow only)")
    parser.add_argument("--now-ms", type=int, required=True, help="the evaluation clock, epoch milliseconds")
    parser.add_argument("--full", action="store_true", help="print every decision, not just the summary")
    args = parser.parse_args(argv)
    snap = build_snapshot(now_ms=args.now_ms)
    view = snap if args.full else {k: snap[k] for k in ("schema", "summary", "telemetry", "deterministic_content_sha256",
                                                         "snapshot_sha256")}
    sys.stdout.write(json.dumps(view, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
