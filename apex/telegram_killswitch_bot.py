"""APEX Audit A9 Zero-Trust Phone / Telegram Kill-Switch & Desk Alert Bot (Pure Lane A).

Implements ``docs/APEX_MASTER_STRATEGY.md`` Section 3 (Head desk + phone control,
per-trade approval OFF by default with optional high-size tap TTL) and Section 14C F
(Audit A9 phone kill switch).

Hard Zero-Trust & Lane-A Invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
  - NEVER embeds bot tokens, private keys, or API secrets.
  - NEVER arms mainnet (explicitly refuses ``/arm`` and forbids touching ``ARMED`` paths).
  - NEVER places or cancels exchange orders; zero ``apex.live`` / wallet / signing imports.
  - Strict fail-closed authentication: requires an explicit non-zero integer ``owner_chat_id``
    (rejects wildcards, empty strings, ``None``, ``0``, ``bool``, non-owner chats with
    ``AUTH_DENIED`` and NEVER reveals internal state to unauthorized senders).
  - Durable anti-replay guard: persists monotonically increasing ``last_update_id`` atomically
    (only advanced on authenticated updates to prevent unauth DoS) and rejects stale messages
    older than ``max_message_age_s`` (default 120s) or future-dated beyond skew tolerance.
  - Risk reduction is NEVER blocked: ``/halt`` and ``/halt all`` atomically assert
    ``state/paper/GLOBAL_HALT`` and propagate per-bot & per-desk ``HALT`` files across all
    managed zero-capital bots and strategy desk directories without overwriting existing
    breaker HALTs.
  - Strict desk allowlist on ``/halt <desk_id>``: rejects path traversal (``../``), unknown
    IDs, symlinks escaping ``state/paper``, and any ``ARMED`` path.
  - Every log line, error string, status report, and reply is scrubbed of secrets, Telegram
    bot tokens, private keys, private RPC URLs, and raw ``0x`` addresses.
  - ``/status`` is read-only and fail-closed: besides the desk / bot HALT view (all 11 zero-capital bots,
    matching ``deploy/fleet_supervisor.mjs``) it adds compact summary lines for
    ``state/cross_desk_alpha_bridge.json``, ``state/live_funding_readiness.json`` and the four Wave 42-B
    frontier public recorders. Only allowlisted codes and small integers are copied out of those files
    (never a free-text field, symbol, address or path); a missing file reads ABSENT and a corrupt,
    wrong-schema, live-order-claiming or future-dated one reads INVALID.
  - Wave 59 surgical MEV sub-targets (``SURGICAL_MEV_TARGETS``): ``/halt mev_bot_felix`` (the v2.5 Felix keeper's
    ``mev_bot/felix_HALT``), ``/halt mev_bot_v3`` (v3 fast + v3 Felix keepers, ``mev_bot_v3/HALT``) and ``/halt mev_bot_atom``
    (RedStone Atom OEV solver, ``mev_bot_atom/HALT``) each stop one sleeve; ``/halt all`` writes them too, before
    GLOBAL_HALT. ``MANAGED_HALT_TARGETS`` stays the 10 desks + 11 fleet bots. ``/status`` adds one Stage 1 line: the three
    surgical HALT flags (read here, fail closed to UNKNOWN) and gas-floor / pre-send journal / signer-lock counts from
    ``apex.app.kill_status.stage1_runtime`` (small integers only; UNAVAILABLE when that module cannot load).

CLI:
  python -m apex.telegram_killswitch_bot --check-config --owner-chat-id <INT> [--root DIR]
  python -m apex.telegram_killswitch_bot --dry-run-sim
  python -m apex.telegram_killswitch_bot --run [--root DIR] [--owner-chat-id <INT>] [--interval-s 3]
      (long-running poller; token and chat id come from APEX_TELEGRAM_BOT_TOKEN / APEX_TELEGRAM_OWNER_CHAT_ID;
       writes state/paper/telegram_killswitch/heartbeat.json after every poll; exits 2 on a bad config)
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import importlib
import json
import math
import os
import re
import secrets
import signal
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

# ---------------------------------------------------------------------------
# Module-level lane, mode & safety boundaries
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.telegram_killswitch_bot.v1"

# Section 3 mandate: per-trade approval is OFF by default once a module has owner go
PER_TRADE_APPROVAL_DEFAULT: bool = False

HALT_MARKER: str = "APEX_TELEGRAM_KILLSWITCH_HALT"
FLEET_SUPERVISOR_GLOBAL_HALT_MARKER: str = "APEX_FLEET_GLOBAL_HALT"
HALT_SCOPE_DISCLAIMER: str = (
    "NOT halted: HL mainnet loop, hl_core_exec runners, bn_hl_pair carry executor. "
    "Use Control Center HALT/FLATTEN or state/mainnet/HALT."
)
# W66 (after #665): /halt all writes state/paper/GLOBAL_HALT, and the funded HL mainnet loop on this host reads that file as its own
# HALT (apex.live.mainnet.halt_in_place). Only the per-target /halt leaves mainnet untouched, so it keeps HALT_SCOPE_DISCLAIMER.
GLOBAL_HALT_SCOPE_NOTE: str = (
    "HL mainnet loop on this host: HELD by GLOBAL_HALT (opens nothing; FLATTEN, limits and stops still act). "
    "NOT halted: hl_core_exec testnet runners, bn_hl_pair carry executor. "
    "Lift: delete state/paper/GLOBAL_HALT on this host (Control Center Lift HALT clears only state/mainnet/HALT)."
)
BOT_TOKEN_ENV_VAR: str = "APEX_TELEGRAM_BOT_TOKEN"
OWNER_CHAT_ID_ENV_VAR: str = "APEX_TELEGRAM_OWNER_CHAT_ID"

DEFAULT_MAX_MESSAGE_AGE_S: int = 120
DEFAULT_MAX_FUTURE_SKEW_S: int = 30
DEFAULT_TAP_TTL_S: int = 60
MAX_TAP_TTL_S: int = 300
DEFAULT_HIGH_SIZE_TAP_THRESHOLD_USD: Decimal = Decimal("10000")
# W62 H-1: Telegram update_ids are per bot token, and after a week with no updates the next id is chosen at random. A durable
# watermark (anti-replay or getUpdates offset) is therefore trusted only when it carries THIS bot's id and is younger than this;
# otherwise it is reset. Safe: Telegram keeps an update at most 24 h and never redelivers one confirmed by an earlier getUpdates,
# and every non-/halt command is also refused once older than max_message_age_s (<= 1 h).
WATERMARK_MAX_AGE_S: int = 6 * 86_400
_BOT_ID_RE = re.compile(r"^\s*([0-9]{1,20}):")
_MAX_HTTP_BYTES: int = 1_048_576
_MAX_JSON_BYTES: int = 4_194_304

# /status context lines (Wave 44-B): a snapshot older than this reads STALE. Display only: it never gates a HALT.
STATE_FRESH_MAX_AGE_S: int = 6 * 3_600
_STATE_FUTURE_SKEW_S: int = 300
_MAX_EPOCH_MS: int = 10**13
DEFAULT_POLL_INTERVAL_S: float = 3.0
MAX_POLL_INTERVAL_S: float = 60.0
_MAX_BACKOFF_S: float = 60.0

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO = Decimal("0")
_Q2 = Decimal("0.01")

# ---------------------------------------------------------------------------
# Strict allowlist: 10 APEX Desks (Section 9) + 11 Managed Zero-Capital Bots
# (exactly the FLEET table of deploy/fleet_supervisor.mjs; Wave 44-B added meme_jito_bot, which
# the first 10-bot list omitted, so a phone `/halt all` never wrote its HALT file)
# ---------------------------------------------------------------------------
APEX_DESKS: tuple[str, ...] = (
    "trend",
    "carry",
    "fade",
    "meme",
    "liq_oracle",
    "rate",
    "ground_truth",
    "session",
    "prediction",
    "flow",
)

ZERO_CAP_BOTS: tuple[str, ...] = (
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
    "meme_jito_bot",
)

# Relative paths strictly inside `<root>/state/paper`
MANAGED_HALT_TARGETS: Mapping[str, str] = {
    **{desk: f"desks/{desk}/HALT" for desk in APEX_DESKS},
    **{bot: f"{bot}/HALT" for bot in ZERO_CAP_BOTS},
}

# Wave 59 surgical MEV sub-targets: each stops ONE sleeve of the HyperEVM MEV family (paths verified against the Wave 58
# sources). Kept apart from MANAGED_HALT_TARGETS (pinned at 10 desks + 11 fleet bots, the supervisor's FLEET table) but merged
# into HALT_TARGET_LOOKUP, so `/halt <id>` accepts them and `/halt all` writes them too, before GLOBAL_HALT.
SURGICAL_MEV_TARGETS: Mapping[str, str] = MappingProxyType({
    "mev_bot_felix": "mev_bot/felix_HALT",  # mev_bot/felix_cdp_keeper.mjs: the v2.5 Felix keeper's own trip file
    "mev_bot_v3": "mev_bot_v3/HALT",        # mev_bot/v3/v3_fast_keeper.mjs + v3_felix_ws_keeper.mjs state dir
    "mev_bot_atom": "mev_bot_atom/HALT",    # mev_bot/v3/atom_oev_solver.mjs (RedStone Atom OEV)
})
HALT_TARGET_LOOKUP: Mapping[str, str] = MappingProxyType({**MANAGED_HALT_TARGETS, **SURGICAL_MEV_TARGETS})
# /status Stage 1 line: short tag -> surgical target
_STAGE1_STATUS_TAGS: tuple[tuple[str, str], ...] = (("v3", "mev_bot_v3"), ("felix", "mev_bot_felix"), ("atom", "mev_bot_atom"))
_KILL_STATUS_MODULE: str = "apex.app.kill_status"

_BOT_STATUS_FILES: Mapping[str, str] = {
    bot: ("fee_advisory.json" if bot == "pga_gas_optimizer" else "keeper_status.json")
    for bot in ZERO_CAP_BOTS
}

# The four Wave 42-B frontier public recorders (apex/live_public_recorders_frontier.py): state/<file>.json,
# schema "apex.<file>.v1", stamped with recorded_at_ms. The short tag is what /status prints.
_FRONTIER_RECORDERS: tuple[tuple[str, str], ...] = (
    ("deribit_options_live", "deribit"),
    ("defi_yields_pendle_live", "pendle"),
    ("prediction_weather_calibration", "weather"),
    ("stable_depeg_kimchi_live", "depeg"),
)

_STATE_FILE_RE = re.compile(r"[a-z0-9_]{1,64}\.json")
_SAFE_CODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,39}")
_DESK_ID_RE = re.compile(r"^[a-z0-9_]{1,48}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_CMD_TOKEN_RE = re.compile(r"^(/[a-z0-9_]+)(?:@[A-Za-z0-9_]{3,64})?$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Scrubbing & redaction (secrets, bot tokens, private keys, 0x addresses, URLs)
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?)://[^\s<>"'\x60\\]+""", re.IGNORECASE)
_TG_URL_TOKEN_RE = re.compile(r"/bot[0-9]{6,14}:[A-Za-z0-9_-]{16,80}/")
_TG_TOKEN_RE = re.compile(r"\b[0-9]{6,14}:[A-Za-z0-9_-]{20,80}\b")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,24}PRIVATE" + r"\s+KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,24}PRIVATE\s+KEY-----|$)")
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_ADDR40_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b")
_GH_PAT_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_KV_SECRET_RE = re.compile(
    r"""(?i)(\b[A-Za-z0-9_]*(?:private[_-]?key|api[_-]?key|secret|token|password|passphrase|mnemonic|authorization)[A-Za-z0-9_]*\s*[:=]\s*)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;&"']+)"""
)
_PROVIDER_DOMAINS: tuple[str, ...] = (
    "quiknode.pro",
    "quicknode.com",
    "alchemy.com",
    "alchemyapi.io",
    "infura.io",
    "helius-rpc.com",
    "helius.xyz",
    "blastapi.io",
    "ankr.com",
    "nodereal.io",
    "p2pify.com",
)


