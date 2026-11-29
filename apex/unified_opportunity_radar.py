"""APEX Unified Opportunity Radar (Wave 28-D): all 10 desks + all 11 standalone bots + all 15 couplings.

One pure, deterministic, offline function turns candidate opportunities from every Master Strategy desk
(``docs/APEX_MASTER_STRATEGY.md`` section 9) and every standalone zero-capital bot into a single ranked,
viewer-safe radar for the Control Center:

  * exact ``Decimal`` all-in cost model (DEX/perp fees, funding drag, slippage haircut, flash-loan fee,
    Jito dynamic tip, EVM PGA gas tip, fixed costs) -> ``net_edge_bp`` and ``risk_adjusted_score``;
  * the 15 cross-desk couplings (``apex.master_couplings_engine`` snapshot) attach ``confirming_couplings``
    and ``active_vetoes`` to every candidate;
  * non-negotiable invariants enforced in code, not in docs (see below);
  * ``snapshot_sha256`` over canonical JSON and a ``prefix_sha256`` lookahead proof.

Non-negotiable invariants
  * Drift (``drift``, ``drift_v2``, program ``dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH``) is ALWAYS
    ``posture = "VETOED"`` with ``rank = None`` and ``drift_executable_count == 0``.
  * Closed failed research families (``CLOSED_FAILED_FAMILIES``) are ``CLOSED_FAILED_SAVED_MONEY``, never ranked.
  * Kamino is never a 0 bp lender: a claimed or decoded zero fee is rejected, the conservative 1 bp floor is
    charged and ``KAMINO_ZERO_FEE_UNVERIFIED`` vetoes the row. 0 bp is reserved for MarginFi V2 flash loans
    explicitly marked ``verified``.
  * Zero-trust viewer safety: no RPC URL, API key, wallet/0x/base58 secret or private path is accepted or
    emitted. Free text is never echoed: rows are rebuilt from validated identifiers, enums and Decimals only.
  * Fail closed: NaN/Inf/float/bool numbers, malformed or unknown fields, duplicate ids and future-dated
    observations are rejected; stale telemetry is vetoed; a missing or stale risk signal vetoes
    borrow-funded rows. Risk reductions (vetoes) are never blocked.

Hard boundaries: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, standard library only, no
network, no wall clock (the caller passes ``now_ms``), no keys, no orders.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import math
import re
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_CEILING,
    ROUND_HALF_EVEN,
    localcontext,
)
from fractions import Fraction
from typing import Any, Callable, Mapping, Sequence

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.unified_opportunity_radar.v1"

# ---------------------------------------------------------------------------------------------
# Exact Decimal context and numeric constants
# ---------------------------------------------------------------------------------------------
_CTX = Context(
    prec=100,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_CEIL_CTX = Context(  # costs are only ever rounded UP so they are never understated
    prec=100,
    rounding=ROUND_CEILING,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_BPS = _D(10_000)
_Q6 = _D("0.000001")
_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_MAX_USD = _D("1000000000000")  # 1e12
_MAX_EDGE_BP = _D(10_000)  # a >100 % claimed edge is a bug until proven otherwise
_MAX_COST_BP = _D(10_000)
_NUM_STR = re.compile(r"[+-]?[0-9]{1,24}(?:\.[0-9]{1,18})?")

MIN_ACTIONABLE_NET_EDGE_BP: Decimal = _D("2")
DEFAULT_SLIPPAGE_HAIRCUT_FRAC: Decimal = _D("0.05")
MAX_SLIPPAGE_HAIRCUT_FRAC: Decimal = _D("0.5")
COUPLING_CONFIRM_BOOST: Decimal = _D("0.10")  # per confirming coupling, scaled by its conviction
COUPLING_MAX_BOOST: Decimal = _D("0.30")
COUPLING_MAX_AGE_MS: int = 3_600_000  # a staler confirmation is ignored; a staler veto is still honoured
BOX_STRESS_MAX_AGE_MS: int = 3_600_000
MAX_CANDIDATES: int = 5_000
_MAX_NODES = 20_000
_MAX_DEPTH = 8

# R1 box-stress regime (bp over T-bill) mirrors apex/rates/usd_rate_map.py: 60 / 100 / 130 bp.
BOX_ELEVATED_BP = _D("60")
BOX_STRESS_BP = _D("100")
BOX_CRISIS_BP = _D("130")
_REGIME_ORDER = ("NORMAL", "ELEVATED", "STRESS", "CRISIS", "UNKNOWN_FAIL_CLOSED")
_REGIME_MULT = {
    "NORMAL": _ONE,
    "ELEVATED": _D("0.75"),
    "STRESS": _D("0.50"),
    "CRISIS": _D("0.25"),
    "UNKNOWN_FAIL_CLOSED": _ZERO,
}

# Flash-loan fee model (mirrors apex/fund/solana_jito_bubloo_extractor.py): Kamino pays the reserve's own
# ``flashLoanFeeSf`` (u64, 2**60 fixed point) with CEILING rounding on raw units; 0 bp is MarginFi V2 only.
KAMINO_FRACTION_ONE: int = 1 << 60
KAMINO_U64_MAX: int = (1 << 64) - 1
KAMINO_ASSUMED_FLASH_FEE_BP: Decimal = _D(1)
_KAMINO_MAX_CLAIMED_BP = _D(500)
_LAMPORTS_PER_SOL = _D(1_000_000_000)
_GWEI = _D("0.000000001")

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"

SAMPLE_NOW_MS: int = 1_795_996_800_000  # 2026-11-30T00:00:00Z

# ---------------------------------------------------------------------------------------------
# The 10 desks, 11 bots, 15 couplings
# ---------------------------------------------------------------------------------------------
DESK_IDS: tuple[str, ...] = (
    "trend", "carry", "fade_shocks", "meme", "liq_oracle",
    "rate", "ground_truth", "session", "prediction_weather", "flow_detective",
)
DESK_NAMES: dict[str, str] = {
    "trend": "Trend",
    "carry": "Carry",
    "fade_shocks": "Fade & Shocks",
    "meme": "Meme Desk (M1-M10)",
    "liq_oracle": "Liquidation & Oracle (O1-O4)",
    "rate": "Rate Desk (R1-R3)",
    "ground_truth": "Ground-Truth (G1-G3)",
    "session": "Session Desk (S1-S3)",
    "prediction_weather": "Prediction & Weather (I2)",
    "flow_detective": "Flow & Detective (H1-H16)",
}
BOT_IDS: tuple[str, ...] = (
    "mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot",
    "oracle_rebase_bot", "pga_gas_optimizer", "sol_jito_bot", "meme_jito_bot",
    "stablecoin_depeg_bot", "hypercore_evm_arb",
)
ALL_COUPLING_IDS: tuple[str, ...] = (
    "C01_SHIELD_X_PERPS",
    "C02_ROC_RESET_X_CARRY",
    "C03_WHALE_X_ROC_RESET",
    "C04_TWAP_X_FADE_VETO",
    "C05_WEATHER_X_ENERGY_XYZ",
    "C06_DISTRESS_X_CARRY",
    "C07_SHIELD_M1_M3_CONFLUENCE",
    "C08_M2_INVERSE_FACTORY_BLACKLIST",
    "C09_RATE_X_CARRY",
    "C10_BOX_STRESS_X_ALL",
    "C11_O2_CASCADE_VETO_X_FADE",
    "C12_G2_X_M5_HIGH_CONVICTION_SHORT",
    "C13_S3_X_ROC_RESET",
    "C14_O1_X_MEME_COLLAPSE_LIQ",
    "C15_G1_X_S1_THERMAL_OVERNIGHT",
)

# Closed failed research families: never surfaced as actionable (docs/APEX_MASTER_STRATEGY.md 14C-C).
# Edit this tuple (and only this tuple) if the owner formally reopens a family.
CLOSED_FAILED_FAMILIES: tuple[str, ...] = (
    "roc_reset", "buy_the_breakers", "lead_lag", "hour_season", "round_numbers", "xyz_mom", "stopgrid",
)
_CLOSED_OWNER: dict[str, str] = {
    "roc_reset": "trend",
    "buy_the_breakers": "fade_shocks",
    "lead_lag": "flow_detective",
    "hour_season": "session",
    "round_numbers": "trend",
    "xyz_mom": "trend",
    "stopgrid": "fade_shocks",
}

_FAST, _DESK, _SLOW = 30_000, 300_000, 3_600_000

# (family_id, owner_kind, owner_id, max_age_ms, tags)
#   tags: hold = needs inventory held over time (O4 self-defence applies), borrow = borrow-funded (R1 box
#   stress applies), depeg = stablecoin depeg (solvency veto applies), demo_only = MT5 demo, never live.
_FAMILY_ROWS: tuple[tuple[str, str, str, int, tuple[str, ...]], ...] = (
    # --- desks -------------------------------------------------------------------------------
    ("BAYES_BAND", "desk", "trend", _SLOW, ("hold",)),
    ("CARRY_BINANCE_RANKED", "desk", "carry", _SLOW, ("hold",)),
    ("H7_BASIS_CONVERGENCE", "desk", "carry", _SLOW, ("hold",)),
    ("WEEKEND_FADE", "desk", "fade_shocks", _DESK, ("hold",)),
    ("M1_BLOCK0_SNIPER", "desk", "meme", _FAST, ("hold",)),
    ("M2_RIDE_FACTORY", "desk", "meme", _FAST, ("hold",)),
    ("M3_SMART_WALLET_COPY", "desk", "meme", _FAST, ("hold",)),
    ("M4_GRADUATION_MOMENTUM", "desk", "meme", _FAST, ("hold",)),
    ("M5_SHORT_THE_ROT", "desk", "meme", _DESK, ("hold",)),
    ("M6_HONEST_LAUNCH", "desk", "meme", _FAST, ("hold",)),
    ("M7_MULTI_LAUNCHPAD_SNIPER", "desk", "meme", _FAST, ("hold",)),
    ("M8_CEX_LISTING_SNIPER", "desk", "meme", _FAST, ("hold",)),
    ("M9_KOL_WALLET_COPY", "desk", "meme", _FAST, ("hold",)),
    ("M10_UNLOCK_SHORT", "desk", "meme", _DESK, ("hold",)),
    ("O1_LIQUIDATOR", "desk", "liq_oracle", _FAST, ()),
    ("O2_CASCADE_FOLLOW", "desk", "liq_oracle", _DESK, ("hold",)),
    ("O3_ORACLE_LAG", "desk", "liq_oracle", _FAST, ()),
    ("O4_MANIPULATION_FADE", "desk", "liq_oracle", _FAST, ("hold",)),
    ("R2_USD_BOX_RATE_ARB", "desk", "rate", _SLOW, ("hold", "borrow")),
    ("G1_AI_THERMAL", "desk", "ground_truth", _SLOW, ("hold",)),
    ("G2_ONCHAIN_THERMAL", "desk", "ground_truth", _DESK, ("hold",)),
    ("S1_XYZ_OVERNIGHT", "desk", "session", _SLOW, ("hold",)),
    ("S1_MT5_DEMO_SESSION", "desk", "session", _SLOW, ("hold", "demo_only")),
    ("S2_MT5_DEMO_TUG_OF_WAR", "desk", "session", _SLOW, ("hold", "demo_only")),
    ("S3_CRYPTO_SESSIONS", "desk", "session", _SLOW, ("hold",)),
    ("I2_WEATHER_MARKETS", "desk", "prediction_weather", _SLOW, ("hold",)),
    ("TWAP_FOLLOW", "desk", "flow_detective", _DESK, ("hold",)),
    ("DEPEG_REDEMPTION", "desk", "flow_detective", _DESK, ("hold", "depeg")),
    # --- standalone zero-capital bots ----------------------------------------------------------
    ("HYPEREVM_KEEPER_MEV", "bot", "mev_bot", _FAST, ()),
    ("FELIX_CDP_LIQUIDATION", "bot", "mev_bot", _FAST, ()),
    ("MORPHO_LIQUIDATION", "bot", "mev_bot", _FAST, ()),
    ("HYPERLEND_LIQUIDATION", "bot", "mev_bot", _FAST, ()),
    ("SUI_PTB_ARB", "bot", "sui_mev_bot", _FAST, ()),
    ("EVM_KEEPER_PGA", "bot", "keepers_evm", _FAST, ()),
    ("FIREPIT_PRELIQ_EVC", "bot", "evm_hidden_edges_bot", _FAST, ()),
    ("UNIV4_FLUID_FLASH_ARB", "bot", "univ4_fluid_bot", _FAST, ()),
    ("OEV_ORACLE_REBASE", "bot", "oracle_rebase_bot", _FAST, ()),
    ("PGA_GAS_TIP_OPTIMIZER", "bot", "pga_gas_optimizer", _FAST, ()),
    ("SOL_JITO_CLMM_DLMM", "bot", "sol_jito_bot", _FAST, ()),
    ("SOL_LST_ARB", "bot", "sol_jito_bot", _FAST, ()),
    ("SOL_MARGINFI_LIQUIDATION", "bot", "sol_jito_bot", _FAST, ()),
    ("SOL_KAMINO_LIQUIDATION", "bot", "sol_jito_bot", _FAST, ()),
    ("MEME_JITO_SNIPE", "bot", "meme_jito_bot", _FAST, ("hold",)),
    ("MEME_JITO_ARB_ATH", "bot", "meme_jito_bot", _FAST, ()),
    ("STABLE_DEPEG_PSM", "bot", "stablecoin_depeg_bot", _DESK, ("hold", "depeg")),
    ("HYPERCORE_EVM_BASIS", "bot", "hypercore_evm_arb", _FAST, ()),
)


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


FAMILY_CATALOG: dict[str, dict[str, Any]] = {}
_FAMILY_BY_NORM: dict[str, str] = {}
for _fid, _kind, _owner, _age, _tags in _FAMILY_ROWS:
    FAMILY_CATALOG[_fid] = {
        "family": _fid, "owner_kind": _kind, "owner_id": _owner, "max_age_ms": _age,
        "tags": frozenset(_tags), "closed": False,
    }
    _FAMILY_BY_NORM[_norm_key(_fid)] = _fid
for _fid in CLOSED_FAILED_FAMILIES:
    FAMILY_CATALOG[_fid] = {
        "family": _fid, "owner_kind": "desk", "owner_id": _CLOSED_OWNER[_fid], "max_age_ms": _SLOW,
        "tags": frozenset(), "closed": True,
    }
    _FAMILY_BY_NORM[_norm_key(_fid)] = _fid
del _fid, _kind, _owner, _age, _tags

POSTURE_ACTIONABLE = "ACTIONABLE_SHADOW"
POSTURE_WATCH = "WATCH"
POSTURE_NEGATIVE = "NEGATIVE_EDGE"
POSTURE_VETOED = "VETOED"
POSTURE_CLOSED = "CLOSED_FAILED_SAVED_MONEY"
_RANKED_POSTURES = (POSTURE_ACTIONABLE, POSTURE_WATCH)
_POSTURE_ORDER = (POSTURE_ACTIONABLE, POSTURE_WATCH, POSTURE_NEGATIVE, POSTURE_VETOED, POSTURE_CLOSED)

VETO_CODES: tuple[str, ...] = (
    "O4_SELF_DEFENCE_NO_HOLD",
    "O2_CASCADE_VETO",
    "R1_BOX_STRESS",
    "TWAP_CONFLICT",
    "DRIFT_HARD_BLOCKED",
    "INSOLVENT_DEPEG",
    "KAMINO_ZERO_FEE_UNVERIFIED",
    "STALE_TELEMETRY",
    "M2_FACTORY_BLACKLIST",  # C08: the M2 factory signature is a never-buy list for M1/M3/M4
    "MEME_COLLAPSE_EXIT",  # C14: a collapsing memecoin is exited, never bought
)


class _Spec:
    __slots__ = ("cid", "label", "scope", "confirm", "confirm_when", "veto", "veto_code")

    def __init__(self, cid, label, scope, confirm=(), confirm_when="ACTIVE", veto=(), veto_code=None):
        self.cid = cid
        self.label = label
        self.scope = scope  # "asset": decision symbol must equal the row asset; "any"; "global" (C10)
        self.confirm = frozenset(confirm)
        self.confirm_when = confirm_when  # "ACTIVE" = active and not veto; "VETO_ACTIVE" = veto fired
        self.veto = frozenset(veto)
        self.veto_code = veto_code


COUPLING_SPECS: tuple[_Spec, ...] = (
    _Spec("C01_SHIELD_X_PERPS", "Shield x Perps", "asset", ("M5_SHORT_THE_ROT", "M10_UNLOCK_SHORT")),
    _Spec("C02_ROC_RESET_X_CARRY", "ROC x Carry", "asset", ("CARRY_BINANCE_RANKED", "H7_BASIS_CONVERGENCE")),
    _Spec("C03_WHALE_X_ROC_RESET", "Whale x ROC", "asset", ("BAYES_BAND",)),
    _Spec("C04_TWAP_X_FADE_VETO", "TWAP x Fade", "asset", ("TWAP_FOLLOW",), "VETO_ACTIVE",
          ("WEEKEND_FADE",), "TWAP_CONFLICT"),
    _Spec("C05_WEATHER_X_ENERGY_XYZ", "Weather x Energy", "asset", ("I2_WEATHER_MARKETS",)),
    _Spec("C06_DISTRESS_X_CARRY", "Distress x Carry", "asset",
          ("DEPEG_REDEMPTION", "STABLE_DEPEG_PSM", "CARRY_BINANCE_RANKED")),
    _Spec("C07_SHIELD_M1_M3_CONFLUENCE", "Shield x M1 x M3", "asset",
          ("M1_BLOCK0_SNIPER", "M3_SMART_WALLET_COPY", "MEME_JITO_SNIPE")),
    _Spec("C08_M2_INVERSE_FACTORY_BLACKLIST", "M2 Inverse", "asset", (), "ACTIVE",
          ("M1_BLOCK0_SNIPER", "M3_SMART_WALLET_COPY", "M4_GRADUATION_MOMENTUM", "MEME_JITO_SNIPE"),
          "M2_FACTORY_BLACKLIST"),
    _Spec("C09_RATE_X_CARRY", "R1 x Carry", "any",
          ("CARRY_BINANCE_RANKED", "H7_BASIS_CONVERGENCE", "R2_USD_BOX_RATE_ARB")),
    _Spec("C10_BOX_STRESS_X_ALL", "Box Stress x All", "global"),
    _Spec("C11_O2_CASCADE_VETO_X_FADE", "O2 x Cascade", "asset", ("O2_CASCADE_FOLLOW",), "VETO_ACTIVE",
          ("WEEKEND_FADE",), "O2_CASCADE_VETO"),
    _Spec("C12_G2_X_M5_HIGH_CONVICTION_SHORT", "G2 x M5", "asset",
          ("M5_SHORT_THE_ROT", "M10_UNLOCK_SHORT", "G2_ONCHAIN_THERMAL")),
    _Spec("C13_S3_X_ROC_RESET", "S3 x ROC", "asset", ("BAYES_BAND", "S3_CRYPTO_SESSIONS")),
    _Spec("C14_O1_X_MEME_COLLAPSE_LIQ", "O1 x Meme", "asset",
          ("O1_LIQUIDATOR", "SOL_KAMINO_LIQUIDATION", "SOL_MARGINFI_LIQUIDATION"), "VETO_ACTIVE",
          ("M1_BLOCK0_SNIPER", "M3_SMART_WALLET_COPY", "M4_GRADUATION_MOMENTUM", "M6_HONEST_LAUNCH",
           "M7_MULTI_LAUNCHPAD_SNIPER", "M8_CEX_LISTING_SNIPER", "M9_KOL_WALLET_COPY", "MEME_JITO_SNIPE"),
          "MEME_COLLAPSE_EXIT"),
    _Spec("C15_G1_X_S1_THERMAL_OVERNIGHT", "G1 x S1", "asset",
          ("G1_AI_THERMAL", "S1_XYZ_OVERNIGHT", "S1_MT5_DEMO_SESSION")),
)
_SPEC_BY_ID = {spec.cid: spec for spec in COUPLING_SPECS}
assert tuple(spec.cid for spec in COUPLING_SPECS) == ALL_COUPLING_IDS


class RadarValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic machine-readable code."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(f"[{code}] {message}" if message else f"[{code}]")


class RadarInvariantError(RuntimeError):
    """An internal safety invariant failed. This is a bug: the radar must never emit such a snapshot."""


# ---------------------------------------------------------------------------------------------
# Viewer-safety scanner: nothing that could name an endpoint, a key, a wallet or a private path
# ---------------------------------------------------------------------------------------------
_URL_RE = re.compile(
    r"(?i)[a-z][a-z0-9+.-]*://|(?<![a-z0-9])wss?:|(?<![a-z0-9])https?:|(?<![a-z0-9])www\.|"
    r"(?<![a-z0-9])[a-z0-9-]+\.(?:com|io|net|org|xyz|dev|app|cloud|so|network|rpcpool|pro)(?![a-z0-9])|"
    r"[?&;](?:api[-_]?key|token|secret|x-token)="
)
_CRED_RE = re.compile(
    r"(?i)(?:api[-_.]?(?:key|secret|token)|private[-_.]?key|secret[-_.]?key|access[-_.]?token|authorization|"
    r"bearer|passw(?:or)?d|mnemonic|seed[-_.]?phrase|keypair)\s*[:=]|"
    r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}|(?<![a-z0-9])(?:sk-|gh[pousr]_)[a-z0-9_-]{12,}|"
    r"AKIA[A-Z0-9]{16}|-----BEGIN"
)
_HEX_PREFIXED_RE = re.compile(r"0[xX][0-9a-fA-F]{40,}")
_HEX_BARE_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{40,}(?![0-9A-Za-z])")
_BASE58_RE = re.compile(r"(?<![A-Za-z0-9])[1-9A-HJ-NP-Za-km-z]{32,88}(?![A-Za-z0-9])")
_PATH_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])[a-z]:[\\/]|\\\\|(?:^|[\\/])(?:users|home|etc|root|var|tmp|usr)[\\/]|"
    r"(?:^|[\\/])(?:state|secrets?|keys?|\.ssh|\.env[^\s\\/]*|\.aws|keystore|wallets?)[\\/]|"
    r"\.(?:pem|key|keystore|env)(?![a-z0-9])|(?:^|[\\/])\.\.(?:[\\/]|$)"
)
_FORBIDDEN_KEYS = frozenset({
    "apikey", "apisecret", "secretkey", "privatekey", "privkey", "signingkey", "walletkey", "secret",
    "secrets", "password", "passphrase", "seed", "seedphrase", "mnemonic", "token", "credentials",
    "accesstoken", "refreshtoken", "bearertoken", "authorization", "sessiontoken", "keypair", "wallet",
    "address", "pubkey", "rpc", "rpcurl", "endpoint", "url", "hostname",
})
_IDENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


def _unsafe_code(text: str, *, strict: bool) -> str | None:
    """Classify a string that must never be accepted or emitted. ``strict`` also refuses bare hex/base58."""
    if text == DRIFT_PROGRAM_ID:
        return None  # public constant, accepted as an input so Drift can be vetoed; never echoed
    if _URL_RE.search(text):
        return "URL_REJECTED"
    if _CRED_RE.search(text):
        return "CREDENTIAL_REJECTED"
    if _HEX_PREFIXED_RE.search(text) or (strict and _HEX_BARE_RE.search(text)):
        return "HEX_SECRET_REJECTED"
    if strict and _BASE58_RE.search(text):
        return "BASE58_SECRET_REJECTED"
    if _PATH_RE.search(text):
        return "PRIVATE_PATH_REJECTED"
    return None


def _scan_tree(obj: Any, *, strict: bool, exempt_keys: frozenset[str] = frozenset()) -> None:
    """Walk every key and value; raise on any URL, credential, hex/base58 secret or private path."""
    stack: list[tuple[Any, int, bool]] = [(obj, 0, False)]
    seen = 0
    while stack:
        node, depth, exempt = stack.pop()
        seen += 1
        if seen > _MAX_NODES:
            raise RadarValidationError("PAYLOAD_TOO_LARGE")
        if depth > _MAX_DEPTH:
            raise RadarValidationError("PAYLOAD_TOO_DEEP")
        if isinstance(node, str):
            if not exempt:
                code = _unsafe_code(node, strict=strict)
                if code:
                    raise RadarValidationError(code)
        elif isinstance(node, Mapping):
            for key, value in node.items():
                if not isinstance(key, str):
                    raise RadarValidationError("NON_STRING_KEY")
                if re.sub(r"[^a-z0-9]", "", key.lower()) in _FORBIDDEN_KEYS:
                    raise RadarValidationError("FORBIDDEN_KEY_REJECTED")
                code = _unsafe_code(key, strict=strict)
                if code:
                    raise RadarValidationError(code)
                stack.append((value, depth + 1, key in exempt_keys))
        elif isinstance(node, (list, tuple)):
            for item in node:
                stack.append((item, depth + 1, exempt))
        elif node is None or isinstance(node, (bool, int, Decimal)):
            continue
        else:
            raise RadarValidationError("UNSUPPORTED_TYPE")


# ---------------------------------------------------------------------------------------------
# Drift detection (always runs first, never raises, scans the raw candidate)
# ---------------------------------------------------------------------------------------------
_DRIFT_FIELDS = frozenset({"venue", "protocol", "provider", "lender", "program_id", "dex", "family"})
_DRIFT_TOKEN = re.compile(r"(?<![a-z0-9])drift(?:v[0-9]+)?(?![a-z0-9])")


def _detect_drift(raw: Any) -> bool:
    stack: list[tuple[Any, int]] = [(raw, 0)]
    seen = 0
    while stack:
        node, depth = stack.pop()
        seen += 1
        if seen > _MAX_NODES or depth > _MAX_DEPTH + 4:
            return True  # an adversarially large or deep payload that might hide Drift is treated as Drift
        if isinstance(node, str):
            if DRIFT_PROGRAM_ID in node:
                return True
        elif isinstance(node, Mapping):
            for key, value in node.items():
                if isinstance(key, str):
                    if DRIFT_PROGRAM_ID in key:
                        return True
                    if key in _DRIFT_FIELDS and isinstance(value, str) and _DRIFT_TOKEN.search(_norm_key(value)):
                        return True
                stack.append((value, depth + 1))
        elif isinstance(node, (list, tuple)):
            stack.extend((item, depth + 1) for item in node)
    return False


# ---------------------------------------------------------------------------------------------
# Strict value parsers
# ---------------------------------------------------------------------------------------------
def _dec(value: Any, field: str, *, lo: Decimal | None = None, hi: Decimal | None = None) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise RadarValidationError("INVALID_DECIMAL", f"{field} must be a Decimal, int or decimal string")
    if isinstance(value, str):
        if not _NUM_STR.fullmatch(value):
            raise RadarValidationError("INVALID_DECIMAL", f"{field} is not a finite decimal string")
        num = _D(value)
    else:
        num = _D(value)
    if not num.is_finite():
        raise RadarValidationError("NON_FINITE_DECIMAL", f"{field} must be finite")
    exponent = num.as_tuple().exponent
    if num != _ZERO and (num.adjusted() > 24 or (isinstance(exponent, int) and exponent < -18)):
        raise RadarValidationError("DECIMAL_OUT_OF_RANGE", f"{field} outside the supported precision")
    num = _ZERO if num == _ZERO else num
    if (lo is not None and num < lo) or (hi is not None and num > hi):
        raise RadarValidationError("OUT_OF_RANGE", f"{field} must lie in [{lo}, {hi}]")
    return num


def _int(value: Any, field: str, lo: int = 0, hi: int | None = None) -> int:
    if type(value) is not int:
        raise RadarValidationError("INVALID_INT", f"{field} must be an exact int")
    if value < lo or (hi is not None and value > hi):
        raise RadarValidationError("OUT_OF_RANGE", f"{field} must lie in [{lo}, {hi}]")
    return value


def _bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise RadarValidationError("INVALID_BOOL", f"{field} must be an exact bool")
    return value


def _ident(value: Any, field: str, *, venue_like: bool = False) -> str:
    """A short safe label. The public Drift program id is accepted only in venue-like fields (so it can be
    vetoed) and is never emitted: ``_public`` renames it."""
    if (not isinstance(value, str) or not _IDENT_RE.fullmatch(value) or _unsafe_code(value, strict=True)
            or (value == DRIFT_PROGRAM_ID and not venue_like)):
        raise RadarValidationError("INVALID_IDENTIFIER", f"{field} must be a short safe label")
    return value


def _public(value: str) -> str:
    return "drift_v2" if value == DRIFT_PROGRAM_ID else value


def _div_up(numerator: Decimal, denominator: Decimal) -> Decimal:
    """``numerator / denominator`` rounded toward +infinity (both operands are non-negative)."""
    with localcontext(_CEIL_CTX):
        return numerator / denominator


def _bp_ceil(numerator: Decimal, denominator: Decimal) -> Decimal:
    """Ceiling-rounded ``numerator / denominator`` quantized UP to 1e-6 bp."""
    with localcontext(_CEIL_CTX):
        return (numerator / denominator).quantize(_Q6, rounding=ROUND_CEILING)


def _ceil_div(numerator: int, denominator: int) -> int:
    return -((-numerator) // denominator)


def _check_fields(obj: Any, allowed: frozenset[str], field: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise RadarValidationError("INVALID_OBJECT", f"{field} must be an object")
    unknown = set(obj) - allowed
    if unknown:
        raise RadarValidationError("UNKNOWN_FIELD", f"{field} has unsupported fields")
    return obj


# ---------------------------------------------------------------------------------------------
# Canonical JSON and hashing
# ---------------------------------------------------------------------------------------------
def _decimal_text(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("Expected a finite Decimal")
    if value == _ZERO:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _decimal_text(obj)
    if isinstance(obj, Mapping):
        return {str(key): _jsonable(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(value) for value in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(_jsonable(value) for value in obj)
    if isinstance(obj, (str, int, bool)) or obj is None:
        return obj
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(data: Any) -> str:
    """Deterministic ASCII JSON; Decimals are exact strings, NaN/Inf are impossible."""
    return json.dumps(_jsonable(data), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def canonical_sha256(data: Any) -> str:
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------------------------
# Context: coupling snapshot, R1 box stress, O4 self-defence
# ---------------------------------------------------------------------------------------------
_CONTEXT_FIELDS = frozenset({"couplings", "box_stress_bp", "box_stress_obs_ts_ms", "o4_vetoed_assets"})
_DECISION_DIRECTIONS = frozenset({"LONG", "SHORT"})


def _parse_context(context: Mapping[str, Any] | None, now_ms: int) -> dict[str, Any]:
    out: dict[str, Any] = {"decisions": {}, "box_bp": None, "box_ts": None, "o4_assets": frozenset()}
    if context is None:
        return out
    _check_fields(context, _CONTEXT_FIELDS, "context")
    _scan_tree(context, strict=False, exempt_keys=frozenset({"snapshot_sha256"}))

    couplings = context.get("couplings")
    if couplings is not None:
        if not isinstance(couplings, Mapping) or not isinstance(couplings.get("decisions"), Mapping):
            raise RadarValidationError("INVALID_COUPLING_SNAPSHOT", "couplings.decisions must be an object")
        top_ts = couplings.get("decision_ts_ms")
        if top_ts is not None and _int(top_ts, "couplings.decision_ts_ms", 0, _MAX_EPOCH_MS) > now_ms:
            raise RadarValidationError("FUTURE_COUPLING_DECISION")
        for cid, row in couplings["decisions"].items():
            if cid not in _SPEC_BY_ID:
                raise RadarValidationError("UNKNOWN_COUPLING_ID")
            if not isinstance(row, Mapping):
                raise RadarValidationError("INVALID_COUPLING_DECISION")
            symbol = row.get("symbol")
            if not isinstance(symbol, str) or not 0 < len(symbol) <= 96:
                raise RadarValidationError("INVALID_COUPLING_DECISION", "symbol")
            ts = _int(row.get("decision_ts_ms"), f"{cid}.decision_ts_ms", 0, _MAX_EPOCH_MS)
            if ts > now_ms:
                raise RadarValidationError("FUTURE_COUPLING_DECISION")
            direction = row.get("direction", "")
            if not isinstance(direction, str):
                raise RadarValidationError("INVALID_COUPLING_DECISION", "direction")
            out["decisions"][cid] = {
                "symbol": symbol.strip().lower(),
                "active": _bool(row.get("active"), f"{cid}.active"),
                "veto": _bool(row.get("veto"), f"{cid}.veto"),
                "direction": direction.strip().upper(),
                "conviction": _dec(row.get("conviction", "0"), f"{cid}.conviction", lo=_ZERO, hi=_ONE),
                "size_multiplier": _dec(row.get("size_multiplier", "1"), f"{cid}.size_multiplier", lo=_ZERO, hi=_D(100)),
                "stale": now_ms - ts > COUPLING_MAX_AGE_MS,
            }

    if context.get("box_stress_bp") is not None:
        out["box_bp"] = _dec(context["box_stress_bp"], "box_stress_bp", lo=_D("-10000"), hi=_D("100000"))
        out["box_ts"] = _int(context.get("box_stress_obs_ts_ms"), "box_stress_obs_ts_ms", 0, _MAX_EPOCH_MS)
        if out["box_ts"] > now_ms:
            raise RadarValidationError("FUTURE_OBSERVATION", "box_stress_obs_ts_ms")
    elif context.get("box_stress_obs_ts_ms") is not None:
        raise RadarValidationError("INVALID_CONTEXT", "box_stress_obs_ts_ms without box_stress_bp")

    assets = context.get("o4_vetoed_assets", ())
    if not isinstance(assets, (list, tuple)) or len(assets) > 256:
        raise RadarValidationError("INVALID_CONTEXT", "o4_vetoed_assets")
    out["o4_assets"] = frozenset(_ident(asset, "o4_vetoed_assets[]").lower() for asset in assets)
    return out


def _worse(a: str, b: str) -> str:
    return a if _REGIME_ORDER.index(a) >= _REGIME_ORDER.index(b) else b


def _box_state(ctx: Mapping[str, Any], now_ms: int) -> tuple[str, Decimal]:
    """R1 box-stress regime and sleeve multiplier. Any missing, stale or unreadable signal fails closed."""
    regimes: list[str] = []
    if ctx["box_bp"] is not None:
        if now_ms - ctx["box_ts"] > BOX_STRESS_MAX_AGE_MS:
            regimes.append("UNKNOWN_FAIL_CLOSED")
        else:
            bp = ctx["box_bp"]
            regimes.append("CRISIS" if bp >= BOX_CRISIS_BP else "STRESS" if bp >= BOX_STRESS_BP
                           else "ELEVATED" if bp >= BOX_ELEVATED_BP else "NORMAL")
    c10 = ctx["decisions"].get("C10_BOX_STRESS_X_ALL")
    if c10 is not None:
        if c10["stale"]:
            regimes.append("UNKNOWN_FAIL_CLOSED")
        elif not c10["active"] or c10["size_multiplier"] >= _ONE:
            regimes.append("NORMAL")
        else:
            mult = c10["size_multiplier"]
            regimes.append("ELEVATED" if mult >= _D("0.75") else "STRESS" if mult > _D("0.25") else "CRISIS")
    if not regimes:
        return "UNKNOWN_FAIL_CLOSED", _ZERO
    regime = regimes[0]
    for other in regimes[1:]:
        regime = _worse(regime, other)
    return regime, _REGIME_MULT[regime]


# ---------------------------------------------------------------------------------------------
# Candidate cost model (exact Decimal)
# ---------------------------------------------------------------------------------------------
_CANDIDATE_FIELDS = frozenset({
    "opportunity_id", "family", "asset", "venue", "protocol", "provider", "program_id", "route", "direction",
    "obs_ts_ms", "max_age_ms", "notional_usd", "gross_edge_bp", "confidence", "p_land", "costs",
    "requires_borrow", "hold_required", "depeg", "slippage_haircut_frac",
})
_ROUTE_FIELDS = frozenset({"venue", "protocol", "program_id", "dex"})
_COST_FIELDS = frozenset({
    "dex_fee_bp", "perp_fee_bp", "funding_drag_bp", "slippage_bp", "other_fixed_usd", "flash", "jito", "evm_gas",
})
_FLASH_FIELDS = frozenset({
    "lender", "amount_raw", "borrow_usd", "flash_loan_fee_sf", "referral_fee_bps", "claimed_fee_bp", "verified",
})
_JITO_FIELDS = frozenset({"floor_lamports", "profit_share_bp", "sol_usd"})
_EVM_FIELDS = frozenset({"gas_units", "base_fee_gwei", "priority_tip_gwei", "pga_profit_share_bp", "native_usd"})
_DEPEG_FIELDS = frozenset({"redemption_credible", "issuer_solvent"})
_DIRECTIONS = frozenset({"LONG", "SHORT", "NEUTRAL"})
_FLASH_LENDERS = frozenset({
    "none", "kamino", "marginfi_v2", "aave", "morpho", "balancer", "uniswap_v4", "fluid", "drift", "drift_v2",
})

_COST_KEYS = (
    "dex_fee_bp", "perp_fee_bp", "funding_drag_bp", "slippage_bp", "slippage_haircut_bp",
    "flash_fee_bp", "jito_tip_bp", "evm_gas_pga_bp", "other_fixed_bp",
)


def _usd_to_bp(usd: Decimal, notional: Decimal) -> Decimal:
    return _bp_ceil(usd * _BPS, notional)


def _flash_cost(flash: Any, notional: Decimal) -> tuple[Decimal, dict[str, Any], set[str], list[str]]:
    """Flash-loan fee in bp of ``notional`` (always rounded UP), provenance, vetoes and warnings."""
    vetoes: set[str] = set()
    warnings: list[str] = []
    if flash is None:
        return _ZERO, {"lender": "none", "source": "NO_FLASH_LOAN", "fee_bp": _ZERO}, vetoes, warnings
    flash = _check_fields(flash, _FLASH_FIELDS, "costs.flash")
    lender = _norm_key(flash.get("lender", "")) if isinstance(flash.get("lender"), str) else ""
    if lender not in _FLASH_LENDERS:
        raise RadarValidationError("UNKNOWN_FLASH_LENDER")
    borrow = _dec(flash["borrow_usd"], "flash.borrow_usd", lo=_ZERO, hi=_MAX_USD) if "borrow_usd" in flash else notional
    if borrow <= _ZERO:
        raise RadarValidationError("OUT_OF_RANGE", "flash.borrow_usd must be > 0")
    claimed = (_dec(flash["claimed_fee_bp"], "flash.claimed_fee_bp", lo=_ZERO, hi=_KAMINO_MAX_CLAIMED_BP)
               if flash.get("claimed_fee_bp") is not None else None)
    info: dict[str, Any] = {"lender": lender, "source": "", "fee_bp": _ZERO}

    if lender == "none":
        info["source"] = "NO_FLASH_LOAN"
        return _ZERO, info, vetoes, warnings

    if lender == "marginfi_v2":
        verified = _bool(flash.get("verified", False), "flash.verified")
        base = claimed if claimed is not None else _ZERO
        if verified:
            info["source"] = "MARGINFI_V2_VERIFIED"
            fee = _bp_ceil(base * borrow, notional)
        else:
            info["source"] = "MARGINFI_V2_UNVERIFIED_FLOORED"
            warnings.append("MARGINFI_V2_UNVERIFIED_FEE_FLOORED")
            fee = _bp_ceil(max(base, KAMINO_ASSUMED_FLASH_FEE_BP) * borrow, notional)
        info["fee_bp"] = fee
        return fee, info, vetoes, warnings

    if lender == "kamino":
        amount = _int(flash.get("amount_raw"), "flash.amount_raw", 1, 10**30)
        referral = _int(flash.get("referral_fee_bps", 0), "flash.referral_fee_bps", 0, 10_000)
        sf_raw = flash.get("flash_loan_fee_sf")
        sf = None if sf_raw is None else _int(sf_raw, "flash.flash_loan_fee_sf", 0, KAMINO_U64_MAX)
        if sf == KAMINO_U64_MAX:
            raise RadarValidationError("KAMINO_FLASH_LOANS_DISABLED")
        if sf is not None and sf > KAMINO_FRACTION_ONE:
            raise RadarValidationError("KAMINO_FEE_SF_OUT_OF_RANGE")
        zero_claim = sf == 0 or (sf is None and claimed is not None and claimed == _ZERO)
        if sf is not None and sf > 0:
            protocol = max(1, _ceil_div(amount * sf, KAMINO_FRACTION_ONE))
            source = "DECODED_RESERVE"
        else:
            assumed = max(KAMINO_ASSUMED_FLASH_FEE_BP, claimed if claimed is not None else _ZERO)
            protocol = max(1, math.ceil(Fraction(amount) * Fraction(assumed) / 10_000))  # exact rational ceiling
            source = "ASSUMED_CONSERVATIVE_BP"
            if zero_claim:
                vetoes.add("KAMINO_ZERO_FEE_UNVERIFIED")
                source = "ZERO_FEE_REJECTED_ASSUMED_BP"
            elif sf is None and claimed is None:
                warnings.append("KAMINO_FEE_UNDECODED_ASSUMED_1BP")
        referral_raw = max(1, _ceil_div(protocol * referral, 10_000)) if referral > 0 else 0
        total = protocol + referral_raw
        fee = _bp_ceil(_D(total) * _BPS * borrow, _D(amount) * notional)
        info.update(source=source, fee_bp=fee, fee_raw=total, amount_raw=amount)
        return fee, info, vetoes, warnings

    if lender in ("drift", "drift_v2"):
        info["source"] = "DRIFT_BLOCKED_CONSERVATIVE_FLOOR"
        fee = _bp_ceil(KAMINO_ASSUMED_FLASH_FEE_BP * borrow, notional)
        info["fee_bp"] = fee
        return fee, info, vetoes, warnings

    if claimed is None:
        raise RadarValidationError("FLASH_FEE_REQUIRED")
    fee = _bp_ceil(claimed * borrow, notional)
    info.update(source="CLAIMED_BP", fee_bp=fee)
    return fee, info, vetoes, warnings


def _jito_cost(jito: Any, notional: Decimal, gross_profit_usd: Decimal) -> Decimal:
    jito = _check_fields(jito, _JITO_FIELDS, "costs.jito")
    floor = _int(jito.get("floor_lamports"), "jito.floor_lamports", 0, 10**13)
    share = _dec(jito.get("profit_share_bp", 0), "jito.profit_share_bp", lo=_ZERO, hi=_BPS)
    sol_usd = _dec(jito.get("sol_usd"), "jito.sol_usd", lo=_ZERO, hi=_D("1000000"))
    if sol_usd <= _ZERO:
        raise RadarValidationError("OUT_OF_RANGE", "jito.sol_usd must be > 0")
    share_lamports = _ZERO
    if gross_profit_usd > _ZERO and share > _ZERO:
        share_lamports = _div_up(gross_profit_usd * _LAMPORTS_PER_SOL * share, sol_usd * _BPS)
    lamports = max(_D(floor), share_lamports.to_integral_value(rounding=ROUND_CEILING))
    return _usd_to_bp(lamports * sol_usd / _LAMPORTS_PER_SOL, notional)


def _evm_gas_cost(gas: Any, notional: Decimal, gross_profit_usd: Decimal) -> Decimal:
    gas = _check_fields(gas, _EVM_FIELDS, "costs.evm_gas")
    units = _int(gas.get("gas_units"), "evm_gas.gas_units", 0, 10**10)
    base_fee = _dec(gas.get("base_fee_gwei"), "evm_gas.base_fee_gwei", lo=_ZERO, hi=_D("1000000"))
    tip = _dec(gas.get("priority_tip_gwei", 0), "evm_gas.priority_tip_gwei", lo=_ZERO, hi=_D("1000000"))
    share = _dec(gas.get("pga_profit_share_bp", 0), "evm_gas.pga_profit_share_bp", lo=_ZERO, hi=_BPS)
    native_usd = _dec(gas.get("native_usd"), "evm_gas.native_usd", lo=_ZERO, hi=_D("10000000"))
    base_usd = _D(units) * base_fee * _GWEI * native_usd
    fixed_tip_usd = _D(units) * tip * _GWEI * native_usd
    share_tip_usd = gross_profit_usd * share / _BPS if gross_profit_usd > _ZERO else _ZERO
    return _usd_to_bp(base_usd + max(fixed_tip_usd, share_tip_usd), notional)


def _cost_model(costs: Any, notional: Decimal, gross_bp: Decimal, haircut_frac: Decimal) -> tuple[
        dict[str, Decimal], dict[str, Any], set[str], list[str]]:
    costs = _check_fields(costs if costs is not None else {}, _COST_FIELDS, "costs")
    gross_profit_usd = notional * gross_bp / _BPS
    out = dict.fromkeys(_COST_KEYS, _ZERO)
    for key in ("dex_fee_bp", "perp_fee_bp", "funding_drag_bp", "slippage_bp"):
        if key in costs:
            out[key] = _dec(costs[key], f"costs.{key}", lo=_ZERO, hi=_MAX_COST_BP)
    if gross_bp > _ZERO:
        out["slippage_haircut_bp"] = _bp_ceil(gross_bp * haircut_frac, _ONE)
    if "other_fixed_usd" in costs:
        out["other_fixed_bp"] = _usd_to_bp(_dec(costs["other_fixed_usd"], "costs.other_fixed_usd", lo=_ZERO, hi=_MAX_USD),
                                           notional)
    flash_bp, flash_info, vetoes, warnings = _flash_cost(costs.get("flash"), notional)
    out["flash_fee_bp"] = flash_bp
    if costs.get("jito") is not None:
        out["jito_tip_bp"] = _jito_cost(costs["jito"], notional, gross_profit_usd)
    if costs.get("evm_gas") is not None:
        out["evm_gas_pga_bp"] = _evm_gas_cost(costs["evm_gas"], notional, gross_profit_usd)
    return out, flash_info, vetoes, warnings


# ---------------------------------------------------------------------------------------------
# One candidate -> one radar row
# ---------------------------------------------------------------------------------------------
def _resolve_family(value: Any) -> dict[str, Any]:
    if not isinstance(value, str) or len(value) > 64:
        raise RadarValidationError("UNKNOWN_FAMILY")
    norm = _norm_key(value)
    if norm in _FAMILY_BY_NORM:
        return FAMILY_CATALOG[_FAMILY_BY_NORM[norm]]
    for closed in CLOSED_FAILED_FAMILIES:
        if norm.startswith(closed + "_"):  # e.g. roc_reset_v2: a variant of a closed family stays closed
            return FAMILY_CATALOG[closed]
    raise RadarValidationError("UNKNOWN_FAMILY")


def _evaluate_candidate(raw: Any, now_ms: int, ctx: Mapping[str, Any], box: tuple[str, Decimal],
                        min_edge: Decimal, drift: bool) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise RadarValidationError("CANDIDATE_NOT_OBJECT")
    _scan_tree(raw, strict=True)
    _check_fields(raw, _CANDIDATE_FIELDS, "candidate")

    oid = _ident(raw.get("opportunity_id"), "opportunity_id")
    fam = _resolve_family(raw.get("family"))
    asset = _ident(raw.get("asset"), "asset")
    venue = _public(_ident(raw.get("venue"), "venue", venue_like=True))
    for optional in ("protocol", "provider", "program_id"):
        if raw.get(optional) is not None:
            _ident(raw[optional], optional, venue_like=True)
    route = raw.get("route", ())
    if not isinstance(route, (list, tuple)) or len(route) > 8:
        raise RadarValidationError("INVALID_ROUTE")
    for leg in route:
        leg = _check_fields(leg, _ROUTE_FIELDS, "route[]")
        for value in leg.values():
            _ident(value, "route[]", venue_like=True)
    direction = raw.get("direction", "NEUTRAL")
    if not isinstance(direction, str) or direction.upper() not in _DIRECTIONS:
        raise RadarValidationError("INVALID_ENUM", "direction")
    direction = direction.upper()

    obs = _int(raw.get("obs_ts_ms"), "obs_ts_ms", 0, _MAX_EPOCH_MS)
    if obs > now_ms:
        raise RadarValidationError("FUTURE_OBSERVATION", "causality: observation is after now_ms")
    max_age = fam["max_age_ms"]
    if raw.get("max_age_ms") is not None:
        max_age = _int(raw["max_age_ms"], "max_age_ms", 1, fam["max_age_ms"])  # a caller may tighten, never loosen
    age = now_ms - obs

    notional = _dec(raw.get("notional_usd"), "notional_usd", lo=_ZERO, hi=_MAX_USD)
    if notional <= _ZERO:
        raise RadarValidationError("OUT_OF_RANGE", "notional_usd must be > 0")
    gross = _dec(raw.get("gross_edge_bp"), "gross_edge_bp", lo=-_MAX_EDGE_BP, hi=_MAX_EDGE_BP)
    confidence = _dec(raw.get("confidence"), "confidence", lo=_ZERO, hi=_ONE)
    p_land = _dec(raw.get("p_land", "1"), "p_land", lo=_ZERO, hi=_ONE)
    haircut = _dec(raw.get("slippage_haircut_frac", DEFAULT_SLIPPAGE_HAIRCUT_FRAC), "slippage_haircut_frac",
                   lo=_ZERO, hi=MAX_SLIPPAGE_HAIRCUT_FRAC)
    tags = fam["tags"]
    requires_borrow = _bool(raw.get("requires_borrow", False), "requires_borrow") or "borrow" in tags
    hold_required = _bool(raw.get("hold_required", False), "hold_required") or "hold" in tags
    depeg = raw.get("depeg")
    if depeg is not None:
        depeg = _check_fields(depeg, _DEPEG_FIELDS, "depeg")
        for key in depeg:
            _bool(depeg[key], f"depeg.{key}")

    costs, flash_info, vetoes, warnings = _cost_model(raw.get("costs"), notional, gross, haircut)
    all_in = sum(costs.values(), _ZERO)
    net = gross - all_in

    # --- vetoes: every one is a risk reduction and is never blocked ---------------------------------
    if drift:
        vetoes.add("DRIFT_HARD_BLOCKED")
    if age > max_age:
        vetoes.add("STALE_TELEMETRY")
    asset_key = asset.lower()
    if hold_required and asset_key in ctx["o4_assets"]:
        vetoes.add("O4_SELF_DEFENCE_NO_HOLD")
    if "depeg" in tags and not (depeg is not None and depeg.get("issuer_solvent") is True
                                and depeg.get("redemption_credible") is True):
        vetoes.add("INSOLVENT_DEPEG")
    regime, box_mult = box
    if requires_borrow and regime in ("CRISIS", "UNKNOWN_FAIL_CLOSED"):
        vetoes.add("R1_BOX_STRESS")

    # --- couplings ----------------------------------------------------------------------------------
    confirming: list[tuple[str, Decimal]] = []
    for spec in COUPLING_SPECS:
        decision = ctx["decisions"].get(spec.cid)
        if decision is None or spec.scope == "global":
            continue
        if spec.scope == "asset" and decision["symbol"] != asset_key:
            continue
        if fam["family"] in spec.veto and decision["veto"]:
            vetoes.add(spec.veto_code)
        if fam["family"] in spec.confirm and not decision["stale"]:
            fired = decision["active"] and decision["veto"] if spec.confirm_when == "VETO_ACTIVE" \
                else decision["active"] and not decision["veto"]
            opposed = (spec.scope == "asset" and decision["direction"] in _DECISION_DIRECTIONS
                       and direction in _DECISION_DIRECTIONS and decision["direction"] != direction)
            if fired and not opposed:
                confirming.append((spec.label, decision["conviction"]))
    boost = _ONE + min(COUPLING_MAX_BOOST, sum((COUPLING_CONFIRM_BOOST * conv for _, conv in confirming), _ZERO))
    leverage_mult = box_mult if requires_borrow else _ONE

    p_success = confidence * p_land
    if net > _ZERO:
        score = (net * p_success * boost * leverage_mult).quantize(_Q6, rounding=ROUND_HALF_EVEN)
    else:
        score = (net * p_success).quantize(_Q6, rounding=ROUND_HALF_EVEN)
    expected_usd = (notional * net / _BPS * p_success).quantize(_Q6, rounding=ROUND_HALF_EVEN)

    if "DRIFT_HARD_BLOCKED" in vetoes:
        posture = POSTURE_VETOED
    elif fam["closed"]:
        posture = POSTURE_CLOSED
    elif vetoes:
        posture = POSTURE_VETOED
    elif net <= _ZERO:
        posture = POSTURE_NEGATIVE
    elif net < min_edge:
        posture = POSTURE_WATCH
    else:
        posture = POSTURE_ACTIONABLE

    if posture in (POSTURE_VETOED, POSTURE_CLOSED):
        # A blocked row keeps its exact net edge for the audit trail but carries no score or expected value,
        # so no UI sort or sum can mistake it for a candidate.
        score = _ZERO
        expected_usd = _ZERO

    return {
        "opportunity_id": oid,
        "family": fam["family"],
        "owner_kind": fam["owner_kind"],
        "desk_id": fam["owner_id"] if fam["owner_kind"] == "desk" else None,
        "bot_id": fam["owner_id"] if fam["owner_kind"] == "bot" else None,
        "asset": asset,
        "venue": venue,
        "direction": direction,
        "obs_ts_ms": obs,
        "age_ms": age,
        "max_age_ms": max_age,
        "notional_usd": notional,
        "gross_edge_bp": gross,
        "cost_breakdown_bp": {key: costs[key] for key in _COST_KEYS},
        "all_in_cost_bp": all_in,
        "net_edge_bp": net,
        "flash": flash_info,
        "confidence": confidence,
        "p_land": p_land,
        "coupling_boost": boost,
        "leverage_multiplier": leverage_mult,
        "risk_adjusted_score": score,
        "expected_net_usd": expected_usd,
        "confirming_couplings": sorted({label for label, _ in confirming}),
        "active_vetoes": sorted(vetoes),
        "warnings": sorted(set(warnings)),
        "requires_borrow": requires_borrow,
        "hold_required": hold_required,
        "demo_only": "demo_only" in tags,
        "drift_blocked": "DRIFT_HARD_BLOCKED" in vetoes,
        "posture": posture,
        "actionable": posture == POSTURE_ACTIONABLE,
        "rank": None,
        "net_edge_rank": None,
        "live_order_capable": False,
    }


# ---------------------------------------------------------------------------------------------
# Ranking, summaries and the snapshot
# ---------------------------------------------------------------------------------------------
def _rank_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = [row for row in rows if row["posture"] in _RANKED_POSTURES]
    ranked.sort(key=lambda r: (-r["risk_adjusted_score"], -r["net_edge_bp"], -r["expected_net_usd"], r["opportunity_id"]))
    for position, row in enumerate(ranked, 1):
        row["rank"] = position
    by_edge = sorted(ranked, key=lambda r: (-r["net_edge_bp"], -r["risk_adjusted_score"], r["opportunity_id"]))
    for position, row in enumerate(by_edge, 1):
        row["net_edge_rank"] = position
    unranked = [row for row in rows if row["posture"] not in _RANKED_POSTURES]
    unranked.sort(key=lambda r: (_POSTURE_ORDER.index(r["posture"]), r["opportunity_id"]))
    return ranked + unranked


def _owner_summary(rows: Sequence[Mapping[str, Any]], key: str, owner_id: str) -> dict[str, Any]:
    mine = [row for row in rows if row[key] == owner_id]
    ranked = [row for row in mine if row["rank"] is not None]
    best = min(ranked, key=lambda r: r["rank"]) if ranked else None
    return {
        key: owner_id,
        "status": "COVERED" if mine else "STAGED",
        "candidates": len(mine),
        "ranked": len(ranked),
        "actionable": sum(1 for row in mine if row["actionable"]),
        "vetoed": sum(1 for row in mine if row["posture"] == POSTURE_VETOED),
        "closed": sum(1 for row in mine if row["posture"] == POSTURE_CLOSED),
        "negative": sum(1 for row in mine if row["posture"] == POSTURE_NEGATIVE),
        "best_opportunity_id": best["opportunity_id"] if best else None,
        "best_net_edge_bp": best["net_edge_bp"] if best else None,
    }


def _coupling_summary(rows: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]) -> list[dict[str, Any]]:
    out = []
    for spec in COUPLING_SPECS:
        decision = ctx["decisions"].get(spec.cid)
        if decision is None:
            status = "NOT_EVALUATED"
        elif decision["veto"]:
            status = "VETO_ACTIVE"
        else:
            status = "ACTIVE" if decision["active"] else "INACTIVE"
        if spec.scope == "global":
            vetoed = sum(1 for row in rows if "R1_BOX_STRESS" in row["active_vetoes"])
            confirmed = 0
        else:
            vetoed = sum(1 for row in rows if spec.veto_code and spec.veto_code in row["active_vetoes"]
                         and row["family"] in spec.veto)
            confirmed = sum(1 for row in rows if spec.label in row["confirming_couplings"])
        out.append({
            "coupling_id": spec.cid, "label": spec.label, "status": status,
            "stale": bool(decision and decision["stale"]), "confirmed_count": confirmed, "vetoed_count": vetoed,
        })
    return out


def _assert_invariants(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    drift_exec = sum(1 for r in rows if r["drift_blocked"] and (r["actionable"] or r["rank"] is not None
                                                                or r["posture"] != POSTURE_VETOED))
    closed_exec = sum(1 for r in rows if r["family"] in CLOSED_FAILED_FAMILIES
                      and (r["actionable"] or r["rank"] is not None or r["posture"] != POSTURE_CLOSED)
                      and not r["drift_blocked"])
    kamino_zero = sum(1 for r in rows if r["flash"]["lender"] == "kamino" and r["flash"]["fee_bp"] == _ZERO)
    ranked = [r for r in rows if r["rank"] is not None]
    ranked_clean = all(r["net_edge_bp"] > _ZERO and not r["active_vetoes"] for r in ranked)
    if drift_exec or closed_exec or kamino_zero or not ranked_clean or any(r["live_order_capable"] for r in rows):
        raise RadarInvariantError("radar safety invariant violated")
    return {
        "drift_executable_count": drift_exec,
        "closed_actionable_count": closed_exec,
        "kamino_zero_bp_accepted_count": kamino_zero,
        "ranked_rows_have_positive_net_edge_and_no_veto": ranked_clean,
        "live_order_capable": False,
    }


def _assert_viewer_safe(payload: Any) -> None:
    """Last line of defence: the emitted snapshot must itself pass the zero-trust scan."""
    if DRIFT_PROGRAM_ID in canonical_json(payload):
        raise RadarInvariantError("the Drift program id must never be emitted")
    _scan_tree(_jsonable(payload), strict=True,
               exempt_keys=frozenset({"snapshot_sha256"}))


def _safe_label(value: Any) -> str | None:
    if isinstance(value, str) and _IDENT_RE.fullmatch(value) and not _unsafe_code(value, strict=True) \
            and value != DRIFT_PROGRAM_ID:
        return value
    return None


def build_unified_opportunity_radar(
    candidates: Sequence[Mapping[str, Any]],
    *,
    now_ms: int,
    context: Mapping[str, Any] | None = None,
    min_net_edge_bp: Any = MIN_ACTIONABLE_NET_EDGE_BP,
) -> dict[str, Any]:
    """Rank every candidate across all desks, bots and couplings. Pure function of its arguments."""
    now = _int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
    if not isinstance(candidates, (list, tuple)):
        raise RadarValidationError("INVALID_CANDIDATES", "candidates must be a list")
    if len(candidates) > MAX_CANDIDATES:
        raise RadarValidationError("TOO_MANY_CANDIDATES")
    with localcontext(_CTX):
        min_edge = _dec(min_net_edge_bp, "min_net_edge_bp", lo=_ZERO, hi=_MAX_EDGE_BP)
        ctx = _parse_context(context, now)
        box = _box_state(ctx, now)

        id_counts: dict[str, int] = {}
        for raw in candidates:
            label = _safe_label(raw.get("opportunity_id")) if isinstance(raw, Mapping) else None
            if label is not None:
                id_counts[label] = id_counts.get(label, 0) + 1

        rows: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        drift_seen = 0
        for raw in candidates:
            drift = _detect_drift(raw)
            drift_seen += 1 if drift else 0
            label = _safe_label(raw.get("opportunity_id")) if isinstance(raw, Mapping) else None
            try:
                if label is not None and id_counts[label] > 1:
                    raise RadarValidationError("DUPLICATE_OPPORTUNITY_ID")
                rows.append(_evaluate_candidate(raw, now, ctx, box, min_edge, drift))
            except RadarValidationError as error:
                family = None
                try:
                    family = _resolve_family(raw.get("family"))["family"] if isinstance(raw, Mapping) else None
                except RadarValidationError:
                    family = None
                rejected.append({
                    "opportunity_id": label, "family": family, "code": error.code, "drift_detected": drift,
                })
        rejected.sort(key=lambda r: (r["code"], r["opportunity_id"] or "", r["family"] or ""))

        ordered = _rank_rows(rows)
        invariants = _assert_invariants(ordered)
        posture_counts = {posture: sum(1 for r in ordered if r["posture"] == posture) for posture in _POSTURE_ORDER}
        veto_counts = {code: sum(1 for r in ordered if code in r["active_vetoes"]) for code in VETO_CODES}
        desks = [_owner_summary(ordered, "desk_id", desk) | {"name": DESK_NAMES[desk]} for desk in DESK_IDS]
        bots = [_owner_summary(ordered, "bot_id", bot) for bot in BOT_IDS]
        top = [r for r in ordered if r["rank"] is not None][:1]
        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "as_of_ms": now,
            "params": {
                "min_net_edge_bp": min_edge,
                "slippage_haircut_default": DEFAULT_SLIPPAGE_HAIRCUT_FRAC,
                "coupling_confirm_boost": COUPLING_CONFIRM_BOOST,
                "coupling_max_boost": COUPLING_MAX_BOOST,
                "box_stress_regime": box[0],
                "box_stress_multiplier": box[1],
                "closed_failed_families": list(CLOSED_FAILED_FAMILIES),
            },
            "desks": desks,
            "bots": bots,
            "couplings": _coupling_summary(ordered, ctx),
            "opportunities": ordered,
            "rejected": rejected,
            "summary": {
                "candidate_count": len(candidates),
                "opportunity_count": len(ordered),
                "ranked_count": sum(1 for r in ordered if r["rank"] is not None),
                "actionable_count": posture_counts[POSTURE_ACTIONABLE],
                "rejected_count": len(rejected),
                "posture_counts": posture_counts,
                "veto_counts": veto_counts,
                "desks_total": len(DESK_IDS),
                "desks_covered": sum(1 for d in desks if d["status"] == "COVERED"),
                "bots_total": len(BOT_IDS),
                "bots_covered": sum(1 for b in bots if b["status"] == "COVERED"),
                "couplings_total": len(ALL_COUPLING_IDS),
                "couplings_evaluated": sum(1 for c in ctx["decisions"]),
                "drift_candidates_seen": drift_seen,
                "drift_blocked_count": sum(1 for r in ordered if r["drift_blocked"]),
                "drift_executable_count": invariants["drift_executable_count"],
                "closed_failed_suppressed_count": posture_counts[POSTURE_CLOSED],
                "top_opportunity_id": top[0]["opportunity_id"] if top else None,
                "top_net_edge_bp": top[0]["net_edge_bp"] if top else None,
                "total_expected_net_usd": sum((r["expected_net_usd"] for r in ordered if r["actionable"]), _ZERO),
            },
            "invariants": invariants,
        }
        payload = _jsonable(payload)
        _assert_viewer_safe(payload)
        return payload | {"snapshot_sha256": canonical_sha256(payload)}


def verify_unified_opportunity_radar(doc: Mapping[str, Any]) -> bool:
    """True when ``doc`` is an untampered radar snapshot (hash, schema, hard flags and Drift invariant)."""
    try:
        body = {key: value for key, value in doc.items() if key != "snapshot_sha256"}
        digest = doc.get("snapshot_sha256")
        return (isinstance(digest, str) and hmac.compare_digest(digest, canonical_sha256(body))
                and doc.get("schema") == SCHEMA and doc.get("live_order_capable") is False
                and doc.get("paper_shadow_only") is True
                and doc["summary"]["drift_executable_count"] == 0
                and doc["invariants"]["drift_executable_count"] == 0)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def ranking_digest(snapshot: Mapping[str, Any]) -> str:
    """Digest of the ordered decision content only (rank, id, posture, edge, score)."""
    return canonical_sha256([
        [r["rank"], r["opportunity_id"], r["posture"], r["net_edge_bp"], r["risk_adjusted_score"]]
        for r in snapshot["opportunities"]
    ])


# ---------------------------------------------------------------------------------------------
# Deterministic offline sample (every desk, every bot, every coupling, every veto)
# ---------------------------------------------------------------------------------------------
def _decision(symbol: str, now_ms: int, *, active: bool = True, veto: bool = False,
              direction: str = "LONG", conviction: str = "0.8", mult: str = "1") -> dict[str, Any]:
    return {"symbol": symbol, "decision_ts_ms": now_ms - 1_000, "active": active, "veto": veto,
            "direction": direction, "conviction": conviction, "size_multiplier": mult}


def sample_radar_context(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Coupling snapshot shaped like ``apex.master_couplings_engine.evaluate_all_couplings`` output."""
    decisions = {
        "C01_SHIELD_X_PERPS": _decision("KIMCHI", now_ms, direction="SHORT"),
        "C02_ROC_RESET_X_CARRY": _decision("SOL", now_ms, conviction="0.7"),
        "C03_WHALE_X_ROC_RESET": _decision("SOL", now_ms, conviction="0.6"),
        "C04_TWAP_X_FADE_VETO": _decision("xyz:NVDA", now_ms, veto=True, direction="VETO", conviction="1"),
        "C05_WEATHER_X_ENERGY_XYZ": _decision("xyz:NG", now_ms, direction="LONG", conviction="0.84"),
        "C06_DISTRESS_X_CARRY": _decision("USDe", now_ms, conviction="0.9"),
        "C07_SHIELD_M1_M3_CONFLUENCE": _decision("MintCleanLaunch001", now_ms, conviction="0.9", mult="1"),
        "C08_M2_INVERSE_FACTORY_BLACKLIST": _decision("MintFactoryTrap002", now_ms, veto=True,
                                                      direction="BLACKLIST", conviction="1"),
        "C09_RATE_X_CARRY": _decision("carry_sameday", now_ms, conviction="0.8"),
        "C10_BOX_STRESS_X_ALL": _decision("ALL", now_ms, active=False, direction="NEUTRAL", conviction="0"),
        "C11_O2_CASCADE_VETO_X_FADE": _decision("ETH", now_ms, veto=True, direction="VETO", conviction="1"),
        "C12_G2_X_M5_HIGH_CONVICTION_SHORT": _decision("UNLOCKMEME", now_ms, direction="SHORT",
                                                       conviction="0.85"),
        "C13_S3_X_ROC_RESET": _decision("BTC", now_ms, conviction="0.7"),
        "C14_O1_X_MEME_COLLAPSE_LIQ": _decision("POPCAT", now_ms, veto=True, direction="EXIT",
                                                conviction="1"),
        "C15_G1_X_S1_THERMAL_OVERNIGHT": _decision("xyz:NVDA", now_ms, direction="SHORT", conviction="0.75"),
    }
    return {
        "couplings": {"decision_ts_ms": now_ms - 1_000, "decisions": decisions},
        "box_stress_bp": "42.5",
        "box_stress_obs_ts_ms": now_ms - 60_000,
        "o4_vetoed_assets": ["JELLYX"],
    }


