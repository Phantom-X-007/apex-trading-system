"""Offline Felix CDP (feUSD Liquity V2 fork on HyperEVM) Liquidation Opportunity & Economics Engine.

Pure Lane A research and shadow-telemetry engine (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``). Nothing in this module imports ``apex.live``,
connects to any network, reads wall-clock time, holds private keys, or signs/broadcasts
transactions.

Mathematical specification (exact ``decimal.Decimal`` at 60 significant digits)
-------------------------------------------------------------------------------
1. **Collateral Branches & Solvency Ratios** (``WHYPE``, ``kHYPE``, ``UBTC``, ``UETH``):
   For trove ``i`` in branch ``b`` with collateral quantity ``C_i > 0``, ``feUSD`` debt
   ``D_i > 0``, and branch oracle price ``P_b > 0``:

     collateral_usd_i      = C_i * P_b
     ICR_i                 = (C_i * P_b) / D_i
     TCR_b                 = (sum_{i in b} C_i * P_b) / (sum_{i in b} D_i)
     recovery_mode_b       <=> (sum_{i in b} C_i) * P_b < CCR_b * (sum_{i in b} D_i)
     p_liq_mcr_i           = (MCR_b * D_i) / C_i
     distance_to_mcr_bps_i = ((P_b - p_liq_mcr_i) / P_b) * 10_000

   All threshold comparisons (``ICR < MCR``, ``TCR < CCR``, ``ICR < TCR``, ``ICR < 1``)
   use exact cross-multiplication so division rounding can never flip a boundary.
   Exact equality ``ICR == MCR`` or ``TCR == CCR`` is healthy (strict ``<`` required).

   Liquidation eligibility:
   - **Normal Mode (``TCR >= CCR``):** liquidatable iff ``ICR < MCR``.
   - **Recovery Mode (``TCR < CCR``):**
     * ``ICR < MCR``: liquidatable (full trove collateral seized).
     * ``MCR <= ICR < TCR``: liquidatable when branch Stability Pool covers ``D_i``
       (or SP cap is unconstrained); seized collateral is capped at ``MCR_b * D_i / P_b``
       per Liquity spec when ``recovery_mode_cap_at_mcr=True``, returning surplus to borrower.
     * ``ICR >= TCR``: never liquidatable (would further depress ``TCR``).

2. **Zero-Capital Liquidator Reward Formula** (direct EOA ``TroveManager.liquidate(troveId)``;
   ZERO trading collateral and ZERO flash-loan contract required):

     coll_gas_comp_qty = min(coll_gas_comp_rate * liquidated_coll_qty, cap?)  # 0.5% default
     coll_gas_comp_usd = coll_gas_comp_qty * P_b
     gas_comp_feusd_usd = gas_compensation_feusd * P_feUSD   # branch constant (e.g. 0 or 200 feUSD)
     gross_comp_usd = gas_comp_feusd_usd + coll_gas_comp_usd

3. **Gas, Priority-Fee & RedStone Atom OEV Competition Economics**:
   For gas units ``G`` (single trove ``batch_base_gas_units + per_trove_gas_units``,
   batch of ``k`` troves ``batch_base_gas_units + k * per_trove_gas_units``, strictly
   capped at ``<= min(cfg.max_tx_gas_units, gas_ctx.block_gas_limit, 2_500_000)``):

     base_gas_usd     = G * base_fee_gwei     * 1e-9 * hype_price_usd
     priority_bid_usd = G * priority_fee_gwei * 1e-9 * hype_price_usd
     net_ev_usd       = gross_comp_usd - base_gas_usd - priority_bid_usd

   Large troves (``debt_feusd >= atom_contested_debt_usd`` or
   ``gross_comp_usd >= atom_contested_gross_comp_usd``) enter the RedStone Atom OEV
   competition tier (``3,500-4,300 gwei`` priority bids); smaller troves evaluate in
   the low-gas public-tail tier (``public_tail_priority_gwei``).

4. **Liquidation Cliff Ladder & Causal Proof**:
   - ``simulate_liquidation_cliff_ladder`` evaluates synchronized or targeted price drops
     (``-5%``, ``-10%``, ``-15%``, ``-20%``, ``-25%``, ``-30%``) with exact trove counts,
     liquidatable debt USD, gross comp USD, and expected net profit at each rung.
   - ``prove_causality`` verifies bit-for-bit ``prefix_sha256`` invariance under future
     truncation, ``-30%``/``-50%`` price crashes, shuffling, reversal, and oracle corruption.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import re
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, fields
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from tempfile import NamedTemporaryFile

# ---------------------------------------------------------------------------
# Module-level Lane A safety & schema flags
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
ZERO_CAPITAL_REQUIRED = True
FLASH_LOAN_REQUIRED = False
SCHEMA = "apex.felix_cdp_liquidation_watcher.v1"

# ---------------------------------------------------------------------------
# Protocol & HyperEVM constants (exact Decimal)
# ---------------------------------------------------------------------------

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_HUNDRED = _D(100)
_BPS = _D(10_000)
GWEI_TO_HYPE = _D("1e-9")

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_JSON_QUANTUM = _D("1e-18")
_MAX_TIMESTAMP_MS = (1 << 63) - 1

SUPPORTED_BRANCHES: tuple[str, ...] = ("WHYPE", "kHYPE", "UBTC", "UETH")
_BRANCH_ALIASES: Mapping[str, str] = {
    "whype": "WHYPE",
    "khype": "kHYPE",
    "ubtc": "UBTC",
    "feubtc": "UBTC",
    "ueth": "UETH",
    "feueth": "UETH",
}

HYPEREVM_SMALL_BLOCK_GAS_CEILING: int = 2_500_000
DEFAULT_SAFE_TX_GAS_CAP: int = 2_400_000
DEFAULT_BATCH_BASE_GAS_UNITS: int = 150_000
DEFAULT_PER_TROVE_GAS_UNITS: int = 320_000
DEFAULT_REVERT_GAS_UNITS: int = 60_000

DEFAULT_COLL_GAS_COMP_RATE = _D("0.005")  # 0.5% of liquidated collateral
FELIX_MAINNET_GAS_COMP_FEUSD = _D("0")    # Observed on-chain Felix HyperEVM boldGasCompensation = 0
LIQUITY_STANDARD_GAS_COMP_FEUSD = _D("200")

DEFAULT_ATOM_PRIORITY_GWEI_MIN = _D("3500")
DEFAULT_ATOM_PRIORITY_GWEI_MAX = _D("4300")
DEFAULT_PUBLIC_TAIL_PRIORITY_GWEI = _D("50")
DEFAULT_BASE_FEE_GWEI = _D("0.1")

DEFAULT_SHOCK_RUNGS_PCT: tuple[Decimal, ...] = (
    _D("-5"),
    _D("-10"),
    _D("-15"),
    _D("-20"),
    _D("-25"),
    _D("-30"),
)

COMPETITION_ATOM = "REDSTONE_ATOM_CONTESTED"
COMPETITION_PUBLIC_TAIL = "PUBLIC_TAIL"

PRIORITY_WORST_ICR_FIRST = "WORST_ICR_FIRST"
PRIORITY_NET_EV_DESC = "NET_EV_DESC"
VALID_PRIORITY_MODES: frozenset[str] = frozenset({
    PRIORITY_WORST_ICR_FIRST,
    PRIORITY_NET_EV_DESC,
})

SAMPLE_NOW_MS: int = 1_795_737_600_000  # 2026-11-27T00:00:00Z

# ---------------------------------------------------------------------------
# Three-plane isolation & redaction regexes
# ---------------------------------------------------------------------------

_HEX64_RE = re.compile(r"0x[0-9a-f]{64}", re.IGNORECASE)
_ADDRESS_RE = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-:#]{0,95}")
_HOST_PATH_RE = re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/|/root/|\\\\[A-Za-z0-9_.-]+\\)")

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    # Secrets, keys, credentials
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "cookie", "credential", "credentials", "key",
    "keystore", "mnemonic", "nsec", "oevredstoneapikey", "passphrase", "password",
    "private", "privatekey", "privkey", "recoveryphrase", "refreshtoken", "secret",
    "secretkey", "seed", "seedphrase", "signingkey", "solverkey", "token",
    "walletkey", "walletprivatekey", "walletseed", "wif", "xprv",
    # Customer PII / Intafaced three-plane isolation
    "clientorder", "dateofbirth", "dob", "email", "emailaddress", "firstname",
    "fullname", "homeaddress", "individualorder", "ipaddress", "kyc", "kycdata",
    "lastname", "nationalid", "passport", "passportnumber", "personallyidentifiable",
    "phone", "phonenumber", "pii", "raworders", "socialsecurity", "ssn", "taxid",
    "userid",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer", "privatekey", "secret")


class ThreePlaneIsolationError(ValueError):
    """Raised when an input carries a forbidden secret, signing, or customer PII key."""


# ---------------------------------------------------------------------------
# Strict validation helpers
# ---------------------------------------------------------------------------


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _check_key_name(key: object) -> None:
    if not isinstance(key, str) or not key:
        raise ThreePlaneIsolationError("mapping keys must be non-empty strings")
    if _ADDRESS_RE.search(key) or _HEX64_RE.search(key):
        raise ThreePlaneIsolationError("mapping key contains raw hex address or 64-hex secret")
    compact = _normalize_key(key)
    if compact in _FORBIDDEN_KEYS or any(compact.startswith(p) for p in _FORBIDDEN_PREFIXES):
        raise ThreePlaneIsolationError(f"forbidden secret, signing, or customer field: {key!r}")


def _check_mapping_tree(value: object, *, _depth: int = 0) -> None:
    if _depth > 32:
        raise ValueError("input nesting depth exceeded")
    if isinstance(value, Mapping):
        for k, v in value.items():
            _check_key_name(k)
            _check_mapping_tree(v, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_mapping_tree(item, _depth=_depth + 1)


def mask_addresses(text: str) -> str:
    """Mask 0x+64hex secrets and 0x+40hex addresses to ASCII-safe redacted forms."""
    if not isinstance(text, str):
        return ""

    def _mask_hex64(match: re.Match[str]) -> str:
        digest = hashlib.sha256(match.group(0).lower().encode("ascii")).hexdigest()[:12]
        return f"[redacted64]-{digest}"

    def _mask_addr(match: re.Match[str]) -> str:
        addr = match.group(0).lower()
        return f"{addr[:6]}...{addr[-4:]}"

    step1 = _HEX64_RE.sub(_mask_hex64, text)
    return _ADDRESS_RE.sub(_mask_addr, step1)


def _strict_decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite Decimal, got {type(value).__name__}")
    if isinstance(value, Decimal):
        num = value
    elif isinstance(value, (int, float, str)):
        raw = value.strip() if isinstance(value, str) else str(value)
        if not raw:
            raise ValueError(f"{field} cannot be blank")
        try:
            num = _D(raw)
        except InvalidOperation:
            raise ValueError(f"{field} is not a valid decimal: {value!r}") from None
    else:
        raise ValueError(f"{field} must be numeric, got {type(value).__name__}")
    if not num.is_finite():
        raise ValueError(f"{field} must be finite (got {num})")
    return _ZERO if num == _ZERO else num


def _strict_int(value: object, field: str, minimum: int = 0, maximum: int = _MAX_TIMESTAMP_MS) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an int, got {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{field} must be in [{minimum}, {maximum}], got {value}")
    return value


def _normalize_branch_name(name: object, allowed_custom: Mapping[str, BranchSpec] | None = None) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("branch must be a non-empty string")
    raw = name.strip()
    low = raw.lower()
    if low in _BRANCH_ALIASES:
        return _BRANCH_ALIASES[low]
    if allowed_custom is not None:
        if raw in allowed_custom:
            return raw
        for k in allowed_custom:
            if k.lower() == low:
                return k
    return raw


def _format_decimal(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("expected finite Decimal")
    if value == _ZERO:
        return "0"
    with localcontext(_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
    if q == _ZERO:
        return "0"
    text = format(q, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _to_json_ready(value: object) -> object:
    if isinstance(value, Decimal):
        return _format_decimal(value)
    if isinstance(value, Mapping):
        return {str(k): _to_json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_ready(item) for item in value]
    if isinstance(value, str):
        return mask_addresses(value)
    return value


def _canonical_bytes(payload: Mapping) -> bytes:
    ready = _to_json_ready(payload)
    return json.dumps(
        ready,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _sha256_canonical(payload: Mapping) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Configuration & Domain Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BranchSpec:
    """Liquity V2 / Felix CDP collateral branch parameters."""

    branch: str
    mcr: Decimal
    ccr: Decimal = _D("1.50")
    gas_compensation_feusd: Decimal = FELIX_MAINNET_GAS_COMP_FEUSD
    coll_gas_comp_rate: Decimal = DEFAULT_COLL_GAS_COMP_RATE
    coll_gas_comp_cap: Decimal | None = None
    stability_pool_feusd: Decimal | None = None

    def __post_init__(self) -> None:
        canonical = _normalize_branch_name(self.branch)
        if not _SAFE_ID_RE.fullmatch(canonical):
            raise ValueError(f"invalid branch name: {self.branch!r}")
        mcr = _strict_decimal(self.mcr, "mcr")
        if mcr <= _ONE:
            raise ValueError(f"mcr must be strictly > 1 (100%), got {mcr}")
        ccr = _strict_decimal(self.ccr, "ccr")
        if ccr < mcr:
            raise ValueError(f"ccr ({ccr}) must be >= mcr ({mcr})")
        gas_comp = _strict_decimal(self.gas_compensation_feusd, "gas_compensation_feusd")
        if gas_comp < _ZERO:
            raise ValueError("gas_compensation_feusd must be >= 0")
        coll_rate = _strict_decimal(self.coll_gas_comp_rate, "coll_gas_comp_rate")
        if not _ZERO <= coll_rate < _ONE:
            raise ValueError("coll_gas_comp_rate must lie in [0, 1)")
        cap = None
        if self.coll_gas_comp_cap is not None:
            cap = _strict_decimal(self.coll_gas_comp_cap, "coll_gas_comp_cap")
            if cap <= _ZERO:
                raise ValueError("coll_gas_comp_cap must be strictly positive when set")
        sp = None
        if self.stability_pool_feusd is not None:
            sp = _strict_decimal(self.stability_pool_feusd, "stability_pool_feusd")
            if sp < _ZERO:
                raise ValueError("stability_pool_feusd must be >= 0 when set")

        object.__setattr__(self, "branch", canonical)
        object.__setattr__(self, "mcr", mcr)
        object.__setattr__(self, "ccr", ccr)
        object.__setattr__(self, "gas_compensation_feusd", gas_comp)
        object.__setattr__(self, "coll_gas_comp_rate", coll_rate)
        object.__setattr__(self, "coll_gas_comp_cap", cap)
        object.__setattr__(self, "stability_pool_feusd", sp)


def default_branch_specs(
    *,
    gas_compensation_feusd: Decimal = FELIX_MAINNET_GAS_COMP_FEUSD,
) -> dict[str, BranchSpec]:
    """Return the 4 Felix CDP collateral branches (WHYPE, kHYPE, UBTC, UETH)."""
    gc = _strict_decimal(gas_compensation_feusd, "gas_compensation_feusd")
    return {
        "WHYPE": BranchSpec(
            branch="WHYPE",
            mcr=_D("1.20"),
            ccr=_D("1.50"),
            gas_compensation_feusd=gc,
            coll_gas_comp_rate=DEFAULT_COLL_GAS_COMP_RATE,
        ),
        "kHYPE": BranchSpec(
            branch="kHYPE",
            mcr=_D("1.20"),
            ccr=_D("1.50"),
            gas_compensation_feusd=gc,
            coll_gas_comp_rate=DEFAULT_COLL_GAS_COMP_RATE,
        ),
        "UBTC": BranchSpec(
            branch="UBTC",
            mcr=_D("1.10"),
            ccr=_D("1.50"),
            gas_compensation_feusd=gc,
            coll_gas_comp_rate=DEFAULT_COLL_GAS_COMP_RATE,
        ),
        "UETH": BranchSpec(
            branch="UETH",
            mcr=_D("1.10"),
            ccr=_D("1.50"),
            gas_compensation_feusd=gc,
            coll_gas_comp_rate=DEFAULT_COLL_GAS_COMP_RATE,
        ),
    }


DEFAULT_BRANCH_SPECS: Mapping[str, BranchSpec] = default_branch_specs(
    gas_compensation_feusd=FELIX_MAINNET_GAS_COMP_FEUSD
)
LIQUITY_V2_STANDARD_BRANCH_SPECS: Mapping[str, BranchSpec] = default_branch_specs(
    gas_compensation_feusd=LIQUITY_STANDARD_GAS_COMP_FEUSD
)


@dataclass(frozen=True)
class TrovePosition:
    """One public on-chain Felix CDP trove snapshot (opaque; never customer PII)."""

    trove_id: str
    branch: str
    collateral_qty: Decimal | int | str
    debt_feusd: Decimal | int | str
    timestamp_ms: int
    annual_interest_rate_bps: Decimal | int | str = _D("500")
    owner_label: str = ""


@dataclass(frozen=True)
class OraclePrice:
    """One oracle price tick for a Felix CDP collateral branch or feUSD."""

    asset: str
    price_usd: Decimal | int | str
    timestamp_ms: int
    source: str = "felix_price_feed"


@dataclass(frozen=True)
class GasContext:
    """HyperEVM gas, HYPE USD price, and RedStone Atom priority-bid context."""

    base_fee_gwei: Decimal | int | str
    hype_price_usd: Decimal | int | str
    timestamp_ms: int
    now_ms: int | None = None
    public_tail_priority_gwei: Decimal | int | str = DEFAULT_PUBLIC_TAIL_PRIORITY_GWEI
    atom_priority_gwei_min: Decimal | int | str = DEFAULT_ATOM_PRIORITY_GWEI_MIN
    atom_priority_gwei_max: Decimal | int | str = DEFAULT_ATOM_PRIORITY_GWEI_MAX
    atom_priority_gwei: Decimal | int | str | None = None
    block_gas_limit: int = HYPEREVM_SMALL_BLOCK_GAS_CEILING
    using_big_blocks: bool = False


@dataclass(frozen=True)
class WatcherConfig:
    """Configuration & guardrails for Felix CDP liquidation evaluation."""

    branches: Mapping[str, BranchSpec] | None = None
    feusd_price_usd: Decimal = _ONE
    batch_base_gas_units: int = DEFAULT_BATCH_BASE_GAS_UNITS
    per_trove_gas_units: int = DEFAULT_PER_TROVE_GAS_UNITS
    revert_gas_units: int = DEFAULT_REVERT_GAS_UNITS
    max_tx_gas_units: int = DEFAULT_SAFE_TX_GAS_CAP
    min_net_profit_usd: Decimal = _D("2")
    atom_contested_debt_usd: Decimal = _D("50000")
    atom_contested_gross_comp_usd: Decimal = _D("250")
    atom_peak_gross_comp_usd: Decimal = _D("1000")
    force_atom_competition: bool = False
    atom_win_probability: Decimal = _D("0.20")
    public_tail_win_probability: Decimal = _D("0.65")
    require_positive_risk_adjusted_ev: bool = False
    recovery_mode_cap_at_mcr: bool = True
    priority_mode: str = PRIORITY_WORST_ICR_FIRST
    max_oracle_age_ms: int = 15_000
    max_trove_age_ms: int = 60_000
    max_gas_age_ms: int = 15_000
    shock_rungs_pct: tuple[Decimal, ...] = DEFAULT_SHOCK_RUNGS_PCT

    def __post_init__(self) -> None:
        raw_branches = DEFAULT_BRANCH_SPECS if self.branches is None else self.branches
        if not isinstance(raw_branches, Mapping) or not raw_branches:
            raise ValueError("branches must be a non-empty mapping of branch -> BranchSpec")
        norm_branches: dict[str, BranchSpec] = {}
        for key, spec in raw_branches.items():
            if not isinstance(spec, BranchSpec):
                raise ValueError(f"branch {key!r} must be a BranchSpec instance")
            canon_key = _normalize_branch_name(key)
            if canon_key != spec.branch:
                raise ValueError(f"branch key {key!r} does not match spec.branch {spec.branch!r}")
            norm_branches[canon_key] = spec

        feusd_px = _strict_decimal(self.feusd_price_usd, "feusd_price_usd")
        if feusd_px <= _ZERO:
            raise ValueError("feusd_price_usd must be strictly positive")

        base_gas = _strict_int(self.batch_base_gas_units, "batch_base_gas_units", 0, HYPEREVM_SMALL_BLOCK_GAS_CEILING)
        per_trove_gas = _strict_int(self.per_trove_gas_units, "per_trove_gas_units", 1, HYPEREVM_SMALL_BLOCK_GAS_CEILING)
        revert_gas = _strict_int(self.revert_gas_units, "revert_gas_units", 0, HYPEREVM_SMALL_BLOCK_GAS_CEILING)
        max_tx_gas = _strict_int(self.max_tx_gas_units, "max_tx_gas_units", 1, HYPEREVM_SMALL_BLOCK_GAS_CEILING)

        min_net = _strict_decimal(self.min_net_profit_usd, "min_net_profit_usd")
        if min_net < _ZERO:
            raise ValueError("min_net_profit_usd must be >= 0")

        atom_debt = _strict_decimal(self.atom_contested_debt_usd, "atom_contested_debt_usd")
        if atom_debt <= _ZERO:
            raise ValueError("atom_contested_debt_usd must be strictly positive")
        atom_comp = _strict_decimal(self.atom_contested_gross_comp_usd, "atom_contested_gross_comp_usd")
        if atom_comp <= _ZERO:
            raise ValueError("atom_contested_gross_comp_usd must be strictly positive")
        atom_peak = _strict_decimal(self.atom_peak_gross_comp_usd, "atom_peak_gross_comp_usd")
        if atom_peak < atom_comp:
            raise ValueError("atom_peak_gross_comp_usd must be >= atom_contested_gross_comp_usd")

        if type(self.force_atom_competition) is not bool:
            raise ValueError("force_atom_competition must be bool")
        if type(self.require_positive_risk_adjusted_ev) is not bool:
            raise ValueError("require_positive_risk_adjusted_ev must be bool")
        if type(self.recovery_mode_cap_at_mcr) is not bool:
            raise ValueError("recovery_mode_cap_at_mcr must be bool")

        atom_wp = _strict_decimal(self.atom_win_probability, "atom_win_probability")
        if not _ZERO < atom_wp <= _ONE:
            raise ValueError("atom_win_probability must lie in (0, 1]")
        pub_wp = _strict_decimal(self.public_tail_win_probability, "public_tail_win_probability")
        if not _ZERO < pub_wp <= _ONE:
            raise ValueError("public_tail_win_probability must lie in (0, 1]")

        if self.priority_mode not in VALID_PRIORITY_MODES:
            raise ValueError(f"priority_mode must be one of {sorted(VALID_PRIORITY_MODES)}")

        max_o_age = _strict_int(self.max_oracle_age_ms, "max_oracle_age_ms", 0)
        max_t_age = _strict_int(self.max_trove_age_ms, "max_trove_age_ms", 0)
        max_g_age = _strict_int(self.max_gas_age_ms, "max_gas_age_ms", 0)

        rungs: list[Decimal] = []
        for r in self.shock_rungs_pct:
            rd = _strict_decimal(r, "shock_rungs_pct")
            if not -_HUNDRED < rd <= _ZERO:
                raise ValueError(f"shock_rungs_pct entry must lie in (-100, 0], got {rd}")
            rungs.append(rd)
        if not rungs:
            raise ValueError("shock_rungs_pct must be non-empty")

        object.__setattr__(self, "branches", norm_branches)
        object.__setattr__(self, "feusd_price_usd", feusd_px)
        object.__setattr__(self, "batch_base_gas_units", base_gas)
        object.__setattr__(self, "per_trove_gas_units", per_trove_gas)
        object.__setattr__(self, "revert_gas_units", revert_gas)
        object.__setattr__(self, "max_tx_gas_units", max_tx_gas)
        object.__setattr__(self, "min_net_profit_usd", min_net)
        object.__setattr__(self, "atom_contested_debt_usd", atom_debt)
        object.__setattr__(self, "atom_contested_gross_comp_usd", atom_comp)
        object.__setattr__(self, "atom_peak_gross_comp_usd", atom_peak)
        object.__setattr__(self, "atom_win_probability", atom_wp)
        object.__setattr__(self, "public_tail_win_probability", pub_wp)
        object.__setattr__(self, "max_oracle_age_ms", max_o_age)
        object.__setattr__(self, "max_trove_age_ms", max_t_age)
        object.__setattr__(self, "max_gas_age_ms", max_g_age)
        object.__setattr__(self, "shock_rungs_pct", tuple(rungs))


# ---------------------------------------------------------------------------
# Internal Telemetry Parsing (fail closed on malformed / stale / NaN / <= 0)
# ---------------------------------------------------------------------------


def _parse_gas_context(
    gas_ctx: GasContext | Mapping,
    cfg: WatcherConfig,
    *,
    now_ms: int | None,
) -> tuple[dict | None, int | None, list[str]]:
    """Validate gas context and resolve explicit clock; return (parsed, now_ms, reasons)."""
    reasons: list[str] = []
    if isinstance(gas_ctx, Mapping):
        _check_mapping_tree(gas_ctx)
        raw = dict(gas_ctx)
    elif isinstance(gas_ctx, GasContext):
        raw = {f.name: getattr(gas_ctx, f.name) for f in fields(GasContext)}
    else:
        return None, None, ["INVALID_GAS_CONTEXT_TYPE"]

    ctx_now = raw.get("now_ms")
    resolved_now: int | None = None
    if now_ms is not None:
        if type(now_ms) is not int or not 0 <= now_ms <= _MAX_TIMESTAMP_MS:
            reasons.append("INVALID_CLOCK")
        else:
            resolved_now = now_ms
    if ctx_now is not None:
        if type(ctx_now) is not int or not 0 <= ctx_now <= _MAX_TIMESTAMP_MS:
            reasons.append("INVALID_GAS_CLOCK")
        elif resolved_now is not None and ctx_now != resolved_now:
            reasons.append("CLOCK_MISMATCH")
        elif resolved_now is None:
            resolved_now = ctx_now
    if resolved_now is None and "INVALID_CLOCK" not in reasons and "INVALID_GAS_CLOCK" not in reasons:
        reasons.append("MISSING_CLOCK")

    raw_ts = raw.get("timestamp_ms")
    ts_ms: int | None = None
    if type(raw_ts) is not int or not 0 <= raw_ts <= _MAX_TIMESTAMP_MS:
        reasons.append("INVALID_GAS_TIMESTAMP")
    else:
        ts_ms = raw_ts
        if resolved_now is not None:
            if ts_ms > resolved_now:
                reasons.append("FUTURE_GAS_CONTEXT")
            elif resolved_now - ts_ms > cfg.max_gas_age_ms:
                reasons.append("STALE_GAS_CONTEXT")

    using_big = raw.get("using_big_blocks", False)
    if type(using_big) is not bool:
        reasons.append("INVALID_BIG_BLOCKS_FLAG")
    elif using_big:
        reasons.append("BIG_BLOCKS_DISALLOWED")

    raw_blk_limit = raw.get("block_gas_limit", HYPEREVM_SMALL_BLOCK_GAS_CEILING)
    blk_limit: int | None = None
    if type(raw_blk_limit) is not int or raw_blk_limit <= 0:
        reasons.append("INVALID_BLOCK_GAS_LIMIT")
    else:
        blk_limit = raw_blk_limit

    try:
        base_fee = _strict_decimal(raw.get("base_fee_gwei"), "base_fee_gwei")
        if base_fee < _ZERO:
            reasons.append("NEGATIVE_BASE_FEE_GWEI")
    except ValueError:
        base_fee = _ZERO
        reasons.append("INVALID_BASE_FEE_GWEI")

    try:
        hype_px = _strict_decimal(raw.get("hype_price_usd"), "hype_price_usd")
        if hype_px <= _ZERO:
            reasons.append("NON_POSITIVE_HYPE_PRICE")
    except ValueError:
        hype_px = _ZERO
        reasons.append("INVALID_HYPE_PRICE")

    try:
        pub_prio = _strict_decimal(
            raw.get("public_tail_priority_gwei", DEFAULT_PUBLIC_TAIL_PRIORITY_GWEI),
            "public_tail_priority_gwei",
        )
        if pub_prio < _ZERO:
            reasons.append("NEGATIVE_PUBLIC_PRIORITY_GWEI")
    except ValueError:
        pub_prio = _ZERO
        reasons.append("INVALID_PUBLIC_PRIORITY_GWEI")

    try:
        atom_min = _strict_decimal(
            raw.get("atom_priority_gwei_min", DEFAULT_ATOM_PRIORITY_GWEI_MIN),
            "atom_priority_gwei_min",
        )
        if atom_min < _ZERO:
            reasons.append("NEGATIVE_ATOM_PRIORITY_GWEI")
    except ValueError:
        atom_min = _ZERO
        reasons.append("INVALID_ATOM_PRIORITY_GWEI")

    try:
        atom_max = _strict_decimal(
            raw.get("atom_priority_gwei_max", DEFAULT_ATOM_PRIORITY_GWEI_MAX),
            "atom_priority_gwei_max",
        )
        if atom_max < _ZERO:
            reasons.append("NEGATIVE_ATOM_PRIORITY_GWEI")
    except ValueError:
        atom_max = _ZERO
        reasons.append("INVALID_ATOM_PRIORITY_GWEI")

    if "INVALID_ATOM_PRIORITY_GWEI" not in reasons and "NEGATIVE_ATOM_PRIORITY_GWEI" not in reasons:
        if atom_max < atom_min:
            reasons.append("ATOM_PRIORITY_RANGE_INVERTED")

    atom_override: Decimal | None = None
    if raw.get("atom_priority_gwei") is not None:
        try:
            atom_override = _strict_decimal(raw["atom_priority_gwei"], "atom_priority_gwei")
            if atom_override < _ZERO:
                reasons.append("NEGATIVE_ATOM_PRIORITY_GWEI")
        except ValueError:
            reasons.append("INVALID_ATOM_PRIORITY_GWEI")

    if reasons or resolved_now is None or blk_limit is None or ts_ms is None:
        return None, resolved_now, sorted(set(reasons))

    effective_cap = min(cfg.max_tx_gas_units, blk_limit, HYPEREVM_SMALL_BLOCK_GAS_CEILING)
    return (
        {
            "base_fee_gwei": base_fee,
            "hype_price_usd": hype_px,
            "timestamp_ms": ts_ms,
            "now_ms": resolved_now,
            "public_tail_priority_gwei": pub_prio,
            "atom_priority_gwei_min": atom_min,
            "atom_priority_gwei_max": atom_max,
            "atom_priority_gwei": atom_override,
            "block_gas_limit": blk_limit,
            "effective_tx_gas_cap": effective_cap,
            "using_big_blocks": False,
        },
        resolved_now,
        [],
    )


def _parse_oracle_entry(
    raw_entry: object,
    *,
    now_ms: int,
    max_oracle_age_ms: int,
) -> tuple[dict | None, str | None]:
    """Validate one oracle price entry. Returns (parsed_dict, error_code)."""
    if isinstance(raw_entry, OraclePrice):
        raw_px = raw_entry.price_usd
        raw_ts = raw_entry.timestamp_ms
        source = raw_entry.source if isinstance(raw_entry.source, str) else "felix_price_feed"
    elif isinstance(raw_entry, Mapping):
        _check_mapping_tree(raw_entry)
        raw_px = raw_entry.get("price_usd", raw_entry.get("price"))
        raw_ts = raw_entry.get("timestamp_ms")
        source = str(raw_entry.get("source", "felix_price_feed"))
    else:
        return None, "INVALID_ORACLE_ENTRY"

    if raw_px is None:
        return None, "MISSING_ORACLE_PRICE"
    try:
        px = _strict_decimal(raw_px, "price_usd")
    except ValueError:
        return None, "NON_FINITE_ORACLE_PRICE"
    if px <= _ZERO:
        return None, "NON_POSITIVE_ORACLE_PRICE"

    if type(raw_ts) is not int or not 0 <= raw_ts <= _MAX_TIMESTAMP_MS:
        return None, "INVALID_ORACLE_TIMESTAMP"
    if raw_ts > now_ms:
        return None, "FUTURE_ORACLE_PRICE"
    if now_ms - raw_ts > max_oracle_age_ms:
        return None, "STALE_ORACLE_PRICE"

    return (
        {
            "price_usd": px,
            "timestamp_ms": raw_ts,
            "age_ms": now_ms - raw_ts,
            "source": mask_addresses(source)[:64],
        },
        None,
    )


def _parse_trove_input(
    raw_trove: TrovePosition | Mapping,
    *,
    cfg: WatcherConfig,
    now_ms: int,
) -> tuple[dict | None, str | None, str]:
    """Validate one trove telemetry record; fail closed on any malformed/stale/<=0 value."""
    if isinstance(raw_trove, Mapping):
        _check_mapping_tree(raw_trove)
        data = dict(raw_trove)
    elif isinstance(raw_trove, TrovePosition):
        data = {f.name: getattr(raw_trove, f.name) for f in fields(TrovePosition)}
    else:
        return None, "INVALID_TROVE_TYPE", "unknown"

    raw_id = data.get("trove_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None, "MISSING_TROVE_ID", "unknown"
    trove_id = mask_addresses(raw_id.strip())
    if _HOST_PATH_RE.search(trove_id):
        return None, "INVALID_TROVE_ID", "redacted"

    raw_branch = data.get("branch")
    try:
        branch = _normalize_branch_name(raw_branch, cfg.branches)
    except ValueError:
        return None, "INVALID_BRANCH", trove_id
    if branch not in cfg.branches:
        return None, "UNKNOWN_BRANCH", trove_id

    raw_ts = data.get("timestamp_ms")
    if type(raw_ts) is not int or not 0 <= raw_ts <= _MAX_TIMESTAMP_MS:
        return None, "INVALID_TROVE_TIMESTAMP", trove_id
    if raw_ts > now_ms:
        return None, "FUTURE_TROVE_TELEMETRY", trove_id
    if now_ms - raw_ts > cfg.max_trove_age_ms:
        return None, "STALE_TROVE_TELEMETRY", trove_id

    try:
        coll = _strict_decimal(data.get("collateral_qty"), "collateral_qty")
    except ValueError:
        return None, "NON_FINITE_COLLATERAL", trove_id
    if coll <= _ZERO:
        return None, "NON_POSITIVE_COLLATERAL", trove_id

    try:
        debt = _strict_decimal(data.get("debt_feusd"), "debt_feusd")
    except ValueError:
        return None, "NON_FINITE_DEBT", trove_id
    if debt <= _ZERO:
        return None, "NON_POSITIVE_DEBT", trove_id

    try:
        rate_bps = _strict_decimal(data.get("annual_interest_rate_bps", _D("500")), "annual_interest_rate_bps")
    except ValueError:
        return None, "INVALID_INTEREST_RATE", trove_id
    if rate_bps < _ZERO:
        return None, "NEGATIVE_INTEREST_RATE", trove_id

    owner_raw = data.get("owner_label", "")
    owner_label = mask_addresses(owner_raw if isinstance(owner_raw, str) else "")[:64]

    return (
        {
            "trove_id": trove_id,
            "branch": branch,
            "collateral_qty": coll,
            "debt_feusd": debt,
            "timestamp_ms": raw_ts,
            "annual_interest_rate_bps": rate_bps,
            "owner_label": owner_label,
        },
        None,
        trove_id,
    )


# ---------------------------------------------------------------------------
# Gas, Priority-Fee & RedStone Atom Competition Pricing
# ---------------------------------------------------------------------------


def _compute_atom_priority_gwei(
    gross_comp_usd: Decimal,
    gas: Mapping[str, object],
    cfg: WatcherConfig,
) -> Decimal:
    """Deterministic RedStone Atom priority bid in gwei (3,500-4,300 gwei default band)."""
    override = gas["atom_priority_gwei"]
    if override is not None:
        return override  # type: ignore[return-value]
    lo: Decimal = gas["atom_priority_gwei_min"]  # type: ignore[assignment]
    hi: Decimal = gas["atom_priority_gwei_max"]  # type: ignore[assignment]
    if hi == lo:
        return lo
    floor_comp = cfg.atom_contested_gross_comp_usd
    peak_comp = cfg.atom_peak_gross_comp_usd
    if gross_comp_usd <= floor_comp or peak_comp == floor_comp:
        return lo
    if gross_comp_usd >= peak_comp:
        return hi
    with localcontext(_CTX):
        frac = (gross_comp_usd - floor_comp) / (peak_comp - floor_comp)
        return lo + frac * (hi - lo)


def _gas_cost_usd(gas_units: int, gwei: Decimal, hype_price_usd: Decimal) -> Decimal:
    with localcontext(_CTX):
        return _D(gas_units) * gwei * GWEI_TO_HYPE * hype_price_usd


# ---------------------------------------------------------------------------
# Pure Deterministic Felix CDP Evaluator
# ---------------------------------------------------------------------------


def _fail_closed_report(
    *,
    now_ms: int | None,
    reasons: list[str],
    cfg: WatcherConfig,
    rejected_troves: list[dict] | None = None,
) -> dict:
    payload: dict = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "zero_capital_required": ZERO_CAPITAL_REQUIRED,
        "flash_loan_required": FLASH_LOAN_REQUIRED,
        "status": "FAIL_CLOSED",
        "fail_closed": True,
        "fail_closed_reasons": sorted(set(reasons)),
        "now_ms": now_ms,
        "effective_tx_gas_cap": min(cfg.max_tx_gas_units, HYPEREVM_SMALL_BLOCK_GAS_CEILING),
        "small_block_gas_ceiling": HYPEREVM_SMALL_BLOCK_GAS_CEILING,
        "feusd_price_usd": cfg.feusd_price_usd,
        "summary": {
            "total_troves_input": len(rejected_troves or []),
            "valid_troves": 0,
            "rejected_troves": len(rejected_troves or []),
            "liquidatable_troves": 0,
            "actionable_troves": 0,
            "deferred_troves": 0,
            "branches_evaluated": 0,
            "branches_fail_closed": len(cfg.branches),
            "branches_in_recovery_mode": [],
            "liquidatable_debt_usd": _ZERO,
            "gross_comp_usd": _ZERO,
            "actionable_gross_comp_usd": _ZERO,
            "total_gas_usd": _ZERO,
            "expected_net_profit_usd": _ZERO,
            "batch_net_ev_usd": _ZERO,
            "risk_adjusted_net_profit_usd": _ZERO,
            "block_gas_used": 0,
        },
        "branches": {},
        "troves": [],
        "liquidatable_troves": [],
        "batch_plans": [],
        "block_plan": {
            "small_block_gas_ceiling": HYPEREVM_SMALL_BLOCK_GAS_CEILING,
            "effective_tx_gas_cap": min(cfg.max_tx_gas_units, HYPEREVM_SMALL_BLOCK_GAS_CEILING),
            "total_block_gas_used": 0,
            "batch_count": 0,
            "included_trove_count": 0,
            "expected_net_profit_usd": _ZERO,
            "batches": [],
            "deferred_troves": [],
            "zero_capital_required": ZERO_CAPITAL_REQUIRED,
            "flash_loan_required": FLASH_LOAN_REQUIRED,
            "dry_run_only": True,
            "requires_owner_approval": True,
        },
        "rejected_troves": rejected_troves or [],
    }
    canonical = _canonical_bytes(payload)
    ready = json.loads(canonical.decode("ascii"))
    ready["plan_sha256"] = hashlib.sha256(canonical).hexdigest()
    return ready


def evaluate_felix_cdps(
    troves: Iterable[TrovePosition | Mapping],
    prices: Mapping[str, OraclePrice | Mapping],
    gas_ctx: GasContext | Mapping,
    cfg: WatcherConfig | None = None,
    *,
    now_ms: int | None = None,
) -> dict:
    """Pure deterministic Felix CDP (feUSD Liquity V2) liquidation & economics evaluator.

    Zero I/O, zero network calls, zero wall-clock reads. Uses exact 60-digit ``Decimal``
    arithmetic and fails closed on missing, stale, future-dated, NaN, Inf, zero, or
    negative oracle prices, collateral reserves, debt, or gas telemetry.
    """
    config = WatcherConfig() if cfg is None else cfg
    if not isinstance(config, WatcherConfig):
        raise ValueError("cfg must be a WatcherConfig instance or None")

    # 1. Validate gas context & explicit clock (fail closed across entire eval if bad).
    gas, resolved_now, gas_reasons = _parse_gas_context(gas_ctx, config, now_ms=now_ms)
    if gas is None or resolved_now is None:
        return _fail_closed_report(now_ms=resolved_now, reasons=gas_reasons, cfg=config)

    if not isinstance(prices, Mapping):
        return _fail_closed_report(now_ms=resolved_now, reasons=["INVALID_PRICES_MAPPING"], cfg=config)
    _check_mapping_tree(prices)

    # 2. Resolve optional feUSD price override (if supplied, must pass strict checks).
    feusd_price_usd = config.feusd_price_usd
    normalized_prices: dict[str, object] = {}
    for k, v in prices.items():
        if not isinstance(k, str) or not k.strip():
            return _fail_closed_report(now_ms=resolved_now, reasons=["INVALID_PRICE_KEY"], cfg=config)
        low = k.strip().lower()
        if low == "feusd":
            parsed_feusd, err = _parse_oracle_entry(
                v, now_ms=resolved_now, max_oracle_age_ms=config.max_oracle_age_ms
            )
            if parsed_feusd is None:
                return _fail_closed_report(
                    now_ms=resolved_now,
                    reasons=[f"FEUSD_{err or 'INVALID_ORACLE_PRICE'}"],
                    cfg=config,
                )
            feusd_price_usd = parsed_feusd["price_usd"]
        else:
            canon = _normalize_branch_name(k, config.branches)
            normalized_prices[canon] = v

    # 3. Validate each configured branch's oracle price independently (fail closed per branch).
    branch_oracles: dict[str, dict] = {}
    branch_oracle_errors: dict[str, str] = {}
    for bname in config.branches:
        if bname not in normalized_prices:
            branch_oracle_errors[bname] = "MISSING_ORACLE_PRICE"
            continue
        parsed_px, err = _parse_oracle_entry(
            normalized_prices[bname],
            now_ms=resolved_now,
            max_oracle_age_ms=config.max_oracle_age_ms,
        )
        if parsed_px is None:
            branch_oracle_errors[bname] = err or "INVALID_ORACLE_PRICE"
        else:
            branch_oracles[bname] = parsed_px

    # 4. Parse and validate troves; reject malformed / duplicate / stale / <= 0 / bad-oracle troves.
    raw_trove_list = list(troves)
    seen_ids: set[str] = set()
    valid_by_branch: dict[str, list[dict]] = {b: [] for b in config.branches}
    rejected_troves: list[dict] = []

    for raw_item in raw_trove_list:
        parsed_trove, err, tid = _parse_trove_input(raw_item, cfg=config, now_ms=resolved_now)
        if parsed_trove is None:
            rejected_troves.append({"trove_id": tid, "reason": err or "INVALID_TROVE"})
            continue
        if tid in seen_ids:
            rejected_troves.append({
                "trove_id": tid,
                "branch": parsed_trove["branch"],
                "reason": "DUPLICATE_TROVE_ID",
            })
            continue
        seen_ids.add(tid)
        bname = parsed_trove["branch"]
        if bname in branch_oracle_errors:
            rejected_troves.append({
                "trove_id": tid,
                "branch": bname,
                "reason": branch_oracle_errors[bname],
            })
            continue
        valid_by_branch[bname].append(parsed_trove)

    # 5. Evaluate branch TCR, Recovery Mode, and every valid trove in 60-digit Decimal.
    effective_tx_gas_cap: int = gas["effective_tx_gas_cap"]
    single_gas_units = config.batch_base_gas_units + config.per_trove_gas_units
    base_fee_gwei: Decimal = gas["base_fee_gwei"]
    hype_price_usd: Decimal = gas["hype_price_usd"]
    pub_prio_gwei: Decimal = gas["public_tail_priority_gwei"]
    atom_min_gwei: Decimal = gas["atom_priority_gwei_min"]

    branches_out: dict[str, dict] = {}
    all_evaluated_troves: list[dict] = []
    liquidatable_troves: list[dict] = []
    branches_in_recovery: list[str] = []
    branch_state_live: dict[str, dict] = {}

    with localcontext(_CTX):
        for bname in sorted(config.branches):
            spec = config.branches[bname]
            if bname in branch_oracle_errors:
                branches_out[bname] = {
                    "branch": bname,
                    "status": "FAIL_CLOSED",
                    "fail_closed_reason": branch_oracle_errors[bname],
                    "price_usd": None,
                    "mcr": spec.mcr,
                    "ccr": spec.ccr,
                    "gas_compensation_feusd": spec.gas_compensation_feusd,
                    "coll_gas_comp_rate": spec.coll_gas_comp_rate,
                    "trove_count": 0,
                    "total_collateral_qty": _ZERO,
                    "total_collateral_usd": _ZERO,
                    "total_debt_feusd": _ZERO,
                    "tcr": None,
                    "mode": "FAIL_CLOSED",
                    "recovery_mode": False,
                    "liquidatable_count": 0,
                    "actionable_count": 0,
                }
                continue

            oracle = branch_oracles[bname]
            price_usd: Decimal = oracle["price_usd"]
            b_troves = valid_by_branch[bname]

            total_coll_qty = sum((t["collateral_qty"] for t in b_troves), _ZERO)
            total_debt = sum((t["debt_feusd"] for t in b_troves), _ZERO)
            total_coll_usd = total_coll_qty * price_usd

            if total_debt > _ZERO:
                tcr: Decimal | None = total_coll_usd / total_debt
                # Exact cross-multiplication: TCR < CCR <=> total_coll_usd < CCR * total_debt
                recovery_mode = total_coll_usd < (spec.ccr * total_debt)
            else:
                tcr = None
                recovery_mode = False

            if recovery_mode:
                branches_in_recovery.append(bname)

            branch_state_live[bname] = {
                "spec": spec,
                "price_usd": price_usd,
                "total_coll_qty": total_coll_qty,
                "total_debt": total_debt,
                "remaining_sp": spec.stability_pool_feusd,
            }

            b_liq_count = 0
            b_act_count = 0

            for t in b_troves:
                coll_qty: Decimal = t["collateral_qty"]
                debt: Decimal = t["debt_feusd"]
                coll_usd = coll_qty * price_usd
                icr = coll_usd / debt
                p_liq_mcr = (spec.mcr * debt) / coll_qty
                distance_to_mcr_bps = ((price_usd - p_liq_mcr) / price_usd) * _BPS

                is_bad_debt = coll_usd < debt
                below_mcr = coll_usd < (spec.mcr * debt)
                below_tcr = (total_debt > _ZERO) and (coll_usd * total_debt < total_coll_usd * debt)

                if below_mcr:
                    is_liquidatable = True
                    trigger_mode = "RECOVERY_ICR_BELOW_MCR" if recovery_mode else "NORMAL_ICR_BELOW_MCR"
                    risk_tier = "LIQUIDATABLE_NOW"
                    liquidated_coll_qty = coll_qty
                    surplus_coll_qty = _ZERO
                elif recovery_mode and below_tcr:
                    if spec.stability_pool_feusd is not None and spec.stability_pool_feusd < debt:
                        is_liquidatable = False
                        trigger_mode = "RECOVERY_SP_INSUFFICIENT"
                        risk_tier = "RECOVERY_SP_BLOCKED"
                        liquidated_coll_qty = _ZERO
                        surplus_coll_qty = _ZERO
                    else:
                        is_liquidatable = True
                        trigger_mode = "RECOVERY_ICR_BELOW_TCR"
                        risk_tier = "LIQUIDATABLE_RECOVERY"
                        if config.recovery_mode_cap_at_mcr:
                            capped_coll = (spec.mcr * debt) / price_usd
                            liquidated_coll_qty = min(coll_qty, capped_coll)
                            surplus_coll_qty = coll_qty - liquidated_coll_qty
                        else:
                            liquidated_coll_qty = coll_qty
                            surplus_coll_qty = _ZERO
                else:
                    is_liquidatable = False
                    trigger_mode = "HEALTHY"
                    if distance_to_mcr_bps < _D(100):
                        risk_tier = "IMMINENT_UNDER_100BP"
                    elif distance_to_mcr_bps <= _D(500):
                        risk_tier = "WATCH_100_500BP"
                    else:
                        risk_tier = "SAFE"
                    liquidated_coll_qty = coll_qty  # hypothetical full-seize projection for watch table
                    surplus_coll_qty = _ZERO

                # Exact liquidator compensation formula (zero capital & zero flash loan required)
                comp_base_coll = liquidated_coll_qty if is_liquidatable else coll_qty
                raw_coll_comp_qty = spec.coll_gas_comp_rate * comp_base_coll
                if spec.coll_gas_comp_cap is not None:
                    coll_gas_comp_qty = min(raw_coll_comp_qty, spec.coll_gas_comp_cap)
                else:
                    coll_gas_comp_qty = raw_coll_comp_qty
                coll_gas_comp_usd = coll_gas_comp_qty * price_usd
                gas_comp_feusd_usd = spec.gas_compensation_feusd * feusd_price_usd
                gross_comp_usd = gas_comp_feusd_usd + coll_gas_comp_usd

                # Competition tier & priority fee modeling
                is_atom_contested = (
                    config.force_atom_competition
                    or debt >= config.atom_contested_debt_usd
                    or gross_comp_usd >= config.atom_contested_gross_comp_usd
                )
                competition_tier = COMPETITION_ATOM if is_atom_contested else COMPETITION_PUBLIC_TAIL
                priority_fee_gwei = (
                    _compute_atom_priority_gwei(gross_comp_usd, gas, config)
                    if is_atom_contested
                    else pub_prio_gwei
                )

                base_gas_usd = _gas_cost_usd(single_gas_units, base_fee_gwei, hype_price_usd)
                priority_bid_usd = _gas_cost_usd(single_gas_units, priority_fee_gwei, hype_price_usd)
                total_gas_usd = base_gas_usd + priority_bid_usd
                net_ev_usd = gross_comp_usd - base_gas_usd - priority_bid_usd

                # Atom stress comparison & max profitable priority fee (gwei cutoff)
                atom_stress_bid_usd = _gas_cost_usd(single_gas_units, atom_min_gwei, hype_price_usd)
                atom_stress_net_ev_usd = gross_comp_usd - base_gas_usd - atom_stress_bid_usd

                bid_budget = gross_comp_usd - base_gas_usd - config.min_net_profit_usd
                gas_usd_per_gwei = _D(single_gas_units) * GWEI_TO_HYPE * hype_price_usd
                max_prof_gwei = bid_budget / gas_usd_per_gwei if bid_budget > _ZERO else _ZERO

                win_prob = config.atom_win_probability if is_atom_contested else config.public_tail_win_probability
                revert_gas_usd = _gas_cost_usd(
                    config.revert_gas_units, base_fee_gwei + priority_fee_gwei, hype_price_usd
                )
                risk_adjusted_ev_usd = win_prob * net_ev_usd - (_ONE - win_prob) * revert_gas_usd

                fits_gas_cap = single_gas_units <= effective_tx_gas_cap
                profitable_if_won = net_ev_usd >= config.min_net_profit_usd
                profitable_risk_adj = risk_adjusted_ev_usd > _ZERO

                skip_reason: str | None = None
                if not is_liquidatable:
                    should_liquidate = False
                    skip_reason = trigger_mode
                elif not fits_gas_cap:
                    should_liquidate = False
                    skip_reason = "EXCEEDS_SMALL_BLOCK_GAS_CAP"
                elif not profitable_if_won:
                    should_liquidate = False
                    skip_reason = "BELOW_MIN_NET_EV"
                elif config.require_positive_risk_adjusted_ev and not profitable_risk_adj:
                    should_liquidate = False
                    skip_reason = "NEGATIVE_RISK_ADJUSTED_EV"
                else:
                    should_liquidate = True

                row = {
                    "trove_id": t["trove_id"],
                    "branch": bname,
                    "owner_label": t["owner_label"],
                    "collateral_qty": coll_qty,
                    "collateral_price_usd": price_usd,
                    "collateral_usd": coll_usd,
                    "debt_feusd": debt,
                    "debt_usd": debt * feusd_price_usd,
                    "annual_interest_rate_bps": t["annual_interest_rate_bps"],
                    "icr": icr,
                    "icr_pct": icr * _HUNDRED,
                    "mcr": spec.mcr,
                    "ccr": spec.ccr,
                    "branch_tcr": tcr,
                    "branch_recovery_mode": recovery_mode,
                    "p_liq_mcr": p_liq_mcr,
                    "distance_to_mcr_bps": distance_to_mcr_bps,
                    "is_bad_debt": is_bad_debt,
                    "is_liquidatable": is_liquidatable,
                    "trigger_mode": trigger_mode,
                    "risk_tier": risk_tier,
                    "liquidated_collateral_qty": liquidated_coll_qty if is_liquidatable else _ZERO,
                    "borrower_surplus_collateral_qty": surplus_coll_qty if is_liquidatable else _ZERO,
                    "gas_compensation_feusd": spec.gas_compensation_feusd,
                    "gas_comp_feusd_usd": gas_comp_feusd_usd,
                    "coll_gas_comp_rate": spec.coll_gas_comp_rate,
                    "coll_gas_comp_qty": coll_gas_comp_qty,
                    "coll_gas_comp_usd": coll_gas_comp_usd,
                    "gross_comp_usd": gross_comp_usd,
                    "competition_tier": competition_tier,
                    "estimated_gas_units": single_gas_units,
                    "base_fee_gwei": base_fee_gwei,
                    "priority_fee_gwei": priority_fee_gwei,
                    "base_gas_usd": base_gas_usd,
                    "priority_bid_usd": priority_bid_usd,
                    "total_gas_usd": total_gas_usd,
                    "net_ev_usd": net_ev_usd,
                    "max_profitable_priority_gwei": max_prof_gwei,
                    "atom_stress_net_ev_usd": atom_stress_net_ev_usd,
                    "expected_win_probability": win_prob,
                    "revert_gas_usd": revert_gas_usd,
                    "risk_adjusted_ev_usd": risk_adjusted_ev_usd,
                    "fits_small_block_gas_cap": fits_gas_cap,
                    "should_liquidate": should_liquidate,
                    "skip_reason": skip_reason,
                    "zero_capital_required": ZERO_CAPITAL_REQUIRED,
                    "flash_loan_required": FLASH_LOAN_REQUIRED,
                    "call_method": "TroveManager.liquidate(troveId)",
                    "dry_run_only": True,
                    "requires_owner_approval": True,
                }
                all_evaluated_troves.append(row)
                if is_liquidatable:
                    b_liq_count += 1
                    liquidatable_troves.append(row)
                if should_liquidate:
                    b_act_count += 1

            branches_out[bname] = {
                "branch": bname,
                "status": "OK",
                "fail_closed_reason": None,
                "price_usd": price_usd,
                "oracle_age_ms": oracle["age_ms"],
                "mcr": spec.mcr,
                "ccr": spec.ccr,
                "gas_compensation_feusd": spec.gas_compensation_feusd,
                "coll_gas_comp_rate": spec.coll_gas_comp_rate,
                "stability_pool_feusd": spec.stability_pool_feusd,
                "trove_count": len(b_troves),
                "total_collateral_qty": total_coll_qty,
                "total_collateral_usd": total_coll_usd,
                "total_debt_feusd": total_debt,
                "tcr": tcr,
                "tcr_pct": (tcr * _HUNDRED) if tcr is not None else None,
                "mode": "RECOVERY" if recovery_mode else "NORMAL",
                "recovery_mode": recovery_mode,
                "liquidatable_count": b_liq_count,
                "actionable_count": b_act_count,
            }

        # 6. Priority sorting (worst ICR first, largest net USD reward first — or NET_EV_DESC).
        def _priority_key(row: dict) -> tuple:
            if config.priority_mode == PRIORITY_NET_EV_DESC:
                return (-row["net_ev_usd"], row["icr"], row["branch"], row["trove_id"])
            return (row["icr"], -row["net_ev_usd"], row["branch"], row["trove_id"])

        all_evaluated_troves.sort(key=lambda r: (0 if r["is_liquidatable"] else 1, *_priority_key(r)))
        liquidatable_troves.sort(key=_priority_key)

        # 7. Sequential Recovery-Mode validation & small-block (< 2.5M gas) batch packing.
        #    Walk actionable troves in priority order within each branch to verify dynamic TCR
        #    restoration and SP balance, then partition into (branch, competition_tier) batches
        #    and pack into a single HyperEVM small block <= effective_tx_gas_cap <= 2,500,000.
        candidate_groups: dict[tuple[str, str], list[dict]] = {}
        deferred_troves: list[dict] = []

        # Group actionable troves per branch in priority order for sequential TCR / SP checks
        actionable_by_branch: dict[str, list[dict]] = {}
        for row in liquidatable_troves:
            if row["should_liquidate"]:
                actionable_by_branch.setdefault(row["branch"], []).append(row)

        for bname, rows in actionable_by_branch.items():
            st = branch_state_live[bname]
            spec = st["spec"]
            price_usd = st["price_usd"]
            rem_coll: Decimal = st["total_coll_qty"]
            rem_debt: Decimal = st["total_debt"]
            rem_sp: Decimal | None = st["remaining_sp"]

            for row in rows:
                is_recovery_only = row["trigger_mode"] == "RECOVERY_ICR_BELOW_TCR"
                if is_recovery_only:
                    cur_coll_usd = rem_coll * price_usd
                    still_recovery = rem_debt > _ZERO and cur_coll_usd < (spec.ccr * rem_debt)
                    still_below_tcr = rem_debt > _ZERO and (row["collateral_usd"] * rem_debt < cur_coll_usd * row["debt_feusd"])
                    if not still_recovery or not still_below_tcr:
                        deferred_troves.append({
                            "trove_id": row["trove_id"],
                            "branch": bname,
                            "icr": row["icr"],
                            "net_ev_usd": row["net_ev_usd"],
                            "reason": "RECOVERY_MODE_EXITED",
                            "dry_run_only": True,
                            "requires_owner_approval": True,
                        })
                        continue
                    if rem_sp is not None and rem_sp < row["debt_feusd"]:
                        deferred_troves.append({
                            "trove_id": row["trove_id"],
                            "branch": bname,
                            "icr": row["icr"],
                            "net_ev_usd": row["net_ev_usd"],
                            "reason": "RECOVERY_SP_EXHAUSTED",
                            "dry_run_only": True,
                            "requires_owner_approval": True,
                        })
                        continue

                # Update simulated post-liquidation branch totals (for Recovery Mode exit tracking)
                rem_coll = max(_ZERO, rem_coll - row["collateral_qty"])
                rem_debt = max(_ZERO, rem_debt - row["debt_feusd"])
                if rem_sp is not None:
                    rem_sp = max(_ZERO, rem_sp - row["debt_feusd"])

                candidate_groups.setdefault((bname, row["competition_tier"]), []).append(row)

        # Order groups by the best priority trove in each group so highest-priority work claims block gas first
        ordered_groups = sorted(
            candidate_groups.items(),
            key=lambda kv: _priority_key(kv[1][0]),
        )

        batch_plans: list[dict] = []
        total_block_gas_used = 0

        for (bname, comp_tier), group_rows in ordered_groups:
            remaining_block_gas = effective_tx_gas_cap - total_block_gas_used
            max_tx_allowed = min(effective_tx_gas_cap, remaining_block_gas)

            selected: list[dict] = []
            cur_priority_gwei = _ZERO
            cur_gross_usd = _ZERO
            cur_net_ev = _ZERO

            for row in group_rows:
                next_k = len(selected) + 1
                next_gas = config.batch_base_gas_units + next_k * config.per_trove_gas_units
                if next_gas > max_tx_allowed:
                    deferred_troves.append({
                        "trove_id": row["trove_id"],
                        "branch": bname,
                        "icr": row["icr"],
                        "net_ev_usd": row["net_ev_usd"],
                        "reason": "SMALL_BLOCK_GAS_CAP",
                        "dry_run_only": True,
                        "requires_owner_approval": True,
                    })
                    continue

                cand_prio = max(cur_priority_gwei, row["priority_fee_gwei"]) if selected else row["priority_fee_gwei"]
                cand_gross = cur_gross_usd + row["gross_comp_usd"]
                cand_base_usd = _gas_cost_usd(next_gas, base_fee_gwei, hype_price_usd)
                cand_prio_usd = _gas_cost_usd(next_gas, cand_prio, hype_price_usd)
                cand_net_ev = cand_gross - cand_base_usd - cand_prio_usd

                # Guard against marginal batch dilution when a higher priority fee applies
                if selected and cand_net_ev < cur_net_ev:
                    deferred_troves.append({
                        "trove_id": row["trove_id"],
                        "branch": bname,
                        "icr": row["icr"],
                        "net_ev_usd": row["net_ev_usd"],
                        "reason": "BATCH_MARGINAL_EV_NEGATIVE",
                        "dry_run_only": True,
                        "requires_owner_approval": True,
                    })
                    continue

                selected.append(row)
                cur_priority_gwei = cand_prio
                cur_gross_usd = cand_gross
                cur_net_ev = cand_net_ev

            if not selected:
                continue

            tx_gas = config.batch_base_gas_units + len(selected) * config.per_trove_gas_units
            tx_base_usd = _gas_cost_usd(tx_gas, base_fee_gwei, hype_price_usd)
            tx_prio_usd = _gas_cost_usd(tx_gas, cur_priority_gwei, hype_price_usd)
            tx_total_gas_usd = tx_base_usd + tx_prio_usd
            tx_net_ev = cur_gross_usd - tx_base_usd - tx_prio_usd
            tx_debt_usd = sum((r["debt_usd"] for r in selected), _ZERO)
            win_prob = config.atom_win_probability if comp_tier == COMPETITION_ATOM else config.public_tail_win_probability
            tx_revert_gas_usd = _gas_cost_usd(
                config.revert_gas_units, base_fee_gwei + cur_priority_gwei, hype_price_usd
            )
            tx_risk_adj_ev = win_prob * tx_net_ev - (_ONE - win_prob) * tx_revert_gas_usd

            total_block_gas_used += tx_gas
            batch_plans.append({
                "batch_index": len(batch_plans),
                "branch": bname,
                "competition_tier": comp_tier,
                "call_method": (
                    "TroveManager.liquidate(troveId)"
                    if len(selected) == 1
                    else "TroveManager.batchLiquidateTroves(troveIds)"
                ),
                "trove_ids": [r["trove_id"] for r in selected],
                "trove_count": len(selected),
                "worst_icr": min(r["icr"] for r in selected),
                "total_debt_usd": tx_debt_usd,
                "gross_comp_usd": cur_gross_usd,
                "estimated_gas_units": tx_gas,
                "base_fee_gwei": base_fee_gwei,
                "priority_fee_gwei": cur_priority_gwei,
                "base_gas_usd": tx_base_usd,
                "priority_bid_usd": tx_prio_usd,
                "total_gas_usd": tx_total_gas_usd,
                "net_ev_usd": tx_net_ev,
                "risk_adjusted_ev_usd": tx_risk_adj_ev,
                "zero_capital_required": ZERO_CAPITAL_REQUIRED,
                "flash_loan_required": FLASH_LOAN_REQUIRED,
                "dry_run_only": True,
                "requires_owner_approval": True,
            })

        # 8. Aggregate top-level summary metrics
        actionable_rows = [r for r in liquidatable_troves if r["should_liquidate"]]
        liq_debt_usd = sum((r["debt_usd"] for r in liquidatable_troves), _ZERO)
        liq_gross_usd = sum((r["gross_comp_usd"] for r in liquidatable_troves), _ZERO)
        act_gross_usd = sum((r["gross_comp_usd"] for r in actionable_rows), _ZERO)
        act_total_gas_usd = sum((r["total_gas_usd"] for r in actionable_rows), _ZERO)
        act_net_ev_usd = sum((r["net_ev_usd"] for r in actionable_rows), _ZERO)
        batch_net_ev_usd = sum((b["net_ev_usd"] for b in batch_plans), _ZERO)
        batch_risk_adj_usd = sum((b["risk_adjusted_ev_usd"] for b in batch_plans), _ZERO)

        any_branch_ok = any(b["status"] == "OK" for b in branches_out.values())
        any_branch_fc = any(b["status"] == "FAIL_CLOSED" for b in branches_out.values())
        if not any_branch_ok:
            overall_status = "FAIL_CLOSED"
        elif any_branch_fc:
            overall_status = "DEGRADED_PARTIAL_ORACLE"
        else:
            overall_status = "OK"

        fail_closed_reasons = sorted({
            f"{b}:{info['fail_closed_reason']}"
            for b, info in branches_out.items()
            if info["fail_closed_reason"]
        })

        payload: dict = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "three_plane_isolated": THREE_PLANE_ISOLATED,
            "zero_capital_required": ZERO_CAPITAL_REQUIRED,
            "flash_loan_required": FLASH_LOAN_REQUIRED,
            "status": overall_status,
            "fail_closed": overall_status == "FAIL_CLOSED",
            "fail_closed_reasons": fail_closed_reasons,
            "now_ms": resolved_now,
            "effective_tx_gas_cap": effective_tx_gas_cap,
            "small_block_gas_ceiling": HYPEREVM_SMALL_BLOCK_GAS_CEILING,
            "feusd_price_usd": feusd_price_usd,
            "gas_context": {
                "base_fee_gwei": base_fee_gwei,
                "hype_price_usd": hype_price_usd,
                "public_tail_priority_gwei": pub_prio_gwei,
                "atom_priority_gwei_min": gas["atom_priority_gwei_min"],
                "atom_priority_gwei_max": gas["atom_priority_gwei_max"],
                "atom_priority_gwei": gas["atom_priority_gwei"],
                "block_gas_limit": gas["block_gas_limit"],
                "effective_tx_gas_cap": effective_tx_gas_cap,
                "using_big_blocks": False,
                "timestamp_ms": gas["timestamp_ms"],
            },
            "summary": {
                "total_troves_input": len(raw_trove_list),
                "valid_troves": len(all_evaluated_troves),
                "rejected_troves": len(rejected_troves),
                "liquidatable_troves": len(liquidatable_troves),
                "actionable_troves": len(actionable_rows),
                "deferred_troves": len(deferred_troves),
                "branches_evaluated": sum(1 for b in branches_out.values() if b["status"] == "OK"),
                "branches_fail_closed": sum(1 for b in branches_out.values() if b["status"] == "FAIL_CLOSED"),
                "branches_in_recovery_mode": sorted(branches_in_recovery),
                "liquidatable_debt_usd": liq_debt_usd,
                "gross_comp_usd": liq_gross_usd,
                "actionable_gross_comp_usd": act_gross_usd,
                "total_gas_usd": act_total_gas_usd,
                "expected_net_profit_usd": act_net_ev_usd,
                "batch_net_ev_usd": batch_net_ev_usd,
                "risk_adjusted_net_profit_usd": batch_risk_adj_usd,
                "block_gas_used": total_block_gas_used,
            },
            "branches": branches_out,
            "troves": all_evaluated_troves,
            "liquidatable_troves": liquidatable_troves,
            "batch_plans": batch_plans,
            "block_plan": {
                "small_block_gas_ceiling": HYPEREVM_SMALL_BLOCK_GAS_CEILING,
                "effective_tx_gas_cap": effective_tx_gas_cap,
                "total_block_gas_used": total_block_gas_used,
                "batch_count": len(batch_plans),
                "included_trove_count": sum(b["trove_count"] for b in batch_plans),
                "expected_net_profit_usd": batch_net_ev_usd,
                "risk_adjusted_net_profit_usd": batch_risk_adj_usd,
                "batches": batch_plans,
                "deferred_troves": deferred_troves,
                "zero_capital_required": ZERO_CAPITAL_REQUIRED,
                "flash_loan_required": FLASH_LOAN_REQUIRED,
                "dry_run_only": True,
                "requires_owner_approval": True,
            },
            "rejected_troves": rejected_troves,
        }

    canonical = _canonical_bytes(payload)
    ready = json.loads(canonical.decode("ascii"))
    ready["plan_sha256"] = hashlib.sha256(canonical).hexdigest()
    return ready


# ---------------------------------------------------------------------------
# Stress Scenario Simulator: Felix CDP Liquidation Cliff Ladder
# ---------------------------------------------------------------------------


def _scale_price_entry(raw_entry: OraclePrice | Mapping, multiplier: Decimal) -> OraclePrice | dict:
    with localcontext(_CTX):
        if isinstance(raw_entry, OraclePrice):
            px = _strict_decimal(raw_entry.price_usd, "price_usd")
            return OraclePrice(
                asset=raw_entry.asset,
                price_usd=px * multiplier,
                timestamp_ms=raw_entry.timestamp_ms,
                source=raw_entry.source,
            )
        entry = dict(raw_entry)
        key = "price_usd" if "price_usd" in entry else "price"
        px = _strict_decimal(entry[key], key)
        entry[key] = px * multiplier
        return entry


def _scale_gas_hype(gas_ctx: GasContext | Mapping, multiplier: Decimal) -> GasContext | dict:
    with localcontext(_CTX):
        if isinstance(gas_ctx, GasContext):
            hype_px = _strict_decimal(gas_ctx.hype_price_usd, "hype_price_usd")
            return GasContext(
                base_fee_gwei=gas_ctx.base_fee_gwei,
                hype_price_usd=hype_px * multiplier,
                timestamp_ms=gas_ctx.timestamp_ms,
                now_ms=gas_ctx.now_ms,
                public_tail_priority_gwei=gas_ctx.public_tail_priority_gwei,
                atom_priority_gwei_min=gas_ctx.atom_priority_gwei_min,
                atom_priority_gwei_max=gas_ctx.atom_priority_gwei_max,
                atom_priority_gwei=gas_ctx.atom_priority_gwei,
                block_gas_limit=gas_ctx.block_gas_limit,
                using_big_blocks=gas_ctx.using_big_blocks,
            )
        scaled = dict(gas_ctx)
        scaled["hype_price_usd"] = _strict_decimal(scaled["hype_price_usd"], "hype_price_usd") * multiplier
        return scaled


def simulate_liquidation_cliff_ladder(
    troves: Iterable[TrovePosition | Mapping],
    prices: Mapping[str, OraclePrice | Mapping],
    gas_ctx: GasContext | Mapping,
    cfg: WatcherConfig | None = None,
    *,
    shock_rungs_pct: Sequence[Decimal | int | str] | None = None,
    shocked_branches: Iterable[str] | None = None,
    shock_hype_gas_price: bool = True,
    include_baseline: bool = True,
    now_ms: int | None = None,
) -> dict:
    """Simulate Felix CDP Liquidation Cliff Ladder across collateral price drops.

    Default stress rungs: ``0%`` (optional baseline), ``-5%``, ``-10%``, ``-15%``,
    ``-20%``, ``-25%``, ``-30%`` across ``WHYPE``, ``kHYPE``, ``UBTC``, ``UETH``.
    """
    config = WatcherConfig() if cfg is None else cfg
    if not isinstance(config, WatcherConfig):
        raise ValueError("cfg must be a WatcherConfig instance or None")

    raw_rungs = config.shock_rungs_pct if shock_rungs_pct is None else shock_rungs_pct
    parsed_rungs: list[Decimal] = []
    for r in raw_rungs:
        rd = _strict_decimal(r, "shock_rungs_pct")
        if not -_HUNDRED < rd <= _ZERO:
            raise ValueError(f"shock rung must lie in (-100, 0], got {rd}")
        parsed_rungs.append(rd)
    if include_baseline and _ZERO not in parsed_rungs:
        parsed_rungs.append(_ZERO)
    # Sort mildest to deepest: 0, -5, -10, -15, -20, -25, -30
    ordered_rungs = sorted(set(parsed_rungs), reverse=True)

    target_branches: set[str] = (
        set(config.branches.keys())
        if shocked_branches is None
        else {_normalize_branch_name(b, config.branches) for b in shocked_branches}
    )

    trove_list = list(troves)
    gas_parsed, resolved_now, gas_reasons = _parse_gas_context(gas_ctx, config, now_ms=now_ms)
    if not isinstance(prices, Mapping):
        gas_reasons = sorted(set([*gas_reasons, "INVALID_PRICES_MAPPING"]))
        gas_parsed = None
    else:
        _check_mapping_tree(prices)
    if gas_parsed is None or resolved_now is None:
        base_fc = _fail_closed_report(now_ms=resolved_now, reasons=gas_reasons, cfg=config)
        payload = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "status": "FAIL_CLOSED",
            "fail_closed": True,
            "fail_closed_reasons": base_fc["fail_closed_reasons"],
            "now_ms": resolved_now,
            "shocked_branches": sorted(target_branches),
            "rungs": [],
            "trove_count_monotone": True,
            "liquidatable_debt_monotone": True,
        }
        canon = _canonical_bytes(payload)
        ready = json.loads(canon.decode("ascii"))
        ready["ladder_sha256"] = hashlib.sha256(canon).hexdigest()
        return ready

    rungs_out: list[dict] = []
    prev_liq_count = 0
    prev_liq_debt = _ZERO
    count_monotone = True
    debt_monotone = True
    seen_liq_ids: set[str] = set()

    with localcontext(_CTX):
        for idx, shock_pct in enumerate(ordered_rungs):
            mult = _ONE + (shock_pct / _HUNDRED)
            shocked_prices: dict[str, OraclePrice | Mapping] = {}
            for k, v in prices.items():
                canon_k = "feUSD" if k.strip().lower() == "feusd" else _normalize_branch_name(k, config.branches)
                if canon_k in target_branches:
                    try:
                        shocked_prices[k] = _scale_price_entry(v, mult)
                    except (ValueError, KeyError, TypeError):
                        shocked_prices[k] = v  # preserve bad entry so evaluator fails closed
                else:
                    shocked_prices[k] = v

            hype_shocked = shock_hype_gas_price and bool({"WHYPE", "kHYPE"} & target_branches)
            rung_gas = _scale_gas_hype(gas_ctx, mult) if hype_shocked else gas_ctx

            ev = evaluate_felix_cdps(trove_list, shocked_prices, rung_gas, config, now_ms=resolved_now)
            cur_ids = {t["trove_id"] for t in ev["liquidatable_troves"]}
            newly_triggered = sorted(cur_ids - seen_liq_ids)
            seen_liq_ids |= cur_ids

            liq_count = int(ev["summary"]["liquidatable_troves"])
            liq_debt = _D(ev["summary"]["liquidatable_debt_usd"])
            if idx > 0:
                if liq_count < prev_liq_count:
                    count_monotone = False
                if liq_debt < prev_liq_debt:
                    debt_monotone = False
            prev_liq_count = liq_count
            prev_liq_debt = liq_debt

            rungs_out.append({
                "shock_pct": shock_pct,
                "price_multiplier": mult,
                "status": ev["status"],
                "liquidatable_trove_count": liq_count,
                "incremental_trove_count": len(newly_triggered),
                "newly_triggered_trove_ids": newly_triggered,
                "actionable_trove_count": int(ev["summary"]["actionable_troves"]),
                "deferred_trove_count": int(ev["summary"]["deferred_troves"]),
                "liquidatable_debt_usd": ev["summary"]["liquidatable_debt_usd"],
                "gross_comp_usd": ev["summary"]["gross_comp_usd"],
                "actionable_gross_comp_usd": ev["summary"]["actionable_gross_comp_usd"],
                "total_gas_usd": ev["summary"]["total_gas_usd"],
                "expected_net_profit_usd": ev["summary"]["expected_net_profit_usd"],
                "batch_net_ev_usd": ev["summary"]["batch_net_ev_usd"],
                "risk_adjusted_net_profit_usd": ev["summary"]["risk_adjusted_net_profit_usd"],
                "block_gas_used": int(ev["summary"]["block_gas_used"]),
                "branches_in_recovery_mode": ev["summary"]["branches_in_recovery_mode"],
                "branch_tcr": {
                    b: info["tcr"] for b, info in sorted(ev["branches"].items())
                },
                "shocked_prices_usd": {
                    b: info["price_usd"] for b, info in sorted(ev["branches"].items())
                },
                "plan_sha256": ev["plan_sha256"],
            })

    payload = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "status": "OK",
        "fail_closed": False,
        "now_ms": resolved_now,
        "shocked_branches": sorted(target_branches),
        "shock_hype_gas_price": bool(shock_hype_gas_price),
        "rung_count": len(rungs_out),
        "trove_count_monotone": count_monotone,
        "liquidatable_debt_monotone": debt_monotone,
        "rungs": rungs_out,
    }
    canon = _canonical_bytes(payload)
    ready = json.loads(canon.decode("ascii"))
    ready["ladder_sha256"] = hashlib.sha256(canon).hexdigest()
    return ready


# ---------------------------------------------------------------------------
# Causal Replay Digest Series & Prefix-SHA256 Causality Proof
# ---------------------------------------------------------------------------


_CAUSAL_FRAME_REQUIRED: frozenset[str] = frozenset({"now_ms", "troves", "prices", "gas_ctx"})


def felix_cdp_digest_series(
    frames: Iterable[Mapping],
    cfg: WatcherConfig | None = None,
) -> list[int]:
    """Emit one chained 256-bit integer digest per chronological bar for causal proofs.

    Bar ``t``'s chained digest depends strictly on bars ``[0..t]``. Malformed or
    non-advancing future bars emit a fixed invalid-frame digest without altering any
    prior bar's digest. Compatible with ``apex.replay_harness.prove_causality``.
    """
    config = WatcherConfig() if cfg is None else cfg
    if not isinstance(config, WatcherConfig):
        raise ValueError("cfg must be a WatcherConfig instance or None")

    invalid_digest = int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_CAUSAL_FRAME"}), 16)
    digests: list[int] = []
    prev_chain = "0" * 64
    last_now = -1
    cum_liquidatable = 0
    cum_actionable = 0

    for idx, frame in enumerate(frames):
        if not isinstance(frame, Mapping) or not _CAUSAL_FRAME_REQUIRED <= set(frame.keys()):
            digests.append(invalid_digest)
            continue
        try:
            _check_mapping_tree(frame)
        except (ValueError, ThreePlaneIsolationError):
            digests.append(invalid_digest)
            continue

        raw_now = frame["now_ms"]
        if type(raw_now) is not int or raw_now <= last_now or raw_now > _MAX_TIMESTAMP_MS:
            digests.append(invalid_digest)
            continue

        try:
            ev = evaluate_felix_cdps(
                frame["troves"],
                frame["prices"],
                frame["gas_ctx"],
                config,
                now_ms=raw_now,
            )
        except (ValueError, TypeError):
            digests.append(invalid_digest)
            continue

        cum_liquidatable += int(ev["summary"]["liquidatable_troves"])
        cum_actionable += int(ev["summary"]["actionable_troves"])

        chain_hex = _sha256_canonical({
            "schema": SCHEMA,
            "previous_prefix_sha256": prev_chain,
            "bar_index": idx,
            "now_ms": raw_now,
            "plan_sha256": ev["plan_sha256"],
            "cumulative_liquidatable": cum_liquidatable,
            "cumulative_actionable": cum_actionable,
        })
        prev_chain = chain_hex
        last_now = raw_now
        digests.append(int(chain_hex, 16))

    return digests


def _prefix_sha256_of_digests(digests: Sequence[int]) -> str:
    h = hashlib.sha256()
    for d in digests:
        raw = f"{d:064x}".encode("ascii")
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def _shock_frame_prices(frame: Mapping, multiplier: Decimal) -> dict:
    mutated = deepcopy(dict(frame))
    prices = mutated.get("prices")
    if isinstance(prices, Mapping):
        new_prices = {}
        for k, v in prices.items():
            if k.strip().lower() == "feusd":
                new_prices[k] = v
            else:
                try:
                    new_prices[k] = _scale_price_entry(v, multiplier)
                except (ValueError, KeyError, TypeError):
                    new_prices[k] = v
        mutated["prices"] = new_prices
    gas = mutated.get("gas_ctx")
    if isinstance(gas, (GasContext, Mapping)):
        try:
            mutated["gas_ctx"] = _scale_gas_hype(gas, multiplier)
        except (ValueError, KeyError, TypeError):
            pass
    return mutated


def _corrupt_frame_prices(frame: Mapping) -> dict:
    mutated = deepcopy(dict(frame))
    prices = mutated.get("prices")
    if isinstance(prices, Mapping):
        mutated["prices"] = {
            k: {"price_usd": "NaN", "timestamp_ms": frame.get("now_ms", 0)}
            for k in prices
        }
    return mutated


def prove_causality(
    frames: Sequence[Mapping] | None = None,
    cfg: WatcherConfig | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    series_fn=None,
) -> dict:
    """Prove bit-for-bit ``prefix_sha256`` causal invariance for Felix CDP evaluations.

    Verifies that future price shocks (``-30%`` and ``-50%`` crashes), future truncation,
    shuffling, reversal, or corrupted future oracle prices strictly after cut ``c`` can
    never alter any prior bar's trigger digest in ``[0, c)``.

    Optionally accepts ``series_fn`` (defaulting to ``felix_cdp_digest_series``) so
    negative-control lookahead functions can be verified to fail this proof.
    """
    config = WatcherConfig() if cfg is None else cfg
    if not isinstance(config, WatcherConfig):
        raise ValueError("cfg must be a WatcherConfig instance or None")
    rows = list(sample_causal_frames() if frames is None else frames)
    if len(rows) < 2:
        raise ValueError("prove_causality requires at least 2 chronological frames")

    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise ValueError("cuts must contain at least one boundary in [1, len(frames) - 1]")

    fn = (lambda seq: felix_cdp_digest_series(seq, config)) if series_fn is None else series_fn
    baseline = list(fn(deepcopy(rows)))
    if len(baseline) != len(rows):
        raise ValueError("series_fn must return exactly one digest per frame")

    rng = random.Random(seed)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = (
        "truncate",
        "future_crash_30pct",
        "future_crash_50pct",
        "shuffle",
        "reverse",
        "corrupt_future_oracle",
    )

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        expected = baseline[:cut]
        expected_sha = _prefix_sha256_of_digests(expected)
        prefix_hashes[cut] = expected_sha

        shuffled = list(suffix)
        rng.shuffle(shuffled)
        variants: dict[str, list[Mapping]] = {
            "truncate": [],
            "future_crash_30pct": [_shock_frame_prices(f, _D("0.70")) for f in suffix],
            "future_crash_50pct": [_shock_frame_prices(f, _D("0.50")) for f in suffix],
            "shuffle": shuffled,
            "reverse": list(reversed(suffix)),
            "corrupt_future_oracle": [_corrupt_frame_prices(f) for f in suffix],
        }

        for pname, tail in variants.items():
            observed_full = list(fn(deepcopy(prefix) + deepcopy(tail)))
            if len(observed_full) < cut:
                return {
                    "passed": False,
                    "cuts_checked": boundaries,
                    "perturbations_checked": list(perturbation_names),
                    "prefix_sha256": expected_sha,
                    "prefix_sha256_by_cut": {str(k): v for k, v in prefix_hashes.items()},
                    "failed_cut": cut,
                    "perturbation": pname,
                    "offending_index": len(observed_full),
                    "actual_sha256": None,
                }
            observed = observed_full[:cut]
            if observed != expected:
                offending = next(
                    i for i, (a, b) in enumerate(zip(expected, observed)) if a != b
                )
                return {
                    "passed": False,
                    "cuts_checked": boundaries,
                    "perturbations_checked": list(perturbation_names),
                    "prefix_sha256": expected_sha,
                    "prefix_sha256_by_cut": {str(k): v for k, v in prefix_hashes.items()},
                    "failed_cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256_of_digests(observed),
                }

    final_prefix_sha = _prefix_sha256_of_digests(baseline)
    return {
        "passed": True,
        "frame_count": len(rows),
        "cuts_checked": boundaries,
        "perturbations_checked": list(perturbation_names),
        "prefix_sha256": final_prefix_sha,
        "prefix_sha256_by_cut": {str(k): v for k, v in prefix_hashes.items()},
        "offending_index": None,
    }


# ---------------------------------------------------------------------------
# Tamper-Evident Plan & Report Verification
# ---------------------------------------------------------------------------


def _verify_clean_json_strings(value: object) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            try:
                _check_key_name(k)
            except ThreePlaneIsolationError:
                return False
            if not _verify_clean_json_strings(v):
                return False
        return True
    if isinstance(value, list):
        return all(_verify_clean_json_strings(item) for item in value)
    if isinstance(value, str):
        if _ADDRESS_RE.search(value) or _HEX64_RE.search(value) or _HOST_PATH_RE.search(value):
            return False
        return True
    return value is None or type(value) in (bool, int)


def verify_felix_cdp_plan(plan: Mapping) -> bool:
    """Verify schema, Lane A safety flags, gas-cap ceiling, privacy, and plan_sha256."""
    if not isinstance(plan, Mapping):
        return False
    claimed = plan.get("plan_sha256")
    if not isinstance(claimed, str) or not _SHA256_RE.fullmatch(claimed):
        return False
    if (
        plan.get("schema") != SCHEMA
        or plan.get("paper_shadow_only") is not True
        or plan.get("live_order_capable") is not False
        or plan.get("three_plane_isolated") is not True
        or plan.get("zero_capital_required") is not True
        or plan.get("flash_loan_required") is not False
    ):
        return False

    blk = plan.get("block_plan")
    if not isinstance(blk, Mapping):
        return False
    if blk.get("dry_run_only") is not True or blk.get("requires_owner_approval") is not True:
        return False
    total_gas = blk.get("total_block_gas_used")
    if type(total_gas) is not int or total_gas < 0 or total_gas > HYPEREVM_SMALL_BLOCK_GAS_CEILING:
        return False
    for b in blk.get("batches", []):
        if not isinstance(b, Mapping):
            return False
        g = b.get("estimated_gas_units")
        if type(g) is not int or g <= 0 or g > HYPEREVM_SMALL_BLOCK_GAS_CEILING:
            return False
        if b.get("dry_run_only") is not True or b.get("requires_owner_approval") is not True:
            return False

    body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    if not _verify_clean_json_strings(body):
        return False
    actual = _sha256_canonical(body)
    return hmac.compare_digest(claimed, actual)


def verify_cliff_ladder(ladder: Mapping) -> bool:
    """Verify schema, safety flags, privacy, and ladder_sha256 for a cliff ladder."""
    if not isinstance(ladder, Mapping):
        return False
    claimed = ladder.get("ladder_sha256")
    if not isinstance(claimed, str) or not _SHA256_RE.fullmatch(claimed):
        return False
    if (
        ladder.get("schema") != SCHEMA
        or ladder.get("paper_shadow_only") is not True
        or ladder.get("live_order_capable") is not False
    ):
        return False
    body = {k: v for k, v in ladder.items() if k != "ladder_sha256"}
    if not _verify_clean_json_strings(body):
        return False
    return hmac.compare_digest(claimed, _sha256_canonical(body))


def verify_felix_cdp_report(report: Mapping) -> bool:
    """Verify an end-to-end offline watcher report (evaluation + ladder + causality)."""
    if not isinstance(report, Mapping):
        return False
    claimed = report.get("report_sha256")
    if not isinstance(claimed, str) or not _SHA256_RE.fullmatch(claimed):
        return False
    if (
        report.get("schema") != SCHEMA
        or report.get("paper_shadow_only") is not True
        or report.get("live_order_capable") is not False
        or report.get("three_plane_isolated") is not True
    ):
        return False
    ev = report.get("evaluation")
    if not isinstance(ev, Mapping) or not verify_felix_cdp_plan(ev):
        return False
    ladder = report.get("cliff_ladder")
    if not isinstance(ladder, Mapping) or not verify_cliff_ladder(ladder):
        return False
    cp = report.get("causality_proof")
    if not isinstance(cp, Mapping) or cp.get("passed") is not True:
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if not _verify_clean_json_strings(body):
        return False
    actual = _sha256_canonical(body)
    return hmac.compare_digest(claimed, actual)


# ---------------------------------------------------------------------------
# Deterministic Offline Synthetic Felix CDP Book & Report Builder
# ---------------------------------------------------------------------------


def sample_felix_cdp_book(
    now_ms: int = SAMPLE_NOW_MS,
) -> tuple[list[TrovePosition], dict[str, OraclePrice], GasContext]:
    """Deterministic offline Felix CDP multi-branch sample book (zero network)."""
    now = _strict_int(now_ms, "now_ms", 10_000)
    trove_ts = now - 2_000
    oracle_ts = now - 500
    gas_ts = now - 400

    prices: dict[str, OraclePrice] = {
        "WHYPE": OraclePrice("WHYPE", _D("60"), oracle_ts, "felix_whype_price_feed"),
        "kHYPE": OraclePrice("kHYPE", _D("62"), oracle_ts, "felix_khype_price_feed"),
        "UBTC": OraclePrice("UBTC", _D("90000"), oracle_ts, "felix_ubtc_price_feed"),
        "UETH": OraclePrice("UETH", _D("3000"), oracle_ts, "felix_ueth_price_feed"),
        "feUSD": OraclePrice("feUSD", _D("1"), oracle_ts, "felix_feusd_peg_ref"),
    }
    gas_ctx = GasContext(
        base_fee_gwei=DEFAULT_BASE_FEE_GWEI,
        hype_price_usd=_D("60"),
        timestamp_ms=gas_ts,
        now_ms=now,
        public_tail_priority_gwei=DEFAULT_PUBLIC_TAIL_PRIORITY_GWEI,
        atom_priority_gwei_min=DEFAULT_ATOM_PRIORITY_GWEI_MIN,
        atom_priority_gwei_max=DEFAULT_ATOM_PRIORITY_GWEI_MAX,
        block_gas_limit=HYPEREVM_SMALL_BLOCK_GAS_CEILING,
        using_big_blocks=False,
    )

    troves: list[TrovePosition] = [
        # --- WHYPE branch (MCR = 1.20, CCR = 1.50, P = $60) ---
        # 1. Whale already below MCR (ICR = 1.15) -> Atom-contested, profitable even at ~4,300 gwei
        TrovePosition("felix-whype-001", "WHYPE", _D("3450"), _D("180000"), trove_ts, _D("350"), "whype-whale-liq"),
        # 2. Public-tail already below MCR (ICR = 1.14) -> profitable at 50 gwei, skips Atom
        TrovePosition("felix-whype-002", "WHYPE", _D("152"), _D("8000"), trove_ts, _D("420"), "whype-tail-liq"),
        # 3. Dust trove below MCR (ICR = 1.12, coll = $336 -> 0.5% = $1.68 < min_net_profit) -> skipped
        TrovePosition("felix-whype-003", "WHYPE", _D("5.6"), _D("300"), trove_ts, _D("500"), "whype-dust"),
        # 4. Cliff -5% (ICR = 1.24 -> at -5% ICR = 1.178 < 1.20)
        TrovePosition("felix-whype-004", "WHYPE", _D("1240"), _D("60000"), trove_ts, _D("380"), "whype-cliff-5"),
        # 5. Cliff -10% (ICR = 1.30 -> at -10% ICR = 1.17 < 1.20)
        TrovePosition("felix-whype-005", "WHYPE", _D("2600"), _D("120000"), trove_ts, _D("310"), "whype-cliff-10"),
        # 6. Cliff -15% (ICR = 1.38 -> at -15% ICR = 1.173 < 1.20)
        TrovePosition("felix-whype-006", "WHYPE", _D("2300"), _D("100000"), trove_ts, _D("300"), "whype-cliff-15"),
        # 7. Cliff -20% (ICR = 1.48 -> at -20% ICR = 1.184 < 1.20)
        TrovePosition("felix-whype-007", "WHYPE", _D("3700"), _D("150000"), trove_ts, _D("290"), "whype-cliff-20"),
        # 8. Safe anchor keeping baseline WHYPE TCR well above CCR = 1.50 (ICR = 2.40)
        TrovePosition("felix-whype-008", "WHYPE", _D("16000"), _D("400000"), trove_ts, _D("250"), "whype-anchor"),
        # --- kHYPE branch (MCR = 1.20, CCR = 1.50, P = $62) ---
        # 9. Whale already below MCR (ICR ~ 1.1606) -> Atom-contested, high profit
        TrovePosition("felix-khype-001", "kHYPE", _D("4680"), _D("250000"), trove_ts, _D("980"), "khype-whale-liq"),
        # 10. Cliff -10% (ICR = 1.302 -> at -10% ICR = 1.1718 < 1.20)
        TrovePosition("felix-khype-002", "kHYPE", _D("2100"), _D("100000"), trove_ts, _D("850"), "khype-cliff-10"),
        # 11. Cliff -20% / Recovery candidate (ICR = 1.488)
        TrovePosition("felix-khype-003", "kHYPE", _D("2400"), _D("100000"), trove_ts, _D("720"), "khype-cliff-20"),
        # 12. Healthy anchor (TCR = 1.62 at 0% NORMAL; branch enters Recovery Mode at -10%..-30%!)
        TrovePosition("felix-khype-004", "kHYPE", _D("7800"), _D("200000"), trove_ts, _D("650"), "khype-anchor"),
        # --- UBTC branch (MCR = 1.10, CCR = 1.50, P = $90,000) ---
        # 13. Imminent (-5% triggers: ICR = 1.125 -> at -5% ICR = 1.06875 < 1.10)
        TrovePosition("felix-ubtc-001", "UBTC", _D("1.5"), _D("120000"), trove_ts, _D("1100"), "ubtc-cliff-5"),
        # 14. Cliff -15% (ICR = 1.26 -> at -15% ICR = 1.071 < 1.10)
        TrovePosition("felix-ubtc-002", "UBTC", _D("2.8"), _D("200000"), trove_ts, _D("950"), "ubtc-cliff-15"),
        # 15. Cliff -25% (ICR = 1.44 -> at -25% ICR = 1.08 < 1.10)
        TrovePosition("felix-ubtc-003", "UBTC", _D("1.6"), _D("100000"), trove_ts, _D("800"), "ubtc-cliff-25"),
        # 16. Safe anchor (ICR = 2.25)
        TrovePosition("felix-ubtc-004", "UBTC", _D("5.0"), _D("200000"), trove_ts, _D("600"), "ubtc-anchor"),
        # --- UETH branch (MCR = 1.10, CCR = 1.50, P = $3,000) ---
        # 17. Already below MCR (ICR = 1.08 < 1.10) -> public tail profitable
        TrovePosition("felix-ueth-001", "UETH", _D("5.4"), _D("15000"), trove_ts, _D("480"), "ueth-tail-liq"),
        # 18. Cliff -10% (ICR = 1.20 -> at -10% ICR = 1.08 < 1.10)
        TrovePosition("felix-ueth-002", "UETH", _D("32"), _D("80000"), trove_ts, _D("450"), "ueth-cliff-10"),
        # 19. Cliff -30% (ICR = 1.50 -> at -30% ICR = 1.05 < 1.10)
        TrovePosition("felix-ueth-003", "UETH", _D("50"), _D("100000"), trove_ts, _D("410"), "ueth-cliff-30"),
        # 20. Safe anchor (ICR = 2.10)
        TrovePosition("felix-ueth-004", "UETH", _D("140"), _D("200000"), trove_ts, _D("390"), "ueth-anchor"),
    ]
    return troves, prices, gas_ctx


def sample_causal_frames(now_ms: int = SAMPLE_NOW_MS) -> list[dict]:
    """Deterministic 6-bar chronological Felix CDP trajectory for causality proofs."""
    base_now = _strict_int(now_ms, "now_ms", 100_000)
    multipliers = (_D("1.00"), _D("0.98"), _D("0.93"), _D("0.88"), _D("0.80"), _D("0.72"))
    frames: list[dict] = []
    for i, mult in enumerate(multipliers):
        t_ms = base_now + i * 60_000
        troves, prices, gas_ctx = sample_felix_cdp_book(t_ms)
        scaled_prices = {
            k: (_scale_price_entry(v, mult) if k != "feUSD" else v)
            for k, v in prices.items()
        }
        scaled_gas = _scale_gas_hype(gas_ctx, mult)
        frames.append({
            "now_ms": t_ms,
            "troves": troves,
            "prices": scaled_prices,
            "gas_ctx": scaled_gas,
        })
    return frames


def build_offline_watcher_report(
    now_ms: int = SAMPLE_NOW_MS,
    cfg: WatcherConfig | None = None,
) -> dict:
    """Build complete tamper-evident offline Felix CDP watcher JSON report."""
    config = WatcherConfig() if cfg is None else cfg
    troves, prices, gas_ctx = sample_felix_cdp_book(now_ms)
    evaluation = evaluate_felix_cdps(troves, prices, gas_ctx, config, now_ms=now_ms)
    cliff_ladder = simulate_liquidation_cliff_ladder(
        troves, prices, gas_ctx, config, include_baseline=True, now_ms=now_ms
    )
    causality = prove_causality(sample_causal_frames(now_ms), config)

    payload = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "zero_capital_required": ZERO_CAPITAL_REQUIRED,
        "flash_loan_required": FLASH_LOAN_REQUIRED,
        "now_ms": now_ms,
        "evaluation": evaluation,
        "cliff_ladder": cliff_ladder,
        "causality_proof": causality,
    }
    canon = _canonical_bytes(payload)
    ready = json.loads(canon.decode("ascii"))
    ready["report_sha256"] = hashlib.sha256(canon).hexdigest()
    return ready


# ---------------------------------------------------------------------------
# Stdlib Atomic File Write & Offline CLI (zero apex.live imports, zero host paths)
# ---------------------------------------------------------------------------


def _write_json_atomic(path: Path, payload: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(payload) + b"\n"
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.felix_cdp_liquidation_watcher",
        description="Offline Felix CDP (feUSD Liquity V2) Liquidation Opportunity & Economics Engine.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic offline Felix CDP multi-branch sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for atomic canonical JSON report.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (never reads wall clock).",
    )
    args = parser.parse_args(argv)
    if args.now_ms < 10_000:
        parser.error("--now-ms must be >= 10000")

    report = build_offline_watcher_report(now_ms=args.now_ms)
    if not verify_felix_cdp_report(report):
        raise RuntimeError("offline Felix CDP watcher report failed self-verification")

    _write_json_atomic(args.out, report)
    summary = report["evaluation"]["summary"]
    print(
        _canonical_bytes({
            "out_file": args.out.name,
            "schema": report["schema"],
            "paper_shadow_only": report["paper_shadow_only"],
            "live_order_capable": report["live_order_capable"],
            "plan_sha256": report["evaluation"]["plan_sha256"],
            "report_sha256": report["report_sha256"],
            "liquidatable_troves": summary["liquidatable_troves"],
            "actionable_troves": summary["actionable_troves"],
            "expected_net_profit_usd": summary["expected_net_profit_usd"],
            "batch_net_ev_usd": summary["batch_net_ev_usd"],
            "causality_passed": report["causality_proof"]["passed"],
        }).decode("ascii")
    )
    return 0


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "ZERO_CAPITAL_REQUIRED",
    "FLASH_LOAN_REQUIRED",
    "SCHEMA",
    "SUPPORTED_BRANCHES",
    "HYPEREVM_SMALL_BLOCK_GAS_CEILING",
    "DEFAULT_SAFE_TX_GAS_CAP",
    "DEFAULT_BATCH_BASE_GAS_UNITS",
    "DEFAULT_PER_TROVE_GAS_UNITS",
    "DEFAULT_REVERT_GAS_UNITS",
    "DEFAULT_COLL_GAS_COMP_RATE",
    "FELIX_MAINNET_GAS_COMP_FEUSD",
    "LIQUITY_STANDARD_GAS_COMP_FEUSD",
    "DEFAULT_ATOM_PRIORITY_GWEI_MIN",
    "DEFAULT_ATOM_PRIORITY_GWEI_MAX",
    "DEFAULT_PUBLIC_TAIL_PRIORITY_GWEI",
    "DEFAULT_BASE_FEE_GWEI",
    "DEFAULT_SHOCK_RUNGS_PCT",
    "COMPETITION_ATOM",
    "COMPETITION_PUBLIC_TAIL",
    "PRIORITY_WORST_ICR_FIRST",
    "PRIORITY_NET_EV_DESC",
    "SAMPLE_NOW_MS",
    "GWEI_TO_HYPE",
    "ThreePlaneIsolationError",
    "BranchSpec",
    "TrovePosition",
    "OraclePrice",
    "GasContext",
    "WatcherConfig",
    "DEFAULT_BRANCH_SPECS",
    "LIQUITY_V2_STANDARD_BRANCH_SPECS",
    "default_branch_specs",
    "mask_addresses",
    "evaluate_felix_cdps",
    "simulate_liquidation_cliff_ladder",
    "felix_cdp_digest_series",
    "prove_causality",
    "verify_felix_cdp_plan",
    "verify_cliff_ladder",
    "verify_felix_cdp_report",
    "sample_felix_cdp_book",
    "sample_causal_frames",
    "build_offline_watcher_report",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