def _redact_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        if not host or not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
            return "[REDACTED_URL]"
        for domain in _PROVIDER_DOMAINS:
            if host == domain or host.endswith("." + domain):
                host = domain
                break
        if ":" in host:
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port is not None else ""
        has_tail = bool((parts.path and parts.path != "/") or parts.query or parts.fragment or parts.username)
        return f"{parts.scheme.lower()}://{host}{port}" + ("/***" if has_tail else "")
    except ValueError:
        return "[REDACTED_URL]"


def scrub_sensitive_text(text: Any, *, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub secrets, Telegram tokens, 0x addresses, hex64 keys, and private URLs. Never throws."""
    try:
        s = "" if text is None else str(text)
        for sec in extra_secrets:
            if isinstance(sec, str) and len(sec) >= 6:
                s = s.replace(sec, "[REDACTED_SECRET]")
        s = _PEM_RE.sub("[REDACTED_PEM]", s)
        s = _TG_URL_TOKEN_RE.sub("/bot[REDACTED_TG_TOKEN]/", s)
        s = _URL_RE.sub(_redact_url_match, s)
        s = _TG_TOKEN_RE.sub("[REDACTED_TG_TOKEN]", s)
        s = _HEX64_RE.sub("[REDACTED_HEX64]", s)
        s = _ADDR40_RE.sub("0x[REDACTED_ADDR]", s)
        s = _BEARER_RE.sub("Bearer [REDACTED]", s)
        s = _SK_TOKEN_RE.sub("[REDACTED_KEY]", s)
        s = _GH_PAT_RE.sub("[REDACTED_KEY]", s)
        s = _AWS_KEY_RE.sub("[REDACTED_KEY]", s)
        s = _KV_SECRET_RE.sub(r"\1[REDACTED]", s)
        return s
    except Exception:
        return "[UNPRINTABLE]"


# ---------------------------------------------------------------------------
# Exceptions & Configuration
# ---------------------------------------------------------------------------
class KillSwitchError(ValueError):
    """Fail-closed kill-switch error carrying a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = scrub_sensitive_text(message)
        super().__init__(f"[{code}] {self.message}")


class KillSwitchConfigError(KillSwitchError):
    """Raised fail-closed on invalid/unsafe kill-switch configuration."""


def _validate_owner_chat_id(value: Any) -> int:
    """Strictly require a non-zero integer chat ID (forbids wildcard, empty, bool, str, 0)."""
    if type(value) is not int or value == 0:
        raise KillSwitchConfigError(
            "INVALID_OWNER_CHAT_ID",
            "owner_chat_id must be a non-zero integer (wildcards, empty strings, None, 0, bools rejected)",
        )
    return value


def _validate_positive_int(value: Any, field: str, *, maximum: int | None = None) -> int:
    if type(value) is not int or value <= 0:
        raise KillSwitchConfigError("INVALID_CONFIG_INT", f"{field} must be a positive integer")
    if maximum is not None and value > maximum:
        raise KillSwitchConfigError("INVALID_CONFIG_INT", f"{field} must be <= {maximum}")
    return value


def _validate_decimal_nonneg(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise KillSwitchConfigError("INVALID_DECIMAL", f"{field} must be a finite Decimal/int/str")
    try:
        num = Decimal(value.strip() if isinstance(value, str) else value)
    except (InvalidOperation, ValueError) as exc:
        raise KillSwitchConfigError("INVALID_DECIMAL", f"{field} is malformed") from exc
    if not num.is_finite() or num < _ZERO:
        raise KillSwitchConfigError("INVALID_DECIMAL", f"{field} must be finite and >= 0")
    return num


@dataclass(frozen=True)
class KillSwitchConfig:
    root: Path
    owner_chat_id: int
    owner_user_id: int | None = None
    max_message_age_s: int = DEFAULT_MAX_MESSAGE_AGE_S
    max_future_skew_s: int = DEFAULT_MAX_FUTURE_SKEW_S
    tap_ttl_s: int = DEFAULT_TAP_TTL_S
    per_trade_approval_enabled: bool = PER_TRADE_APPROVAL_DEFAULT
    high_size_tap_threshold_usd: Decimal = DEFAULT_HIGH_SIZE_TAP_THRESHOLD_USD
    bot_token: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.root, Path):
            object.__setattr__(self, "root", Path(self.root))
        _validate_owner_chat_id(self.owner_chat_id)
        if self.owner_user_id is not None:
            _validate_positive_int(self.owner_user_id, "owner_user_id")
        _validate_positive_int(self.max_message_age_s, "max_message_age_s", maximum=3_600)
        _validate_positive_int(self.max_future_skew_s, "max_future_skew_s", maximum=300)
        _validate_positive_int(self.tap_ttl_s, "tap_ttl_s", maximum=MAX_TAP_TTL_S)
        if type(self.per_trade_approval_enabled) is not bool:
            raise KillSwitchConfigError("INVALID_CONFIG_BOOL", "per_trade_approval_enabled must be bool")
        thresh = _validate_decimal_nonneg(self.high_size_tap_threshold_usd, "high_size_tap_threshold_usd")
        object.__setattr__(self, "high_size_tap_threshold_usd", thresh)
        if self.bot_token is not None and (not isinstance(self.bot_token, str) or not self.bot_token.strip()):
            raise KillSwitchConfigError("INVALID_BOT_TOKEN", "bot_token must be None or a non-empty string")

    def sanitized_summary(self) -> dict[str, Any]:
        """Safe diagnostic config snapshot — NEVER emits bot tokens or secrets."""
        return {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "owner_chat_id_configured": True,
            "owner_user_id_configured": self.owner_user_id is not None,
            "bot_token_configured": bool(self.bot_token),
            "max_message_age_s": self.max_message_age_s,
            "max_future_skew_s": self.max_future_skew_s,
            "tap_ttl_s": self.tap_ttl_s,
            "per_trade_approval_enabled": self.per_trade_approval_enabled,
            "high_size_tap_threshold_usd": str(self.high_size_tap_threshold_usd),
            "managed_desk_count": len(APEX_DESKS),
            "managed_bot_count": len(ZERO_CAP_BOTS),
            "surgical_mev_target_count": len(SURGICAL_MEV_TARGETS),
        }


# ---------------------------------------------------------------------------
# Filesystem Containment & Atomic I/O
# ---------------------------------------------------------------------------
def _paper_root(root: Path) -> Path:
    return root.resolve() / "state" / "paper"


def _assert_no_symlink_escape(root: Path, base: Path, target: Path) -> None:
    """Verify target stays strictly inside base and no path segment under root is a symlink."""
    root_res = root.resolve()
    for anc in (root_res / "state", root_res / "state" / "paper"):
        if anc.is_symlink():
            raise KillSwitchError("SYMLINK_FORBIDDEN", f"Refusing symlink directory: {anc.name}")
    base_res = base.resolve()
    rel = target.relative_to(base)
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise KillSwitchError("SYMLINK_FORBIDDEN", f"Refusing symlink path component: {part}")
    resolved = target.resolve()
    try:
        resolved.relative_to(base_res)
    except ValueError as exc:
        raise KillSwitchError("PATH_TRAVERSAL_BLOCKED", "Resolved path escapes state/paper root") from exc


def _safe_paper_path(root: Path, rel_posix: str) -> Path:
    """Resolve a strictly contained path under `<root>/state/paper` (forbids ARMED & traversal)."""
    if not isinstance(rel_posix, str) or not rel_posix or "\x00" in rel_posix or "\\" in rel_posix:
        raise KillSwitchError("INVALID_PATH", "Malformed relative state path")
    parts = [p for p in rel_posix.split("/") if p != ""]
    if rel_posix.startswith("/") or not parts or any(p in {".", ".."} for p in parts):
        raise KillSwitchError("PATH_TRAVERSAL_BLOCKED", "Path traversal component rejected")
    if any(p.upper() == "ARMED" for p in parts):
        raise KillSwitchError("FORBIDDEN_ARMED_PATH", "Kill-switch bot NEVER touches ARMED files")
    base = _paper_root(root)
    target = base.joinpath(*parts)
    _assert_no_symlink_escape(root, base, target)
    return target


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write JSON atomically (unique temp file in same dir -> fsync -> os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd: int | None = None
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, raw)
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(str(tmp), str(path))
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _bot_id_of(token: Any) -> int | None:
    """The numeric bot id that prefixes a Telegram bot token (``<id>:<secret>``); None when unknown. Never the secret part."""
    m = _BOT_ID_RE.match(token) if isinstance(token, str) else None
    return int(m.group(1)) if m else None


def _watermark_reset_reason(doc: Mapping[str, Any], bot_id: int | None, now_s: int) -> str | None:
    """None when a durable update_id watermark may be trusted, else why it must be reset (W62 H-1): written under another bot token
    (or before bot ids were recorded), undated, or older than WATERMARK_MAX_AGE_S."""
    stored = doc.get("bot_id")
    if stored is not None and type(stored) is not int:
        return "BOT_ID_MALFORMED"
    if stored != bot_id:
        return "BOT_ID_CHANGED"
    at = doc.get("updated_at_s")
    if type(at) is not int:
        return "WATERMARK_UNDATED"
    if now_s - at > WATERMARK_MAX_AGE_S:
        return "WATERMARK_EXPIRED"
    return None


def _create_empty_flag(path: Path) -> bool:
    """W62 H-2 disk-full fallback for a HALT flag: every loop only tests that the file exists, and an empty file needs a directory
    entry but no data block, so O_CREAT|O_EXCL still lands when the payload write fails with ENOSPC. Never follows or replaces a
    symlink, never truncates an existing file. True only when ``path`` is a regular file afterwards."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    except OSError:
        return False
    return path.is_file() and not path.is_symlink()


def _write_flag_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Write a HALT flag with its JSON payload; when that fails (disk full) create it empty instead. Raises the original error only
    when the flag still does not exist, so a halt is never reported that did not happen."""
    try:
        _atomic_write_json(path, payload)
    except OSError:
        if not _create_empty_flag(path):
            raise


def _is_fleet_global_halt_mirror(path: Path) -> bool:
    """True when `path` is a fleet-supervisor GLOBAL_HALT mirror marker that Telegram may atomically upgrade."""
    try:
        with path.open("rb") as fh:
            head = fh.read(256).decode("utf-8", errors="replace")
        first_line = head.splitlines()[0] if head else ""
        return first_line.startswith(FLEET_SUPERVISOR_GLOBAL_HALT_MARKER)
    except OSError:
        return False


def _write_halt_preserve_existing(path: Path, payload: Mapping[str, Any]) -> str:
    """Create HALT atomically if absent, upgrade fleet mirror markers, and preserve existing breaker/owner HALTs. On a write error
    (disk full) the HALT is created empty instead (W62 H-2); the error is raised only when no HALT exists afterwards."""
    existed = path.is_file() and not path.is_symlink()
    try:
        return _write_halt_preserve_existing_full(path, payload)
    except OSError:
        if not _create_empty_flag(path):
            raise
        return "ALREADY_HALTED" if existed else "WROTE"


def _write_halt_preserve_existing_full(path: Path, payload: Mapping[str, Any]) -> str:
    if path.is_symlink():
        raise KillSwitchError("SYMLINK_FORBIDDEN", "Refusing symlink HALT target")
    if path.is_file():
        if _is_fleet_global_halt_mirror(path):
            _atomic_write_json(path, payload)
            return "WROTE"
        return "ALREADY_HALTED"
    if os.path.lexists(path):
        raise KillSwitchError("NON_REGULAR_HALT_PATH", f"Non-regular path blocks HALT target: {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd: int | None = None
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, raw)
        os.fsync(fd)
        os.close(fd)
        fd = None
        try:
            os.link(str(tmp), str(path))
            return "WROTE"
        except FileExistsError:
            if path.is_symlink():
                raise KillSwitchError("SYMLINK_FORBIDDEN", "Refusing symlink HALT target") from None
            if not path.is_file():
                raise KillSwitchError("NON_REGULAR_HALT_PATH", f"Non-regular path blocks HALT target: {path.name}") from None
            if _is_fleet_global_halt_mirror(path):
                _atomic_write_json(path, payload)
                return "WROTE"
            return "ALREADY_HALTED"
        except OSError:
            # Filesystem without hardlink support: fallback to exclusive create
            try:
                fd2 = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(fd2, raw)
                    os.fsync(fd2)
                finally:
                    os.close(fd2)
                return "WROTE"
            except FileExistsError:
                if path.is_symlink():
                    raise KillSwitchError("SYMLINK_FORBIDDEN", "Refusing symlink HALT target") from None
                if not path.is_file():
                    raise KillSwitchError("NON_REGULAR_HALT_PATH", f"Non-regular path blocks HALT target: {path.name}") from None
                if _is_fleet_global_halt_mirror(path):
                    _atomic_write_json(path, payload)
                    return "WROTE"
                return "ALREADY_HALTED"
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _reject_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("Duplicate JSON key")
        out[k] = v
    return out


def _reject_nonfinite(_val: str) -> Any:
    raise ValueError("Non-finite JSON constant")


def _read_regular_json(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("Symlink JSON rejected")
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Non-regular JSON file")
    with path.open("rb") as fh:
        raw = fh.read(_MAX_JSON_BYTES + 1)
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError("Oversized JSON file")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_dup_keys, parse_constant=_reject_nonfinite)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    return obj


def _utc_iso(ts_s: int) -> str:
    return datetime.fromtimestamp(ts_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_state_file(root: Path, filename: str) -> Path:
    """`<root>/state/<filename>` for a READ-ONLY status view: a flat lowercase json name, never a symlinked state dir."""
    if not isinstance(filename, str) or not _STATE_FILE_RE.fullmatch(filename):
        raise KillSwitchError("INVALID_PATH", "Malformed state file name")
    state = root.resolve() / "state"
    if state.is_symlink():
        raise KillSwitchError("SYMLINK_FORBIDDEN", "Refusing symlink state directory")
    return state / filename


def _clean_code(value: Any, *, default: str = "UNKNOWN") -> str:
    """Allowlisted short code (letters, digits, `_.:-`); anything else, and any 0x-prefixed value, reads as `default`."""
    if type(value) is int and 0 <= value <= 9:
        return str(value)
    if not isinstance(value, str):
        return default
    cand = value.strip()
    if not _SAFE_CODE_RE.fullmatch(cand) or cand.lower().startswith("0x"):
        return default
    return cand.upper()


def _small_int(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


def _fmt_age_min(age_min: int | None) -> str:
    if age_min is None:
        return "?"
    return f"{age_min}m" if age_min < 60 else f"{age_min // 60}h"


# ---------------------------------------------------------------------------
# Injectable Telegram Transport (Default HTTPS + Offline Injectable)
# ---------------------------------------------------------------------------
TransportFn = Callable[[str, Mapping[str, Any], float], Mapping[str, Any]]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> Any:
        return None


def make_telegram_https_transport(bot_token: str) -> TransportFn:
    """Create a strict HTTPS-only Telegram Bot API transport (no redirects, scrubbed errors)."""
    if not isinstance(bot_token, str) or not bot_token.strip():
        raise KillSwitchConfigError("MISSING_BOT_TOKEN", "Telegram bot token is required for HTTPS transport")
    tok = bot_token.strip()

    def _call(method: str, payload: Mapping[str, Any], timeout_s: float = 10.0) -> Mapping[str, Any]:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,48}", method):
            raise KillSwitchError("INVALID_API_METHOD", f"Invalid Telegram method: {method!r}")
        if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise KillSwitchError("INVALID_TIMEOUT", "timeout_s must be finite and positive")
        url = f"https://api.telegram.org/bot{tok}/{method}"
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                raw = resp.read(_MAX_HTTP_BYTES + 1)
        except (URLError, OSError, TimeoutError) as exc:
            raise KillSwitchError(
                "TELEGRAM_TRANSPORT_ERROR",
                scrub_sensitive_text(f"Telegram API {method} failed: {exc}", extra_secrets=(tok,)),
            ) from None
        if len(raw) > _MAX_HTTP_BYTES:
            raise KillSwitchError("TELEGRAM_OVERSIZED_RESPONSE", "Telegram response exceeded 1 MiB limit")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_dup_keys, parse_constant=_reject_nonfinite)
        except Exception:
            raise KillSwitchError("TELEGRAM_INVALID_JSON", "Telegram returned malformed JSON") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            desc = scrub_sensitive_text(data.get("description", "unknown error") if isinstance(data, dict) else "invalid", extra_secrets=(tok,))
            raise KillSwitchError("TELEGRAM_API_ERROR", f"Telegram API {method} rejected: {desc}")
        return data

    return _call


# ---------------------------------------------------------------------------
# Command Result & Tap Request Models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CommandResult:
    ok: bool
    code: str
    authorized: bool
    command: str | None
    update_id: int | None
    reply_text: str | None
    halted_paths: tuple[str, ...] = ()
    details: Mapping[str, Any] = ()  # type: ignore[assignment]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "authorized": self.authorized,
            "command": self.command,
            "update_id": self.update_id,
            "reply_text": self.reply_text,
            "halted_paths": list(self.halted_paths),
            "details": dict(self.details) if isinstance(self.details, Mapping) else {},
        }