def _kamino_sf(bp: int, extra: int = 12_345_678) -> int:
    return _ceil_div(bp * KAMINO_FRACTION_ONE, 10_000) + extra  # deliberately not a round fraction


def sample_radar_candidates(now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Deterministic candidates covering every desk, every bot, and every veto / closed / Drift case."""
    n = _int(now_ms, "now_ms", 10_000_000, _MAX_EPOCH_MS - 86_400_000)

    def cand(oid: str, family: str, asset: str, venue: str, gross: str, notional: str, *, age: int = 5_000,
             direction: str = "NEUTRAL", conf: str = "0.7", p_land: str = "1", costs: dict | None = None,
             **extra: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "opportunity_id": oid, "family": family, "asset": asset, "venue": venue, "direction": direction,
            "obs_ts_ms": n - age, "notional_usd": notional, "gross_edge_bp": gross, "confidence": conf,
            "p_land": p_land,
        }
        if costs is not None:
            row["costs"] = costs
        return row | extra

    perp = {"perp_fee_bp": "3.5", "funding_drag_bp": "1.2", "slippage_bp": "0.8"}
    dex = {"dex_fee_bp": "5", "slippage_bp": "1.5"}
    evm_gas = {"gas_units": 450_000, "base_fee_gwei": "0.9", "priority_tip_gwei": "1.5", "pga_profit_share_bp": "1500",
               "native_usd": "24.5"}
    jito = {"floor_lamports": 10_000, "profit_share_bp": "2000", "sol_usd": "165.5"}
    out = [
        # ---- 10 desks -------------------------------------------------------------------------------
        cand("D-TREND-BAYES-BTC", "BAYES_BAND", "BTC", "binance_perp", "34", "250000", direction="LONG",
             conf="0.62", costs=perp, age=120_000),
        cand("D-TREND-BAYES-SOL", "BAYES_BAND", "SOL", "binance_perp", "30", "200000", direction="LONG",
             conf="0.6", costs=perp, age=120_000),
        cand("D-CARRY-SOL", "CARRY_BINANCE_RANKED", "SOL", "binance_perp", "26", "150000", direction="LONG",
             conf="0.66", costs={"perp_fee_bp": "4", "funding_drag_bp": "0.5"}, age=600_000),
        cand("D-CARRY-H7-ETH", "H7_BASIS_CONVERGENCE", "ETH", "binance_perp", "19", "200000", direction="SHORT",
             conf="0.6", costs={"perp_fee_bp": "4.5", "funding_drag_bp": "1"}, age=900_000),
        cand("D-FADE-ETH-VETOED", "WEEKEND_FADE", "ETH", "hl_perp", "41", "80000", direction="LONG", conf="0.55",
             costs=perp),
        cand("D-FADE-NVDA-VETOED", "WEEKEND_FADE", "xyz:NVDA", "hl_xyz", "37", "60000", direction="SHORT", conf="0.55",
             costs=perp),
        cand("D-FADE-TSLA-CLEAN", "WEEKEND_FADE", "xyz:TSLA", "hl_xyz", "33", "60000", direction="SHORT", conf="0.58",
             costs=perp),
        cand("D-MEME-M1-CLEAN", "M1_BLOCK0_SNIPER", "MintCleanLaunch001", "pump_fun", "950", "400", direction="LONG",
             conf="0.4", p_land="0.7", costs={"slippage_bp": "120", "jito": {"floor_lamports": 50_000,
                                                                              "profit_share_bp": "1000", "sol_usd": "165.5"}}),
        cand("D-MEME-M3-BLACKLISTED", "M3_SMART_WALLET_COPY", "MintFactoryTrap002", "pump_fun", "700", "400",
             direction="LONG", conf="0.45", costs={"slippage_bp": "90"}),
        cand("D-MEME-M5-ROT", "M5_SHORT_THE_ROT", "UNLOCKMEME", "hl_perp", "88", "20000", direction="SHORT",
             conf="0.64", costs=perp),
        cand("D-MEME-M5-KIMCHI", "M5_SHORT_THE_ROT", "KIMCHI", "hl_perp", "61", "12000", direction="SHORT",
             conf="0.6", costs=perp),
        cand("D-MEME-M8-LISTING", "M8_CEX_LISTING_SNIPER", "LISTCOIN", "hl_perp", "120", "15000", direction="LONG",
             conf="0.5", costs=perp),
        cand("D-LIQ-O1-POPCAT", "O1_LIQUIDATOR", "POPCAT", "kamino", "140", "5000", conf="0.6",
             p_land="0.8", costs={"flash": {"lender": "marginfi_v2", "verified": True}, "slippage_bp": "10",
                                  "jito": jito}),
        cand("D-LIQ-O2-ETH", "O2_CASCADE_FOLLOW", "ETH", "hl_perp", "52", "90000", direction="SHORT", conf="0.6",
             costs=perp),
        cand("D-LIQ-O4-JELLYX-VETOED", "O4_MANIPULATION_FADE", "JELLYX", "hl_perp", "75", "10000", direction="SHORT",
             conf="0.5", costs=perp),
        cand("D-RATE-R2-USD", "R2_USD_BOX_RATE_ARB", "USD", "deribit_box", "21", "100000", direction="NEUTRAL",
             conf="0.7", costs={"other_fixed_usd": "40", "funding_drag_bp": "2"}, age=1_200_000),
        cand("D-GT-G2-UNLOCKMEME", "G2_ONCHAIN_THERMAL", "UNLOCKMEME", "hl_perp", "64", "20000", direction="SHORT",
             conf="0.6", costs=perp, age=60_000),
        cand("D-GT-G1-NVDA", "G1_AI_THERMAL", "xyz:NVDA", "hl_xyz", "58", "40000", direction="SHORT", conf="0.52",
             costs=perp, age=1_800_000),
        cand("D-SESS-S1-MT5-NVDA", "S1_MT5_DEMO_SESSION", "xyz:NVDA", "mt5_demo", "29", "25000", direction="SHORT",
             conf="0.5", costs={"perp_fee_bp": "3", "slippage_bp": "1"}, age=1_800_000),
        cand("D-SESS-S2-MT5-EURUSD", "S2_MT5_DEMO_TUG_OF_WAR", "EURUSD", "mt5_demo", "18", "25000",
             direction="LONG", conf="0.5", costs={"perp_fee_bp": "2", "slippage_bp": "1"}, age=1_800_000),
        cand("D-WX-I2-NG", "I2_WEATHER_MARKETS", "xyz:NG", "polymarket", "310", "1500", direction="LONG", conf="0.57",
             costs={"dex_fee_bp": "20", "slippage_bp": "15"}, age=1_800_000),
        cand("D-FLOW-TWAP-NVDA", "TWAP_FOLLOW", "xyz:NVDA", "hl_xyz", "27", "70000", direction="LONG", conf="0.56",
             costs=perp),
        cand("D-FLOW-DEPEG-USDE", "DEPEG_REDEMPTION", "USDe", "psm", "230", "30000", direction="LONG", conf="0.68",
             costs={"dex_fee_bp": "4", "slippage_bp": "12"}, depeg={"issuer_solvent": True, "redemption_credible": True}),
        # ---- 11 standalone bots ------------------------------------------------------------------------
        cand("B-MEV-HYPEREVM", "HYPEREVM_KEEPER_MEV", "HYPE", "hyperevm_dex", "46", "12000", conf="0.7", p_land="0.6",
             costs={"dex_fee_bp": "6", "evm_gas": evm_gas}),
        cand("B-MEV-FELIX", "FELIX_CDP_LIQUIDATION", "HYPE", "felix", "180", "9000", conf="0.72", p_land="0.5",
             costs={"evm_gas": evm_gas}),
        cand("B-MEV-MORPHO", "MORPHO_LIQUIDATION", "WETH", "morpho", "95", "15000", conf="0.66", p_land="0.5",
             costs={"flash": {"lender": "morpho", "claimed_fee_bp": "0"}, "evm_gas": evm_gas}),
        cand("B-MEV-HYPERLEND", "HYPERLEND_LIQUIDATION", "HYPE", "hyperlend", "110", "7000", conf="0.64", p_land="0.5",
             costs={"evm_gas": evm_gas}),
        cand("B-SUI-PTB", "SUI_PTB_ARB", "SUI", "deepbook", "72", "6000", conf="0.7", p_land="0.8",
             costs={"dex_fee_bp": "2", "slippage_bp": "3", "other_fixed_usd": "0.4"}),
        cand("B-KEEPERS-PGA", "EVM_KEEPER_PGA", "ETH", "base_keeper", "55", "20000", conf="0.62", p_land="0.55",
             costs={"evm_gas": evm_gas}),
        cand("B-HIDDEN-FIREPIT", "FIREPIT_PRELIQ_EVC", "UNI", "uniswap_firepit", "88", "11000", conf="0.6",
             p_land="0.5", costs={"evm_gas": evm_gas}),
        cand("B-UNIV4-FLUID", "UNIV4_FLUID_FLASH_ARB", "ETH", "uniswap_v4", "39", "50000", conf="0.66", p_land="0.7",
             costs={"flash": {"lender": "uniswap_v4", "claimed_fee_bp": "0"}, "dex_fee_bp": "5", "evm_gas": evm_gas}),
        cand("B-OEV-REBASE", "OEV_ORACLE_REBASE", "stETH", "redstone_atom", "67", "18000", conf="0.58", p_land="0.5",
             costs={"evm_gas": evm_gas}),
        cand("B-PGA-OPTIMIZER", "PGA_GAS_TIP_OPTIMIZER", "ETH", "base_keeper", "22", "30000", conf="0.7",
             costs={"evm_gas": {**evm_gas, "pga_profit_share_bp": "3000"}}),
        cand("B-SOL-CLMM-KAMINO", "SOL_JITO_CLMM_DLMM", "SOL", "orca_whirlpool", "85", "25000", conf="0.64",
             p_land="0.55", costs={"dex_fee_bp": "4", "slippage_bp": "2",
                                   "flash": {"lender": "kamino", "amount_raw": 25_000_000_000,
                                             "flash_loan_fee_sf": _kamino_sf(3), "referral_fee_bps": 1500},
                                   "jito": jito}),
        cand("B-SOL-LST-MARGINFI", "SOL_LST_ARB", "JitoSOL", "meteora_dlmm", "31", "40000", conf="0.68", p_land="0.6",
             costs={"dex_fee_bp": "2", "flash": {"lender": "marginfi_v2", "verified": True}, "jito": jito}),
        cand("B-SOL-MARGINFI-LIQ", "SOL_MARGINFI_LIQUIDATION", "POPCAT", "marginfi", "210", "6000", conf="0.6",
             p_land="0.5", costs={"flash": {"lender": "marginfi_v2", "verified": True}, "jito": jito}),
        cand("B-SOL-KAMINO-LIQ", "SOL_KAMINO_LIQUIDATION", "POPCAT", "kamino", "190", "6000", conf="0.62",
             p_land="0.5", costs={"flash": {"lender": "kamino", "amount_raw": 6_000_000_000,
                                            "flash_loan_fee_sf": _kamino_sf(2)}, "jito": jito}),
        cand("B-SOL-KAMINO-ZERO-CLAIM", "SOL_JITO_CLMM_DLMM", "SOL", "raydium_clmm", "60", "20000", conf="0.6",
             p_land="0.5", costs={"flash": {"lender": "kamino", "amount_raw": 20_000_000_000, "claimed_fee_bp": "0"},
                                  "jito": jito}),
        cand("B-MEME-JITO-SNIPE", "MEME_JITO_SNIPE", "MintCleanLaunch001", "pump_fun", "820", "350", conf="0.42",
             p_land="0.65", costs={"slippage_bp": "110", "jito": {"floor_lamports": 80_000, "profit_share_bp": "1500",
                                                                  "sol_usd": "165.5"}}),
        cand("B-MEME-JITO-ARBATH", "MEME_JITO_ARB_ATH", "ATHCOIN", "raydium_clmm", "130", "3000", conf="0.5",
             p_land="0.5", costs={"dex_fee_bp": "25", "slippage_bp": "20", "jito": jito}),
        cand("B-DEPEG-PSM-USDE", "STABLE_DEPEG_PSM", "USDe", "psm", "210", "25000", direction="LONG", conf="0.66",
             p_land="0.8", costs={"dex_fee_bp": "3", "slippage_bp": "10"},
             depeg={"issuer_solvent": True, "redemption_credible": True}),
        cand("B-DEPEG-INSOLVENT", "STABLE_DEPEG_PSM", "USDx", "psm", "900", "10000", direction="LONG", conf="0.5",
             costs={"dex_fee_bp": "3", "slippage_bp": "10"},
             depeg={"issuer_solvent": False, "redemption_credible": True}),
        cand("B-HYPERCORE-EVM-BASIS", "HYPERCORE_EVM_BASIS", "HYPE", "hypercore_hyperevm", "24", "45000",
             conf="0.7", p_land="0.8", costs={"perp_fee_bp": "2.5", "evm_gas": evm_gas}),
        # ---- edge cases ----------------------------------------------------------------------------------
        cand("X-DRIFT-V2-HUGE", "SOL_JITO_CLMM_DLMM", "SOL", "drift_v2", "9000", "100000", conf="1", p_land="1",
             costs={"dex_fee_bp": "1"}, program_id=DRIFT_PROGRAM_ID),
        cand("X-STALE-CLMM", "SOL_JITO_CLMM_DLMM", "WIF", "orca_whirlpool", "80", "10000", conf="0.6", age=300_000,
             costs={"dex_fee_bp": "4"}),
        cand("X-NEGATIVE-EDGE", "SUI_PTB_ARB", "SUI", "deepbook", "6", "5000", conf="0.7",
             costs={"dex_fee_bp": "6", "slippage_bp": "3"}),
        cand("X-BORROW-CARRY-R1", "H7_BASIS_CONVERGENCE", "BTC", "binance_perp", "15", "100000", direction="LONG",
             conf="0.6", costs={"perp_fee_bp": "3"}, requires_borrow=True),
    ]
    closed = (
        ("X-CLOSED-ROC-RESET", "roc_reset", "BTC"),
        ("X-CLOSED-BUY-BREAKERS", "buy_the_breakers", "SOL"),
        ("X-CLOSED-LEAD-LAG", "lead_lag", "ETH"),
        ("X-CLOSED-HOUR-SEASON", "hour_season", "BTC"),
        ("X-CLOSED-ROUND-NUMBERS", "round_numbers", "ETH"),
        ("X-CLOSED-XYZ-MOM", "xyz_mom", "xyz:NVDA"),
        ("X-CLOSED-STOPGRID", "stopgrid", "SOL"),
    )
    for oid, family, asset in closed:
        out.append(cand(oid, family, asset, "binance_perp", "400", "50000", conf="0.9", costs={"perp_fee_bp": "3"}))
    return out


def sample_radar_inputs(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    return {"candidates": sample_radar_candidates(now_ms), "context": sample_radar_context(now_ms)}


def sample_unified_opportunity_radar(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Deterministic radar over the offline fixtures: all 10 desks, all 11 bots, all 15 couplings."""
    inputs = sample_radar_inputs(now_ms)
    return build_unified_opportunity_radar(inputs["candidates"], now_ms=now_ms, context=inputs["context"])


def sample_radar_frames(now_ms: int = SAMPLE_NOW_MS, count: int = 4, step_ms: int = 60_000) -> list[dict[str, Any]]:
    """A small causal timeline of radar inputs (frame k is observed at ``now_ms + k * step_ms``)."""
    frames = []
    for k in range(_int(count, "count", 2, 64)):
        t = now_ms + k * step_ms
        frames.append({"now_ms": t, **sample_radar_inputs(t)})
    return frames


# ---------------------------------------------------------------------------------------------
# Causality proof: prefix_sha256 invariance under future perturbation + lookahead-leak probe
# ---------------------------------------------------------------------------------------------
def _perturb_future_frame(frame: Mapping[str, Any], k: int) -> dict[str, Any]:
    """Make the future loud: reverse and triple every edge, inject an extreme Drift row and a crisis reading."""
    now = frame["now_ms"]
    cands = []
    for raw in reversed(list(frame["candidates"])):
        row = copy.deepcopy(dict(raw))
        row["gross_edge_bp"] = str(min(_D(9_999), _D(str(row["gross_edge_bp"])) * 3 + 5))
        cands.append(row)
    cands.append({
        "opportunity_id": f"PERTURB-DRIFT-{k}", "family": "SOL_JITO_CLMM_DLMM", "asset": "SOL", "venue": "drift_v2",
        "obs_ts_ms": now - 1_000, "notional_usd": "1000000", "gross_edge_bp": "9999", "confidence": "1",
        "program_id": DRIFT_PROGRAM_ID,
    })
    context = copy.deepcopy(dict(frame.get("context") or {}))
    context["box_stress_bp"] = str(150 + k)
    context["box_stress_obs_ts_ms"] = now - 1_000
    return {"now_ms": now, "candidates": cands, "context": context}


def _inject_future_leaks(frame: Mapping[str, Any], donors: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Copy later frames' candidates into this frame, observed one millisecond AFTER this frame's clock."""
    now = frame["now_ms"]
    cands = [copy.deepcopy(dict(raw)) for raw in frame["candidates"]]
    for j, donor in enumerate(donors):
        for i, raw in enumerate(donor["candidates"]):
            leak = copy.deepcopy(dict(raw))
            leak["opportunity_id"] = f"LEAK-{j}-{i}"
            leak["obs_ts_ms"] = now + 1
            leak["gross_edge_bp"] = "9999"
            leak["confidence"] = "1"
            cands.append(leak)
    return {"now_ms": now, "candidates": cands, "context": frame.get("context")}


def prove_radar_causality(
    frames: Sequence[Mapping[str, Any]],
    *,
    split_index: int | None = None,
    builder: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Prove the radar is causal.

    1. Prefix invariance: results for frames ``[0, split)`` are byte-identical when the future suffix is
       reordered, tripled and flooded with an extreme Drift row and a crisis reading.
    2. Lookahead probe: injecting future-observed candidates (observed after the frame's own clock) into the
       prefix must not change the prefix ranking; every injected row must be rejected ``FUTURE_OBSERVATION``.
    """
    build = builder or build_unified_opportunity_radar
    if len(frames) < 2:
        raise RadarValidationError("TIMELINE_TOO_SHORT", "need at least 2 frames")
    last = -1
    for frame in frames:
        ts = _int(frame["now_ms"], "frame.now_ms", 1, _MAX_EPOCH_MS)
        if ts < last:
            raise RadarValidationError("NON_MONOTONIC_TIMELINE")
        last = ts
    idx = len(frames) // 2 if split_index is None else _int(split_index, "split_index", 1, len(frames) - 1)

    def run(frame: Mapping[str, Any]) -> dict[str, Any]:
        return build(frame["candidates"], now_ms=frame["now_ms"], context=frame.get("context"))

    original = [run(frame) for frame in frames]
    prefix_sha = canonical_sha256([snap["snapshot_sha256"] for snap in original[:idx]])
    suffix_sha = canonical_sha256([snap["snapshot_sha256"] for snap in original[idx:]])

    perturbed_suffix = [_perturb_future_frame(frame, k) for k, frame in enumerate(frames[idx:])]
    perturbed = [run(frame) for frame in list(frames[:idx]) + perturbed_suffix]
    prefix_perturbed_sha = canonical_sha256([snap["snapshot_sha256"] for snap in perturbed[:idx]])
    suffix_perturbed_sha = canonical_sha256([snap["snapshot_sha256"] for snap in perturbed[idx:]])
    drift_ok = all(snap["summary"]["drift_executable_count"] == 0 for snap in perturbed)

    donors = list(frames[idx:])
    leak_runs = [run(_inject_future_leaks(frame, donors)) for frame in frames[:idx]]
    ranking_equal = all(
        hmac.compare_digest(ranking_digest(orig), ranking_digest(leak))
        for orig, leak in zip(original[:idx], leak_runs)
    )
    expected_leaks = sum(len(donor["candidates"]) for donor in donors)
    leaks_rejected = all(
        sum(1 for r in snap["rejected"] if r["code"] == "FUTURE_OBSERVATION"
            and (r["opportunity_id"] or "").startswith("LEAK-")) == expected_leaks
        for snap in leak_runs
    )
    prefix_equal = hmac.compare_digest(prefix_sha, prefix_perturbed_sha)
    return {
        "causal_ok": bool(prefix_equal and ranking_equal and leaks_rejected and drift_ok),
        "prefix_invariant": prefix_equal,
        "future_leaks_rejected": leaks_rejected,
        "ranking_unchanged_by_future_leaks": ranking_equal,
        "drift_executable_zero_under_perturbation": drift_ok,
        "suffix_perturbed": not hmac.compare_digest(suffix_sha, suffix_perturbed_sha),
        "split_index": idx,
        "total_frames": len(frames),
        "prefix_sha256": prefix_sha,
        "prefix_sha256_perturbed": prefix_perturbed_sha,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Unified Opportunity Radar (offline, paper/shadow only)")
    parser.add_argument("--sample", action="store_true", help="print the deterministic sample radar as JSON")
    parser.add_argument("--prove-causality", action="store_true", help="run the prefix_sha256 causality proof")
    args = parser.parse_args(argv)
    out: dict[str, Any] = {}
    if args.sample or not args.prove_causality:
        out["radar"] = sample_unified_opportunity_radar()
    if args.prove_causality:
        out["causality"] = prove_radar_causality(sample_radar_frames())
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