# ---------------------------------------------------------------------------
# Zero-Trust Telegram Kill-Switch Bot
# ---------------------------------------------------------------------------
class TelegramKillSwitchBot:
    """Audit A9 zero-trust owner-only Telegram kill-switch, status, and high-size tap bot."""

    def __init__(
        self,
        config: KillSwitchConfig,
        *,
        transport: TransportFn | None = None,
    ) -> None:
        if not isinstance(config, KillSwitchConfig):
            raise KillSwitchConfigError("INVALID_CONFIG", "Expected KillSwitchConfig instance")
        self.config = config
        self._transport = transport
        self._extra_secrets: tuple[str, ...] = (config.bot_token,) if config.bot_token else ()
        self._replay_path = _safe_paper_path(config.root, "telegram_killswitch/replay_state.json")
        self._poll_offset_path = _safe_paper_path(config.root, "telegram_killswitch/poll_offset.json")
        self._tap_path = _safe_paper_path(config.root, "telegram_killswitch/tap_requests.json")
        self._audit_path = _safe_paper_path(config.root, "telegram_killswitch/audit.jsonl")
        self._global_halt_path = _safe_paper_path(config.root, "GLOBAL_HALT")
        self._heartbeat_path = _safe_paper_path(config.root, "telegram_killswitch/heartbeat.json")
        self._bot_id: int | None = _bot_id_of(config.bot_token or os.environ.get(BOT_TOKEN_ENV_VAR))
        self._poll_offset: int = 0                      # in-process getUpdates offset; durable copy read per poll (W62 H-1)
        self._poll_offset_at_s: int | None = None

    def _scrub(self, text: Any) -> str:
        return scrub_sensitive_text(text, extra_secrets=self._extra_secrets)

    def _append_audit(self, event: Mapping[str, Any]) -> None:
        """Append a scrubbed JSONL audit record (best-effort; never blocks HALT)."""
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            clean = {str(k): self._scrub(v) if isinstance(v, str) else v for k, v in event.items()}
            line = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    # --- durable anti-replay state ---
    def _load_last_update_id(self, now_s: int) -> tuple[int, bool]:
        """Return (last_update_id, state_healthy). Missing file initializes cleanly to (-1, True). A watermark written under another
        bot token, or older than WATERMARK_MAX_AGE_S, is reset to (-1, True) and audited (W62 H-1)."""
        if not self._replay_path.exists():
            return -1, True
        try:
            data = _read_regular_json(self._replay_path)
            val = data.get("last_update_id")
            if type(val) is not int or val < -1:
                return -1, False
        except Exception:
            return -1, False
        reason = _watermark_reset_reason(data, self._bot_id, now_s)
        if reason is not None:
            if val >= 0:
                self._append_audit({"at": _utc_iso(now_s), "code": "REPLAY_WATERMARK_RESET", "reason": reason, "last_update_id": val})
            return -1, True
        return val, True

    def _save_last_update_id(self, update_id: int, now_s: int) -> None:
        _atomic_write_json(
            self._replay_path,
            {
                "schema": "apex.telegram_killswitch.replay.v1",
                "last_update_id": update_id,
                "bot_id": self._bot_id,
                "updated_at_s": now_s,
                "updated_at_utc": _utc_iso(now_s),
            },
        )

    def _load_poll_offset(self, now_s: int) -> int:
        """Read durable getUpdates poll offset (separate from authenticated anti-replay watermark). 0 unless it was written by this
        bot token within WATERMARK_MAX_AGE_S: a foreign or stale offset would confirm (drop) this bot's pending /halt (W62 H-1)."""
        if not self._poll_offset_path.exists():
            return 0
        try:
            data = _read_regular_json(self._poll_offset_path)
            val = data.get("next_offset")
            if type(val) is not int or val < 0 or _watermark_reset_reason(data, self._bot_id, now_s) is not None:
                return 0
            return val
        except Exception:
            return 0

    def _save_poll_offset(self, next_offset: int, now_s: int) -> None:
        try:
            _atomic_write_json(
                self._poll_offset_path,
                {
                    "schema": "apex.telegram_killswitch.poll_offset.v1",
                    "next_offset": next_offset,
                    "bot_id": self._bot_id,
                    "updated_at_s": now_s,
                    "updated_at_utc": _utc_iso(now_s),
                },
            )
        except OSError:
            pass

    # --- tap approval store (high-size optional tap, TTL fail-closed) ---
    def _load_taps(self) -> dict[str, dict[str, Any]]:
        if not self._tap_path.exists():
            return {}
        data = _read_regular_json(self._tap_path)
        reqs = data.get("requests")
        if not isinstance(reqs, dict):
            raise KillSwitchError("TAP_STORE_CORRUPT", "Tap request store is malformed")
        return reqs

    def _save_taps(self, reqs: Mapping[str, Any], now_s: int) -> None:
        _atomic_write_json(
            self._tap_path,
            {
                "schema": "apex.telegram_killswitch.taps.v1",
                "updated_at_utc": _utc_iso(now_s),
                "requests": dict(reqs),
            },
        )

    def register_tap_request(
        self,
        *,
        request_id: str,
        desk_id: str,
        notional_usd: Decimal | int | str,
        summary: str,
        created_at_s: int,
        ttl_s: int | None = None,
    ) -> dict[str, Any]:
        """Register an optional high-size tap request with strict TTL (default 60s)."""
        if not isinstance(request_id, str) or not _REQUEST_ID_RE.fullmatch(request_id):
            raise KillSwitchError("INVALID_REQUEST_ID", "request_id must match [A-Za-z0-9_-]{4,64}")
        if not isinstance(desk_id, str) or desk_id not in MANAGED_HALT_TARGETS:
            raise KillSwitchError("INVALID_DESK_ID", f"Unknown or disallowed desk_id: {desk_id!r}")
        amt = _validate_decimal_nonneg(notional_usd, "notional_usd")
        if amt <= _ZERO:
            raise KillSwitchError("INVALID_NOTIONAL", "notional_usd must be > 0")
        created = _validate_positive_int(created_at_s, "created_at_s")
        eff_ttl = self.config.tap_ttl_s if ttl_s is None else _validate_positive_int(ttl_s, "ttl_s", maximum=MAX_TAP_TTL_S)

        reqs = self._load_taps()
        if request_id in reqs:
            raise KillSwitchError("DUPLICATE_REQUEST_ID", f"Tap request already exists: {request_id}")

        record = {
            "request_id": request_id,
            "desk_id": desk_id,
            "notional_usd": str(amt.quantize(_Q2, rounding=ROUND_HALF_EVEN)),
            "summary": self._scrub(summary)[:200],
            "created_at_s": created,
            "expires_at_s": created + eff_ttl,
            "ttl_s": eff_ttl,
            "status": "PENDING",
            "decided_at_s": None,
        }
        reqs[request_id] = record
        self._save_taps(reqs, created)
        return record

    # --- strict fail-closed auth ---
    def _verify_owner(self, message: Mapping[str, Any]) -> bool:
        chat = message.get("chat")
        if not isinstance(chat, Mapping):
            return False
        chat_id = chat.get("id")
        if type(chat_id) is not int or chat_id == 0:
            return False
        if not hmac.compare_digest(str(chat_id), str(self.config.owner_chat_id)):
            return False
        if self.config.owner_user_id is not None:
            sender = message.get("from")
            if not isinstance(sender, Mapping):
                return False
            uid = sender.get("id")
            if type(uid) is not int or not hmac.compare_digest(str(uid), str(self.config.owner_user_id)):
                return False
        return True

    # --- command handlers ---
    def _halt_payload(self, *, scope: str, update_id: int, now_s: int) -> dict[str, Any]:
        return {
            "marker": HALT_MARKER,
            "schema": "apex.halt.v1",
            "source": "telegram_killswitch_bot",
            "scope": scope,
            "triggered_at_utc": _utc_iso(now_s),
            "triggered_at_s": now_s,
            "update_id": update_id,
        }

    def _exec_halt_all(self, *, update_id: int, now_s: int, age_s: int | None = None) -> CommandResult:
        """Atomically propagate per-bot/per-desk HALTs BEFORE GLOBAL_HALT (never blocked)."""
        halted: list[str] = []
        wrote_count = 0
        preserved_count = 0
        desks_halted_ok = 0
        bots_halted_ok = 0
        surgical_halted_ok = 0
        desk_set = frozenset(APEX_DESKS)
        bot_set = frozenset(ZERO_CAP_BOTS)
        surgical_set = frozenset(SURGICAL_MEV_TARGETS)
        failed_targets: list[str] = []
        errors: list[str] = []

        # Write per-target HALTs (desks, fleet bots, then the surgical MEV sleeves) BEFORE GLOBAL_HALT so fleet_supervisor
        # cannot race to write mirror markers ahead of Telegram's durable per-bot HALT payloads.
        for target_id, rel in HALT_TARGET_LOOKUP.items():
            try:
                p = _safe_paper_path(self.config.root, rel)
                outcome = _write_halt_preserve_existing(
                    p,
                    self._halt_payload(scope=f"PROPAGATED:{target_id}", update_id=update_id, now_s=now_s),
                )
                if outcome in {"WROTE", "ALREADY_HALTED"}:
                    halted.append(f"state/paper/{rel}")
                    if target_id in desk_set:
                        desks_halted_ok += 1
                    elif target_id in bot_set:
                        bots_halted_ok += 1
                    elif target_id in surgical_set:
                        surgical_halted_ok += 1
                    if outcome == "WROTE":
                        wrote_count += 1
                    else:
                        preserved_count += 1
                else:
                    failed_targets.append(target_id)
                    errors.append(f"{target_id}:unexpected_outcome:{outcome}")
            except Exception as exc:
                failed_targets.append(target_id)
                errors.append(f"{target_id}:{self._scrub(exc)}")

        global_payload = self._halt_payload(scope="GLOBAL_ALL", update_id=update_id, now_s=now_s)
        _write_flag_json(self._global_halt_path, global_payload)   # W62 H-2: created empty if the disk is full
        halted.insert(0, "state/paper/GLOBAL_HALT")
        wrote_count += 1

        partial = bool(failed_targets)
        header = (
            f"APEX GLOBAL HALT PARTIAL ({_utc_iso(now_s)})"
            if partial
            else f"APEX GLOBAL HALT ACTIVE ({_utc_iso(now_s)})"
        )
        lines = [
            header,
            "- GLOBAL_HALT: WRITTEN",
            f"- Desks halted: {desks_halted_ok}/{len(APEX_DESKS)}",
            f"- Zero-cap bots halted: {bots_halted_ok}/{len(ZERO_CAP_BOTS)}",
            f"- Surgical MEV sleeves halted: {surgical_halted_ok}/{len(SURGICAL_MEV_TARGETS)}",
            f"- Files newly written: {wrote_count}, existing preserved: {preserved_count}",
        ]
        if age_s is not None:
            lines.append(f"- Message age: {age_s}s")
        for tid in failed_targets:
            lines.append(f"- FAILED: {tid}")
        lines.append(f"- {GLOBAL_HALT_SCOPE_NOTE}")
        reply = self._scrub("\n".join(lines))
        return CommandResult(
            ok=not partial,
            code="GLOBAL_HALT_PARTIAL" if partial else "GLOBAL_HALT_WRITTEN",
            authorized=True,
            command="/halt all",
            update_id=update_id,
            reply_text=reply,
            halted_paths=tuple(halted),
            details={
                "global_halt_active": True,
                "desks_halted": desks_halted_ok,
                "desks_total": len(APEX_DESKS),
                "bots_halted": bots_halted_ok,
                "bots_total": len(ZERO_CAP_BOTS),
                "surgical_halted": surgical_halted_ok,
                "surgical_total": len(SURGICAL_MEV_TARGETS),
                "wrote_count": wrote_count,
                "preserved_count": preserved_count,
                "failed_targets": list(failed_targets),
                "error_count": len(errors),
                **({"age_s": age_s} if age_s is not None else {}),
            },
        )

    def _exec_halt_target(self, target_raw: str, *, update_id: int, now_s: int, age_s: int | None = None) -> CommandResult:
        """Atomically halt ONE strictly allowlisted desk, zero-cap bot or surgical MEV sleeve without overwriting breaker HALTs."""
        candidate = target_raw.strip().lower()
        if (
            not candidate
            or "/" in candidate
            or "\\" in candidate
            or ".." in candidate
            or "\x00" in candidate
            or not _DESK_ID_RE.fullmatch(candidate)
            or candidate not in HALT_TARGET_LOOKUP
        ):
            return CommandResult(
                ok=False,
                code="INVALID_DESK_ID",
                authorized=True,
                command="/halt",
                update_id=update_id,
                reply_text=self._scrub(
                    f"HALT REJECTED: unknown or invalid desk/bot id. Use /halt all or one of: {', '.join(APEX_DESKS)}."
                ),
            )

        rel = HALT_TARGET_LOOKUP[candidate]
        p = _safe_paper_path(self.config.root, rel)
        outcome = _write_halt_preserve_existing(
            p,
            self._halt_payload(scope=f"TARGET:{candidate}", update_id=update_id, now_s=now_s),
        )
        already = outcome == "ALREADY_HALTED"
        lines = [
            f"APEX TARGET HALT ACTIVE ({_utc_iso(now_s)})",
            f"- Target: {candidate}",
            "- Status: ALREADY HALTED (existing HALT preserved)" if already else "- Status: HALTED",
        ]
        if age_s is not None:
            lines.append(f"- Message age: {age_s}s")
        lines.append(f"- {HALT_SCOPE_DISCLAIMER}")
        reply = self._scrub("\n".join(lines))
        return CommandResult(
            ok=True,
            code="DESK_HALT_ALREADY_PRESENT" if already else "DESK_HALT_WRITTEN",
            authorized=True,
            command=f"/halt {candidate}",
            update_id=update_id,
            reply_text=reply,
            halted_paths=(f"state/paper/{rel}",),
            details={
                "target": candidate,
                "halted": True,
                "existing_preserved": already,
                **({"age_s": age_s} if age_s is not None else {}),
            },
        )

    def _read_optional_decimal(self, obj: Mapping[str, Any], *keys: str) -> Decimal | None:
        for k in keys:
            val = obj.get(k)
            if val is None or isinstance(val, bool):
                continue
            try:
                num = Decimal(str(val))
                if num.is_finite():
                    return num
            except (InvalidOperation, ValueError):
                continue
        return None

    # --- read-only context lines for /status (Wave 44-B) ---
    def _read_state_snapshot(
        self, filename: str, schema: str, ts_key: str, *, now_s: int
    ) -> tuple[str, int | None, Mapping[str, Any] | None]:
        """Read ONE file under `<root>/state` without ever writing. Never raises.

        Returns (state, age_min, doc) with state in OK | STALE | ABSENT | INVALID. The doc is returned only for
        OK / STALE. INVALID means unreadable, duplicate-keyed, wrong schema, claiming it can place live orders,
        not paper/shadow, missing or future-dated timestamp: the line fails closed and shows nothing from the file.
        """
        try:
            path = _safe_state_file(self.config.root, filename)
            if not os.path.lexists(path):
                return "ABSENT", None, None
            doc = _read_regular_json(path)
        except Exception:
            return "INVALID", None, None
        if (
            doc.get("schema") != schema
            or doc.get("live_order_capable", False) is not False
            or doc.get("paper_shadow_only", True) is not True
        ):
            return "INVALID", None, None
        ts_ms = doc.get(ts_key)
        if type(ts_ms) is not int or not 0 < ts_ms <= _MAX_EPOCH_MS:
            return "INVALID", None, None
        age_s = now_s - ts_ms // 1000
        if age_s < -_STATE_FUTURE_SKEW_S:
            return "INVALID", None, None
        age_s = max(0, age_s)
        return ("STALE" if age_s > STATE_FRESH_MAX_AGE_S else "OK"), age_s // 60, doc

    def _summarize_bridge(self, now_s: int) -> dict[str, Any]:
        state, age_min, doc = self._read_state_snapshot(
            "cross_desk_alpha_bridge.json", "apex.cross_desk_alpha_bridge.v1", "generated_at_ms", now_s=now_s
        )
        out: dict[str, Any] = {
            "state": state,
            "age_min": age_min,
            "defcon": None,
            "new_risk_entries_blocked": None,
            "veto_symbol_count": None,
            "live_actionable": None,
            "shadow_model": None,
            "rejected": None,
            "live_orders": None,
        }
        if doc is None:
            return out
        summary = doc.get("summary") if isinstance(doc.get("summary"), Mapping) else {}
        ctx = doc.get("context_summary") if isinstance(doc.get("context_summary"), Mapping) else {}
        posture = ctx.get("posture") if isinstance(ctx.get("posture"), Mapping) else {}
        live_orders = _small_int(summary.get("live_order_count"))
        if live_orders != 0:
            # A shadow-only bridge must state exactly 0 live orders; anything else is not shown, only flagged.
            out["state"] = "INVALID"
            return out
        veto_keys = (
            "o4_active_symbols",
            "o2_active_symbols",
            "h1_veto_symbols",
            "h2_veto_symbols",
            "meme_shield_deny",
            "blacklist",
            "c14_exit",
        )
        veto_count = sum(min(len(ctx[k]), 10_000) for k in veto_keys if isinstance(ctx.get(k), list))
        blocked = posture.get("new_risk_entries_blocked")
        out.update(
            defcon=_clean_code(posture.get("defcon"), default="UNKNOWN"),
            new_risk_entries_blocked=blocked if type(blocked) is bool else None,
            veto_symbol_count=veto_count,
            live_actionable=_small_int(summary.get("live_actionable_count")),
            shadow_model=_small_int(summary.get("shadow_model_count")),
            rejected=_small_int(summary.get("rejected_count")),
            live_orders=0,
        )
        return out

    def _summarize_funding_readiness(self, now_s: int) -> dict[str, Any]:
        state, age_min, doc = self._read_state_snapshot(
            "live_funding_readiness.json", "apex.live_funding_readiness.v1", "as_of_ms", now_s=now_s
        )
        out: dict[str, Any] = {
            "state": state,
            "age_min": age_min,
            "engineering_checks_passed": None,
            "engineering_checks_total": None,
            "stage_1_verdict": None,
            "authorizes_capital": None,
        }
        if doc is None:
            return out
        if doc.get("authorizes_capital", False) is not False:
            out["state"] = "INVALID"
            return out
        overall = doc.get("overall") if isinstance(doc.get("overall"), Mapping) else {}
        out.update(
            engineering_checks_passed=_small_int(overall.get("pre_account_engineering_checks_passed")),
            engineering_checks_total=_small_int(overall.get("pre_account_engineering_checks_total")),
            stage_1_verdict=_clean_code(overall.get("gas_only_stage_1_verdict")),
            authorizes_capital=False,
        )
        return out

    def _summarize_frontier_recorders(self, now_s: int) -> dict[str, Any]:
        rows: dict[str, dict[str, Any]] = {}
        fresh = 0
        for name, tag in _FRONTIER_RECORDERS:
            state, age_min, doc = self._read_state_snapshot(
                f"{name}.json", f"apex.{name}.v1", "recorded_at_ms", now_s=now_s
            )
            ok_src: int | None = None
            total_src: int | None = None
            if doc is not None and isinstance(doc.get("sources"), Mapping):
                srcs = [s for s in doc["sources"].values() if isinstance(s, Mapping)]
                total_src = min(len(srcs), 1_000)
                ok_src = min(sum(1 for s in srcs if s.get("status") == "OK"), 1_000)
            if state == "OK":
                fresh += 1
            rows[tag] = {"state": state, "age_min": age_min, "sources_ok": ok_src, "sources_total": total_src}
        return {"fresh": fresh, "total": len(_FRONTIER_RECORDERS), "recorders": rows}

    def _context_status(self, now_s: int) -> tuple[dict[str, Any], list[str]]:
        """Compact, allowlisted read-only status lines for the bridge, funding readiness and frontier recorders."""
        bridge = self._summarize_bridge(now_s)
        funding = self._summarize_funding_readiness(now_s)
        frontier = self._summarize_frontier_recorders(now_s)

        def head(state: str, age_min: int | None) -> str:
            if state in ("OK", "STALE"):
                return f"{state} ({_fmt_age_min(age_min)})"
            return "INVALID (failed closed)" if state == "INVALID" else state

        def n(value: int | None) -> str:
            return "?" if value is None else str(value)

        if bridge["state"] in ("OK", "STALE"):
            blocked = bridge["new_risk_entries_blocked"]
            blocked_txt = "?" if blocked is None else ("YES" if blocked else "NO")
            defcon = str(bridge["defcon"])
            defcon_txt = defcon if defcon.startswith("DEFCON") else f"DEFCON {defcon}"
            bridge_line = (
                f"Bridge: {head(bridge['state'], bridge['age_min'])} | {defcon_txt} | "
                f"entries blocked: {blocked_txt} | vetoes {n(bridge['veto_symbol_count'])} | "
                f"live actionable {n(bridge['live_actionable'])} / shadow {n(bridge['shadow_model'])} / "
                f"rejected {n(bridge['rejected'])} | live orders {n(bridge['live_orders'])}"
            )
        else:
            bridge_line = f"Bridge: {head(bridge['state'], bridge['age_min'])}"

        if funding["state"] in ("OK", "STALE"):
            funding_line = (
                f"Funding readiness: {head(funding['state'], funding['age_min'])} | engineering "
                f"{n(funding['engineering_checks_passed'])}/{n(funding['engineering_checks_total'])} | "
                f"stage 1 {funding['stage_1_verdict']} | capital authorized: NO"
            )
        else:
            funding_line = f"Funding readiness: {head(funding['state'], funding['age_min'])}"

        parts = []
        for tag, row in frontier["recorders"].items():
            if row["state"] in ("OK", "STALE"):
                parts.append(f"{tag} {row['state']} {_fmt_age_min(row['age_min'])}")
            else:
                parts.append(f"{tag} {row['state']}")
        frontier_line = f"Frontier recorders: {frontier['fresh']}/{frontier['total']} fresh | " + " | ".join(parts)

        return (
            {"bridge": bridge, "funding_readiness": funding, "frontier_recorders": frontier},
            [bridge_line, funding_line, frontier_line],
        )

    # --- read-only Stage 1 line for /status (Wave 59) ---
    def _probe_surgical_halt(self, rel: str) -> str:
        """HALTED | CLEAR | UNKNOWN for one surgical HALT file: a symlink, a non-regular entry or any error fails closed."""
        try:
            path = _safe_paper_path(self.config.root, rel)
            if not os.path.lexists(path):
                return "CLEAR"
            if path.is_symlink():
                return "UNKNOWN"
            return "HALTED" if stat.S_ISREG(path.stat().st_mode) else "UNKNOWN"
        except Exception:
            return "UNKNOWN"

    def _stage1_runtime_counts(self, now_s: int) -> dict[str, Any] | None:
        """Small-integer gas-floor / journal / signer-lock counts from apex.app.kill_status (None: unavailable, failed closed)."""
        try:
            ks = importlib.import_module(_KILL_STATUS_MODULE)
            s1 = ks.stage1_runtime(self.config.root, now=now_s)
        except Exception:
            return None
        if not isinstance(s1, Mapping) or s1.get("available") is not True:
            return None
        summary = s1.get("summary") if isinstance(s1.get("summary"), Mapping) else {}
        gas_raw = summary.get("gas") if isinstance(summary.get("gas"), Mapping) else {}
        gas = {k: _small_int(gas_raw.get(k)) for k in ("ok", "breached", "stale", "unreported")}
        out = {
            "gas": gas,
            "pending_tx": _small_int(summary.get("pending_journal_total")),
            "signer_locks": _small_int(summary.get("signer_locks_total")),
            "signer_locks_stale": _small_int(summary.get("signer_locks_stale")),
        }
        if any(v is None for v in gas.values()) or any(out[k] is None for k in ("pending_tx", "signer_locks", "signer_locks_stale")):
            return None
        return out

    def _stage1_status(self, now_s: int) -> tuple[dict[str, Any], str]:
        """One allowlisted line: v3 / felix / atom HALT flags plus fleet gas-floor, pending-tx and signer-lock counts."""
        flags = {tag: self._probe_surgical_halt(SURGICAL_MEV_TARGETS[target]) for tag, target in _STAGE1_STATUS_TAGS}
        counts = self._stage1_runtime_counts(now_s)
        head = " | ".join(f"{tag} {flags[tag]}" for tag, _target in _STAGE1_STATUS_TAGS)
        if counts is None:
            details: dict[str, Any] = {**flags, "gas": None, "pending_tx": None, "signer_locks": None, "signer_locks_stale": None}
            return details, f"Stage 1: {head} | gas UNAVAILABLE (failed closed)"
        g = counts["gas"]
        line = (
            f"Stage 1: {head} | gas ok {g['ok']} / breached {g['breached']} / stale {g['stale']} / unreported {g['unreported']}"
            f" | pending tx {counts['pending_tx']} | signer locks {counts['signer_locks']} (stale {counts['signer_locks_stale']})"
        )
        return {**flags, **counts}, line

    def _build_status_snapshot(self, *, now_s: int) -> tuple[dict[str, Any], str]:
        global_halted = self._global_halt_path.exists()
        desks_info: dict[str, dict[str, Any]] = {}
        desks_halted = 0
        total_pnl = _ZERO
        pnl_known = 0

        with localcontext(_CTX):
            for desk in APEX_DESKS:
                halt_p = _safe_paper_path(self.config.root, f"desks/{desk}/HALT")
                status_p = _safe_paper_path(self.config.root, f"desks/{desk}/status.json")
                halted = global_halted or halt_p.exists()
                if halted:
                    desks_halted += 1
                pnl_val: Decimal | None = None
                state_txt = "HALTED" if halted else "OK"
                if status_p.exists():
                    try:
                        rec = _read_regular_json(status_p)
                        pnl_val = self._read_optional_decimal(rec, "pnl_usd", "daily_pnl_usd", "net_pnl_usd")
                        if not halted and isinstance(rec.get("state"), str):
                            state_txt = self._scrub(rec["state"])[:24]
                    except Exception:
                        if not halted:
                            state_txt = "TELEMETRY_ERR"
                if pnl_val is not None:
                    total_pnl += pnl_val
                    pnl_known += 1
                desks_info[desk] = {
                    "halted": halted,
                    "state": state_txt,
                    "pnl_usd": None if pnl_val is None else str(pnl_val.quantize(_Q2, rounding=ROUND_HALF_EVEN)),
                }

            bots_halted = 0
            total_gas_1h = _ZERO
            gas_known = 0
            bots_info: dict[str, dict[str, Any]] = {}
            for bot in ZERO_CAP_BOTS:
                halt_p = _safe_paper_path(self.config.root, f"{bot}/HALT")
                breaker_p = _safe_paper_path(self.config.root, f"{bot}/breaker_state.json")
                status_p = _safe_paper_path(self.config.root, f"{bot}/{_BOT_STATUS_FILES[bot]}")
                halted = global_halted or halt_p.exists()
                if halted:
                    bots_halted += 1
                gas_val: Decimal | None = None
                for candidate_p in (breaker_p, status_p):
                    if candidate_p.exists() and gas_val is None:
                        try:
                            rec = _read_regular_json(candidate_p)
                            gas_val = self._read_optional_decimal(
                                rec,
                                "rolling_revert_gas_usd_1h",
                                "rolling_gas_burn_usd_1h",
                                "gas_burn_usd_1h",
                            )
                        except Exception:
                            pass
                if gas_val is not None and gas_val >= _ZERO:
                    total_gas_1h += gas_val
                    gas_known += 1
                bots_info[bot] = {
                    "halted": halted,
                    "rolling_gas_burn_usd_1h": None if gas_val is None else str(gas_val.quantize(_Q2, rounding=ROUND_HALF_EVEN)),
                }

        pending_taps = 0
        try:
            reqs = self._load_taps()
            pending_taps = sum(
                1
                for r in reqs.values()
                if isinstance(r, Mapping)
                and r.get("status") == "PENDING"
                and type(r.get("expires_at_s")) is int
                and now_s <= r["expires_at_s"]
            )
        except Exception:
            pending_taps = 0

        lines = [
            f"APEX STATUS ({_utc_iso(now_s)})",
            f"GLOBAL_HALT: {'ACTIVE' if global_halted else 'INACTIVE'}",
            f"Per-trade tap: {'ON' if self.config.per_trade_approval_enabled else 'OFF (high-size only)'} | Pending taps: {pending_taps}",
            f"Desks ({len(APEX_DESKS)} total, {desks_halted} halted):",
        ]
        for desk in APEX_DESKS:
            d = desks_info[desk]
            pnl_str = f"${d['pnl_usd']}" if d["pnl_usd"] is not None else "N/A"
            lines.append(f"  - {desk}: {d['state']} | PnL={pnl_str}")
        pnl_sum_str = f"${total_pnl.quantize(_Q2, rounding=ROUND_HALF_EVEN)}" if pnl_known else "N/A"
        gas_sum_str = f"${total_gas_1h.quantize(_Q2, rounding=ROUND_HALF_EVEN)}" if gas_known else "$0.00"
        lines.append(f"Reported Desk PnL Sum: {pnl_sum_str}")
        lines.append(f"Zero-Cap Bots: {bots_halted}/{len(ZERO_CAP_BOTS)} halted | Rolling 1h Gas Burn: {gas_sum_str}")
        try:
            stage1_details, stage1_line = self._stage1_status(now_s)
        except Exception:  # read-only extras must never take /status (or the loop) down
            stage1_details, stage1_line = {}, "Stage 1: UNAVAILABLE (failed closed)"
        lines.append(stage1_line)
        try:
            context_details, context_lines = self._context_status(now_s)
        except Exception:  # read-only extras must never take /status (or the loop) down
            context_details, context_lines = {}, ["Context: UNAVAILABLE (failed closed)"]
        lines.extend(context_lines)

        snap = {
            "as_of_utc": _utc_iso(now_s),
            "global_halt_active": global_halted,
            "desks_halted": desks_halted,
            "bots_halted": bots_halted,
            "desks": desks_info,
            "bots": bots_info,
            "reported_pnl_usd_sum": str(total_pnl.quantize(_Q2, rounding=ROUND_HALF_EVEN)) if pnl_known else None,
            "rolling_gas_burn_usd_1h": str(total_gas_1h.quantize(_Q2, rounding=ROUND_HALF_EVEN)),
            "pending_taps": pending_taps,
            "per_trade_approval_enabled": self.config.per_trade_approval_enabled,
            "stage1": stage1_details,
            **context_details,
        }
        return snap, self._scrub("\n".join(lines))

    def _exec_status(self, *, update_id: int, now_s: int) -> CommandResult:
        snap, text = self._build_status_snapshot(now_s=now_s)
        return CommandResult(
            ok=True,
            code="STATUS_OK",
            authorized=True,
            command="/status",
            update_id=update_id,
            reply_text=text,
            details=snap,
        )

    def _exec_tap_decision(self, *, approve: bool, req_id_raw: str, update_id: int, now_s: int) -> CommandResult:
        cmd = "/approve_tap" if approve else "/reject_tap"
        req_id = req_id_raw.strip()
        if not _REQUEST_ID_RE.fullmatch(req_id):
            return CommandResult(
                ok=False,
                code="INVALID_REQUEST_ID",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text=f"{cmd} REJECTED: invalid request_id format.",
            )

        try:
            reqs = self._load_taps()
        except Exception:
            return CommandResult(
                ok=False,
                code="TAP_STORE_CORRUPT",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text=f"{cmd} FAILED CLOSED: tap request store unreadable.",
            )

        rec = reqs.get(req_id)
        if not isinstance(rec, dict):
            return CommandResult(
                ok=False,
                code="TAP_NOT_FOUND",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text=f"{cmd} FAILED CLOSED: unknown request_id {req_id}.",
            )

        status = rec.get("status")
        if status != "PENDING":
            return CommandResult(
                ok=False,
                code="TAP_ALREADY_DECIDED",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text=f"{cmd} REJECTED: request {req_id} already {status}.",
            )

        created_s = rec.get("created_at_s")
        expires_s = rec.get("expires_at_s")
        if type(created_s) is not int or type(expires_s) is not int or now_s > expires_s or now_s < created_s:
            rec["status"] = "EXPIRED"
            rec["decided_at_s"] = now_s
            self._save_taps(reqs, now_s)
            return CommandResult(
                ok=False,
                code="TAP_EXPIRED",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text=f"{cmd} FAILED CLOSED: request {req_id} expired (TTL exceeded).",
            )

        desk_id = str(rec.get("desk_id", ""))
        if approve:
            # Fail closed: NEVER approve a high-size tap while GLOBAL_HALT or that desk's HALT is active!
            desk_halted = False
            if desk_id in MANAGED_HALT_TARGETS:
                desk_halted = _safe_paper_path(self.config.root, MANAGED_HALT_TARGETS[desk_id]).exists()
            if self._global_halt_path.exists() or desk_halted:
                return CommandResult(
                    ok=False,
                    code="TAP_BLOCKED_BY_HALT",
                    authorized=True,
                    command=cmd,
                    update_id=update_id,
                    reply_text=f"/approve_tap BLOCKED: HALT is active for {desk_id or 'fleet'}.",
                )

        new_status = "APPROVED" if approve else "REJECTED"
        rec["status"] = new_status
        rec["decided_at_s"] = now_s
        rec["decided_update_id"] = update_id
        self._save_taps(reqs, now_s)

        return CommandResult(
            ok=True,
            code=f"TAP_{new_status}",
            authorized=True,
            command=f"{cmd} {req_id}",
            update_id=update_id,
            reply_text=self._scrub(f"Tap {req_id} ({desk_id}) -> {new_status} at {_utc_iso(now_s)}."),
            details={"request_id": req_id, "desk_id": desk_id, "status": new_status},
        )

    # --- main update processor ---
    def handle_update(self, update: Mapping[str, Any], *, now_s: int) -> CommandResult:
        """Process one Telegram Update fail-closed: Auth -> Anti-Replay -> Age -> Dispatch."""
        now = _validate_positive_int(now_s, "now_s")
        if not isinstance(update, Mapping):
            self._append_audit({"at": _utc_iso(now), "code": "MALFORMED_UPDATE"})
            return CommandResult(ok=False, code="MALFORMED_UPDATE", authorized=False, command=None, update_id=None, reply_text=None)

        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < 0:
            self._append_audit({"at": _utc_iso(now), "code": "INVALID_UPDATE_ID"})
            return CommandResult(ok=False, code="INVALID_UPDATE_ID", authorized=False, command=None, update_id=None, reply_text=None)

        # Reject edited_message / channel_post / missing message
        message = update.get("message")
        if not isinstance(message, Mapping):
            self._append_audit({"at": _utc_iso(now), "code": "UNSUPPORTED_UPDATE_TYPE", "update_id": update_id})
            return CommandResult(ok=False, code="UNSUPPORTED_UPDATE_TYPE", authorized=False, command=None, update_id=update_id, reply_text=None)

        # Step 1: Strict OWNER_CHAT_ID allowlist BEFORE touching replay state (anti-DoS & zero leak)
        if not self._verify_owner(message):
            self._append_audit({"at": _utc_iso(now), "code": "AUTH_DENIED", "update_id": update_id})
            return CommandResult(ok=False, code="AUTH_DENIED", authorized=False, command=None, update_id=update_id, reply_text=None)

        # Step 2: Parse command BEFORE freshness checks so authenticated /halt can bypass stale/future rejection
        raw_text = message.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return CommandResult(ok=False, code="EMPTY_COMMAND", authorized=True, command=None, update_id=update_id, reply_text=None)
        parts = raw_text.strip().split()
        m_cmd = _CMD_TOKEN_RE.fullmatch(parts[0])
        if not m_cmd:
            return CommandResult(
                ok=False,
                code="UNKNOWN_COMMAND",
                authorized=True,
                command=None,
                update_id=update_id,
                reply_text="Unknown command. Supported: /halt [all|<desk_id>], /status, /approve_tap <id>, /reject_tap <id>.",
            )
        cmd = m_cmd.group(1).lower()
        args = parts[1:]

        # Step 3: Message timestamp freshness & future-skew guard (bypassed for pure risk-reduction /halt)
        msg_date = message.get("date")
        if type(msg_date) is not int or msg_date <= 0:
            self._append_audit({"at": _utc_iso(now), "code": "INVALID_MESSAGE_DATE", "update_id": update_id})
            return CommandResult(ok=False, code="INVALID_MESSAGE_DATE", authorized=True, command=cmd, update_id=update_id, reply_text=None)

        age_s = now - msg_date
        if cmd != "/halt":
            if age_s > self.config.max_message_age_s:
                self._append_audit({"at": _utc_iso(now), "code": "STALE_MESSAGE", "update_id": update_id, "age_s": age_s})
                return CommandResult(
                    ok=False,
                    code="STALE_MESSAGE",
                    authorized=True,
                    command=cmd,
                    update_id=update_id,
                    reply_text=f"REJECTED: stale message (age {age_s}s > {self.config.max_message_age_s}s).",
                )

            if msg_date - now > self.config.max_future_skew_s:
                self._append_audit({"at": _utc_iso(now), "code": "FUTURE_MESSAGE", "update_id": update_id, "age_s": age_s})
                return CommandResult(
                    ok=False,
                    code="FUTURE_MESSAGE",
                    authorized=True,
                    command=cmd,
                    update_id=update_id,
                    reply_text="REJECTED: future-dated message outside clock skew tolerance.",
                )

        # Step 4: Durable monotonically increasing update_id anti-replay guard (never blocks /halt: re-halting is harmless, and a
        # watermark from another bot token or a week-idle id reset must not swallow the owner's halt; W62 H-1)
        last_uid, replay_healthy = self._load_last_update_id(now)
        if not replay_healthy:
            if cmd != "/halt":
                self._append_audit({"at": _utc_iso(now), "code": "REPLAY_STATE_CORRUPT", "update_id": update_id})
                return CommandResult(
                    ok=False,
                    code="REPLAY_STATE_CORRUPT",
                    authorized=True,
                    command=cmd,
                    update_id=update_id,
                    reply_text="FAILED CLOSED: anti-replay state file unreadable.",
                )
            # Risk reduction (/halt) is never blocked by corrupt replay metadata once owner auth passes
        elif update_id <= last_uid and cmd == "/halt":
            self._append_audit({"at": _utc_iso(now), "code": "REPLAY_UPDATE_ID_HALT_ALLOWED", "update_id": update_id, "last_update_id": last_uid})
        elif update_id <= last_uid:
            self._append_audit({"at": _utc_iso(now), "code": "REPLAY_UPDATE_ID", "update_id": update_id, "last_update_id": last_uid})
            return CommandResult(
                ok=False,
                code="REPLAY_UPDATE_ID",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text="REJECTED: replayed update_id.",
            )

        # For non-/halt commands, persist anti-replay watermark BEFORE dispatch (fail closed on write error).
        # For /halt, persist AFTER dispatch succeeds so an unhandled OSError writing GLOBAL_HALT retries cleanly.
        if cmd != "/halt":
            try:
                self._save_last_update_id(max(update_id, last_uid), now)
            except OSError:
                return CommandResult(
                    ok=False,
                    code="REPLAY_PERSIST_ERROR",
                    authorized=True,
                    command=cmd,
                    update_id=update_id,
                    reply_text="FAILED CLOSED: could not persist anti-replay state.",
                )

        # Step 5: Command dispatch (strictly forbids arming / unhalting / ordering)
        if cmd in {"/arm", "/arm_mainnet", "/arm_live", "/deploy"}:
            res = CommandResult(
                ok=False,
                code="COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text="FORBIDDEN: Telegram kill-switch bot NEVER arms mainnet or places orders.",
            )
        elif cmd in {"/unhalt", "/resume", "/clear_halt"}:
            res = CommandResult(
                ok=False,
                code="UNHALT_REQUIRES_LOCAL_OPERATOR",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text="REFUSED: clearing HALT requires deliberate local operator intervention.",
            )
        elif cmd == "/halt":
            if not args or (len(args) == 1 and args[0].strip().lower() == "all"):
                res = self._exec_halt_all(update_id=update_id, now_s=now, age_s=age_s)
            elif len(args) == 1:
                res = self._exec_halt_target(args[0], update_id=update_id, now_s=now, age_s=age_s)
            else:
                res = CommandResult(
                    ok=False,
                    code="INVALID_DESK_ID",
                    authorized=True,
                    command="/halt",
                    update_id=update_id,
                    reply_text="HALT REJECTED: usage /halt | /halt all | /halt <desk_id>.",
                )
            try:
                self._save_last_update_id(max(update_id, last_uid), now)
            except OSError:
                pass
        elif cmd == "/status":
            res = self._exec_status(update_id=update_id, now_s=now)
        elif cmd == "/approve_tap":
            res = self._exec_tap_decision(
                approve=True,
                req_id_raw=args[0] if len(args) == 1 else "",
                update_id=update_id,
                now_s=now,
            )
        elif cmd == "/reject_tap":
            res = self._exec_tap_decision(
                approve=False,
                req_id_raw=args[0] if len(args) == 1 else "",
                update_id=update_id,
                now_s=now,
            )
        else:
            res = CommandResult(
                ok=False,
                code="UNKNOWN_COMMAND",
                authorized=True,
                command=cmd,
                update_id=update_id,
                reply_text="Unknown command. Supported: /halt [all|<desk_id>], /status, /approve_tap <id>, /reject_tap <id>.",
            )

        audit_rec: dict[str, Any] = {
            "at": _utc_iso(now),
            "code": res.code,
            "ok": res.ok,
            "command": res.command,
            "update_id": update_id,
            "halted_count": len(res.halted_paths),
        }
        if cmd == "/halt":
            audit_rec["age_s"] = age_s
        self._append_audit(audit_rec)
        return res

    # --- polling loop using injectable transport ---
    def _require_transport(self) -> TransportFn:
        if self._transport is not None:
            return self._transport
        token = self.config.bot_token or os.environ.get(BOT_TOKEN_ENV_VAR)
        if not token:
            raise KillSwitchConfigError("MISSING_BOT_TOKEN", f"No transport injected and {BOT_TOKEN_ENV_VAR} not set")
        if token not in self._extra_secrets:
            self._extra_secrets = (*self._extra_secrets, token)
        self._transport = make_telegram_https_transport(token)
        return self._transport

    def poll_once(self, *, now_s: int, timeout_s: float = 10.0) -> list[CommandResult]:
        """Fetch updates once via transport, execute commands, and reply ONLY to verified owner."""
        now = _validate_positive_int(now_s, "now_s")
        call = self._require_transport()
        last_uid, healthy = self._load_last_update_id(now)
        replay_offset = (last_uid + 1) if (healthy and last_uid >= 0) else 0
        mem_fresh = self._poll_offset_at_s is not None and now - self._poll_offset_at_s <= WATERMARK_MAX_AGE_S
        offset = max(self._poll_offset if mem_fresh else 0, self._load_poll_offset(now), replay_offset)
        try:
            resp = call("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message"]}, timeout_s)
        except Exception as exc:
            raise KillSwitchError("POLL_FAILED", self._scrub(exc)) from None

        updates = resp.get("result") if isinstance(resp, Mapping) else None
        if not isinstance(updates, list):
            raise KillSwitchError("INVALID_GET_UPDATES_RESULT", "Telegram getUpdates result must be a list")

        results: list[CommandResult] = []
        for upd in updates:
            # Advance poll offset per update ONLY AFTER handle_update returns cleanly so denied/stale/malformed
            # updates never stall polling, while an unhandled exception (e.g. OSError writing GLOBAL_HALT) retries.
            res = self.handle_update(upd, now_s=now)
            upd_id = upd.get("update_id") if isinstance(upd, Mapping) else None
            if type(upd_id) is int and upd_id >= 0 and (upd_id + 1 > self._poll_offset or not mem_fresh):
                self._poll_offset, self._poll_offset_at_s, mem_fresh = upd_id + 1, now, True
                self._save_poll_offset(self._poll_offset, now)
            results.append(res)
            # NEVER send a reply to an unauthorized sender!
            if res.authorized and res.reply_text:
                safe_text = self._scrub(res.reply_text)
                try:
                    call(
                        "sendMessage",
                        {
                            "chat_id": self.config.owner_chat_id,
                            "text": safe_text,
                            "disable_web_page_preview": True,
                        },
                        timeout_s,
                    )
                except Exception as exc:
                    self._append_audit({"at": _utc_iso(now), "code": "SEND_REPLY_ERROR", "detail": self._scrub(exc)})
        return results

    # --- long-running poller (compose profile `telegram-killswitch`, systemd apex-telegram-killswitch) ---
    def write_heartbeat(self, *, now_s: int, ok: bool, consecutive_failures: int) -> None:
        """Atomic liveness stamp under state/paper/telegram_killswitch/ for the container / unit health probe. Best effort."""
        try:
            _atomic_write_json(
                self._heartbeat_path,
                {
                    "schema": "apex.telegram_killswitch.heartbeat.v1",
                    "updated_at_s": now_s,
                    "updated_at_utc": _utc_iso(now_s),
                    "last_poll_ok": bool(ok),
                    "consecutive_failures": int(consecutive_failures),
                },
            )
        except Exception:
            pass

    def run_forever(
        self,
        *,
        interval_s: float = DEFAULT_POLL_INTERVAL_S,
        max_polls: int | None = None,
        clock: Callable[[], float] = time.time,
        stop: threading.Event | None = None,
        log: Callable[[str], Any] = print,
    ) -> int:
        """Poll Telegram until `stop` is set (or `max_polls` is reached, for tests). Never raises on a failed poll.

        A failed poll (network, Telegram error, any handler error) is logged as a scrubbed code only, backs the
        delay off (capped at 60 s) and the loop carries on: a flaky link must not take the kill switch down. Only the
        owner ever receives a reply (poll_once). Exits 0 on stop; the caller maps config errors to exit 2 beforehand.
        """
        if type(interval_s) not in (int, float) or not math.isfinite(interval_s) or interval_s <= 0:
            raise KillSwitchConfigError("INVALID_CONFIG_INT", "interval_s must be finite and > 0")
        if max_polls is not None:
            _validate_positive_int(max_polls, "max_polls")
        stop = stop if stop is not None else threading.Event()
        polls = 0
        failures = 0
        while not stop.is_set():
            now_s = int(clock())
            ok = True
            try:
                self.poll_once(now_s=now_s)
                failures = 0
            except KillSwitchError as exc:
                ok = False
                failures += 1
                log(json.dumps({"event": "poll_failed", "code": exc.code, "consecutive_failures": failures}))
            except Exception as exc:  # a handler / filesystem error: log the class only, never the text
                ok = False
                failures += 1
                log(json.dumps({"event": "poll_error", "type": type(exc).__name__, "consecutive_failures": failures}))
            self.write_heartbeat(now_s=now_s, ok=ok, consecutive_failures=failures)
            polls += 1
            if max_polls is not None and polls >= max_polls:
                break
            delay = interval_s if failures == 0 else min(interval_s * (2 ** min(failures, 5)), _MAX_BACKOFF_S)
            stop.wait(delay)
        return 0


# ---------------------------------------------------------------------------
# Deterministic Dry-Run Simulation & CLI
# ---------------------------------------------------------------------------
def run_dry_run_simulation() -> dict[str, Any]:
    """Run a self-contained offline simulation in an isolated temporary directory."""
    now_s = 1_795_910_400  # 2026-11-29T00:00:00Z
    owner_chat_id = 900_123_456
    sent_messages: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="apex_tg_killswitch_sim_") as tmp:
        root = Path(tmp)
        cfg = KillSwitchConfig(root=root, owner_chat_id=owner_chat_id)
        updates_queue = [
            # 1. Unauthorized sender -> AUTH_DENIED (no reply, no last_update_id poison)
            {"update_id": 999, "message": {"chat": {"id": 666_666}, "date": now_s - 2, "text": "/status"}},
            # 2. Stale owner non-halt message -> STALE_MESSAGE
            {"update_id": 100, "message": {"chat": {"id": owner_chat_id}, "date": now_s - 300, "text": "/status"}},
            # 3. Valid /status
            {"update_id": 101, "message": {"chat": {"id": owner_chat_id}, "date": now_s - 5, "text": "/status"}},
            # 4. Path traversal attempt -> INVALID_DESK_ID
            {"update_id": 102, "message": {"chat": {"id": owner_chat_id}, "date": now_s - 4, "text": "/halt ../mainnet"}},
            # 5. Valid targeted /halt meme
            {"update_id": 103, "message": {"chat": {"id": owner_chat_id}, "date": now_s - 3, "text": "/halt meme"}},
            # 6. Replayed update_id -> REPLAY_UPDATE_ID
            {"update_id": 103, "message": {"chat": {"id": owner_chat_id}, "date": now_s - 3, "text": "/status"}},
            # 7. Valid /halt all
            {"update_id": 104, "message": {"chat": {"id": owner_chat_id}, "date": now_s - 1, "text": "/halt all"}},
            # 8. Forbidden /arm -> COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET
            {"update_id": 105, "message": {"chat": {"id": owner_chat_id}, "date": now_s, "text": "/arm mainnet"}},
        ]

        def fake_transport(method: str, payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
            if method == "getUpdates":
                return {"ok": True, "result": list(updates_queue)}
            if method == "sendMessage":
                sent_messages.append(dict(payload))
                return {"ok": True, "result": {"message_id": len(sent_messages)}}
            raise ValueError(f"Unexpected method: {method}")

        bot = TelegramKillSwitchBot(cfg, transport=fake_transport)
        bot.register_tap_request(
            request_id="tap_sim_01",
            desk_id="carry",
            notional_usd=Decimal("15000"),
            summary="High-size carry rebalance",
            created_at_s=now_s - 120,
            ttl_s=60,
        )
        results = bot.poll_once(now_s=now_s)
        expired_tap = bot.handle_update(
            {"update_id": 106, "message": {"chat": {"id": owner_chat_id}, "date": now_s, "text": "/approve_tap tap_sim_01"}},
            now_s=now_s,
        )
        results.append(expired_tap)

        global_halt_exists = (root / "state" / "paper" / "GLOBAL_HALT").is_file()
        armed_exists = (root / "state" / "mainnet" / "ARMED").exists()
        all_targets_halted = all((root / "state" / "paper" / rel).is_file() for rel in MANAGED_HALT_TARGETS.values())
        all_surgical_halted = all((root / "state" / "paper" / rel).is_file() for rel in SURGICAL_MEV_TARGETS.values())

    summary = {
        "schema": SCHEMA,
        "mode": "DRY_RUN_SIM",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "global_halt_written": global_halt_exists,
        "all_managed_targets_halted": all_targets_halted,
        "all_surgical_targets_halted": all_surgical_halted,
        "mainnet_armed_touched": armed_exists,
        "sent_reply_count": len(sent_messages),
        "codes": [r.code for r in results],
    }
    return summary | {
        "sim_sha256": hashlib.sha256(
            json.dumps(summary, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ).hexdigest()
    }


def _parse_strict_chat_id_str(raw: str | None) -> int:
    if raw is None or not re.fullmatch(r"-?[1-9][0-9]{0,18}", raw.strip()):
        raise KillSwitchConfigError(
            "INVALID_OWNER_CHAT_ID",
            "owner_chat_id must be a non-zero integer string (wildcards/empty rejected)",
        )
    return int(raw.strip())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Audit A9 Zero-Trust Telegram Kill-Switch Bot")
    parser.add_argument("--check-config", action="store_true", help="Validate config fail-closed without network I/O")
    parser.add_argument("--dry-run-sim", action="store_true", help="Run isolated offline simulation in temp dir")
    parser.add_argument("--run", action="store_true", help="Poll Telegram until stopped (token from APEX_TELEGRAM_BOT_TOKEN)")
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory")
    parser.add_argument("--owner-chat-id", default=None, help="Explicit integer owner chat ID (or env var)")
    parser.add_argument(
        "--interval-s", type=float, default=DEFAULT_POLL_INTERVAL_S, help="Seconds between polls (1 to 60; default 3)"
    )
    args = parser.parse_args(argv)

    if args.dry_run_sim:
        print(json.dumps(run_dry_run_simulation(), indent=2))
        return 0

    if args.run:
        raw_cid = args.owner_chat_id if args.owner_chat_id is not None else os.environ.get(OWNER_CHAT_ID_ENV_VAR)
        token = (os.environ.get(BOT_TOKEN_ENV_VAR) or "").strip() or None
        try:
            if token is None:
                raise KillSwitchConfigError("MISSING_BOT_TOKEN", f"{BOT_TOKEN_ENV_VAR} is not set")
            cid = _parse_strict_chat_id_str(raw_cid)
            if not math.isfinite(args.interval_s) or not 1.0 <= args.interval_s <= MAX_POLL_INTERVAL_S:
                raise KillSwitchConfigError("INVALID_CONFIG_INT", "--interval-s must be between 1 and 60")
            cfg = KillSwitchConfig(root=args.root, owner_chat_id=cid, bot_token=token)
            bot = TelegramKillSwitchBot(cfg)
        except KillSwitchError as exc:
            print(json.dumps({"ok": False, "code": exc.code, "message": scrub_sensitive_text(exc.message, extra_secrets=(token or "",))}, indent=2))
            return 2
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, lambda _signo, _frame: stop.set())
            except (ValueError, OSError):  # not the main thread / platform without that signal
                pass
        print(json.dumps({"event": "started", "config": cfg.sanitized_summary()}), flush=True)
        return bot.run_forever(interval_s=args.interval_s, stop=stop, log=lambda line: print(line, flush=True))

    if args.check_config:
        raw_cid = args.owner_chat_id if args.owner_chat_id is not None else os.environ.get(OWNER_CHAT_ID_ENV_VAR)
        try:
            cid = _parse_strict_chat_id_str(raw_cid)
            token = os.environ.get(BOT_TOKEN_ENV_VAR) or None
            cfg = KillSwitchConfig(root=args.root, owner_chat_id=cid, bot_token=token)
        except KillSwitchConfigError as exc:
            print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, indent=2))
            return 2
        print(json.dumps({"ok": True, "config": cfg.sanitized_summary()}, indent=2))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
