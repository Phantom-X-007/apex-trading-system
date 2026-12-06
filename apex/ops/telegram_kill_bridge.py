"""Production-grade Phone-First Telegram Alert Dispatcher & Emergency Kill-Switch Bridge (Pure Lane A).

Hard Zero-Trust & Lane-A Invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``.
  - Ships STRICTLY DISARMED whenever required environment variables are absent (zero network calls,
    all dispatch/command attempts fail closed with ``BRIDGE_DISARMED``).
  - Strict owner authentication:
      1. Exact non-zero integer match against ``TELEGRAM_OWNER_CHAT_ID`` (fallback: ``APEX_TELEGRAM_OWNER_CHAT_ID``)
         using constant-time ``hmac.compare_digest`` (wildcards, empty strings, ``0``, ``bool``, non-owner
         chats rejected with ``AUTH_DENIED`` and ZERO replies sent to unauthorized callers).
      2. Constant-time ``hmac.compare_digest`` verification of the webhook/bridge secret token
         (``TELEGRAM_WEBHOOK_SECRET`` / ``APEX_TELEGRAM_BRIDGE_TOKEN``) and bot token binding.
  - Sliding-window rate limiting + duplicate-key cooldown on outbound alerts and non-emergency inbound
    commands; risk-reducing emergency commands (``/halt``, ``/flatten``, ``/kill_bots``) are NEVER blocked
    by rate limits or corrupt replay state once owner auth + token + freshness pass.
  - Supported owner commands:
      * ``/halt [all|<target>]``       — asserts ``state/paper/GLOBAL_HALT`` + per-desk/carry/bot HALT flags
      * ``/flatten [all|<target>]``    — asserts ``state/paper/GLOBAL_HALT`` + ``GLOBAL_FLATTEN`` + desk/carry FLATTEN flags
      * ``/halt all`` and ``/flatten all`` also create the live loops' own flags (W62 E1, ``LIVE_HALT_FLAGS`` /
        ``LIVE_FLATTEN_FLAGS``: ``state/mainnet/HALT``, ``state/mainnet/book/FLATTEN``, ``state/bn_hl_pair/production/HALT``,
        ``state/carry_live/production/HALT`` and ``FLATTEN``),
        create-only and only where that loop's folder exists: never lifted, never overwritten, never ``ARMED``, no other file
      * ``/kill_bots [all|<bot_id>]``  — halts all 11/11 zero-cap bots (``mev_bot`` v2.5/v3 + 10 standalone bots)
      * ``/halt all``, ``/kill_bots all`` and the ``mev_bot`` target also write the Wave 58 MEV-family HALT files
        (``mev_bot_v3/HALT``, ``mev_bot/felix_HALT``, ``mev_bot_atom/HALT`` + legacy ``mev_bot/v3/HALT``), preserving existing ones
      * ``/status``                    — unified fail-closed snapshot from ``apex.app.kill_status.snapshot``
  - Explicitly refuses ``/arm``, ``/arm_mainnet``, ``/unhalt``, ``/resume``, ``/order`` and NEVER touches
    any ``ARMED`` path or places exchange orders.
  - Injectable mock HTTP transport for 100% offline deterministic testing (zero live network calls in tests).
"""
from __future__ import annotations

import hmac
import json
import math
import os
import re
import secrets
import stat
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from apex.app import kill_status as KS

# ---------------------------------------------------------------------------
# Module-level lane & safety markers
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.ops.telegram_kill_bridge.v1"

BOT_TOKEN_ENV_VARS: Tuple[str, ...] = ("TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_BOT_TOKEN")
OWNER_CHAT_ID_ENV_VARS: Tuple[str, ...] = ("TELEGRAM_OWNER_CHAT_ID", "APEX_TELEGRAM_OWNER_CHAT_ID")
WEBHOOK_SECRET_ENV_VARS: Tuple[str, ...] = ("TELEGRAM_WEBHOOK_SECRET", "APEX_TELEGRAM_BRIDGE_TOKEN")

HALT_MARKER: str = "APEX_TELEGRAM_KILL_BRIDGE_HALT"
FLATTEN_MARKER: str = "APEX_TELEGRAM_KILL_BRIDGE_FLATTEN"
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

LIVE_SCOPE_NOTE: str = ("Live loops halted here. NOT halted: testnet hl_core_exec runners. Lift only on this host: the Control Center for each loop's own HALT, then delete state/paper/GLOBAL_HALT (it holds the HL mainnet loop too).")

# W62 E1: the ONLY files outside state/paper this bridge may touch, relative to the checkout root exactly as the loops read them.
# Each is created only when absent (an existing flag and its reason are kept), only when its loop's folder already exists on this
# host, and is never removed: the phone takes risk off and never puts it back. ARMED is never among them (_safe_live_flag_path).
#   state/mainnet/HALT                apex.live.mainnet.HALT: nothing new opens; a trip's or a FLATTEN's closes still go
#   state/mainnet/book/FLATTEN        apex.live.mainnet.FLATTEN (the hl_core_exec book): closes everything and holds it flat
#   state/bn_hl_pair/production/HALT  apex.carry_exec production HALT: no openings, an unhedged clip is unwound
#   state/carry_live/production/HALT  apex.carry_exec.live_runner's own (DEFAULT_STATE_DIRS, live modes): as above. That runner also
#                                     reads state/paper/GLOBAL_HALT, which /halt all asserts; its own HALT stays if that one is cleared
#   state/carry_live/production/FLATTEN  the same runner's FLATTEN (executor.FLATTEN): unwinds the book; GLOBAL_FLATTEN never reached it
LIVE_HALT_FLAGS: Mapping[str, str] = {
    "HL mainnet loop": "state/mainnet/HALT",
    "bn_hl_pair production carry": "state/bn_hl_pair/production/HALT",
    "carry_live production runner": "state/carry_live/production/HALT",
}
LIVE_FLATTEN_FLAGS: Mapping[str, str] = {
    "HL mainnet book": "state/mainnet/book/FLATTEN",
    "carry_live production book": "state/carry_live/production/FLATTEN",
}
_LIVE_FLAG_ALLOWLIST = frozenset({*LIVE_HALT_FLAGS.values(), *LIVE_FLATTEN_FLAGS.values()})

# W62 H-1: Telegram update_ids are per bot token and restart at a random id after a week without updates, so a durable
# watermark is trusted only when it carries THIS bot's id and is younger than this (Telegram keeps an update at most 24 h).
WATERMARK_MAX_AGE_S: int = 6 * 86_400
_BOT_ID_RE = re.compile(r"^\s*([0-9]{1,20}):")

DEFAULT_MAX_MESSAGE_AGE_S: int = 120
DEFAULT_MAX_FUTURE_SKEW_S: int = 30
DEFAULT_RATE_WINDOW_S: float = 60.0
DEFAULT_MAX_ALERTS_PER_WINDOW: int = 10
DEFAULT_MAX_COMMANDS_PER_WINDOW: int = 12
DEFAULT_ALERT_DEDUPE_S: float = 30.0
_MAX_HTTP_BYTES: int = 1_048_576
_MAX_JSON_BYTES: int = 2_097_152

APEX_DESKS: Tuple[str, ...] = (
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

ZERO_CAP_BOTS: Tuple[str, ...] = KS.ZERO_CAP_BOT_IDS  # All 11/11 zero-cap bots

MANAGED_HALT_TARGETS: Mapping[str, str] = {
    "carry_exec": "carry_exec/HALT",
    **{desk: f"desks/{desk}/HALT" for desk in APEX_DESKS},
    **{bot: f"{bot}/HALT" for bot in ZERO_CAP_BOTS},
}

# HyperEVM MEV-family HALT files written alongside ``mev_bot/HALT`` whenever the whole fleet (or the mev_bot family) is halted.
# ``mev_bot/v3/HALT`` is the legacy pre-Wave-58 path, kept for backward compatibility; the three Wave 58 paths are the files the
# keepers actually read (mirrors ``apex.telegram_killswitch_bot.SURGICAL_MEV_TARGETS`` and ``apex.app.kill_status``):
#   * ``mev_bot_v3/HALT``    - mev_bot/v3/v3_fast_keeper.mjs + v3_felix_ws_keeper.mjs state dir
#   * ``mev_bot/felix_HALT`` - mev_bot/felix_cdp_keeper.mjs (the v2.5 Felix keeper's own trip file)
#   * ``mev_bot_atom/HALT``  - mev_bot/v3/atom_oev_solver.mjs (RedStone Atom OEV solver)
# Existing files are always preserved (a breaker's reason is never overwritten).
MEV_FAMILY_HALT_TARGETS: Mapping[str, str] = {
    "mev_bot_v3_legacy": "mev_bot/v3/HALT",
    "mev_bot_v3": "mev_bot_v3/HALT",
    "mev_bot_felix": "mev_bot/felix_HALT",
    "mev_bot_atom": "mev_bot_atom/HALT",
}

MANAGED_FLATTEN_TARGETS: Mapping[str, str] = {
    "carry_exec": "carry_exec/FLATTEN",
    **{desk: f"desks/{desk}/FLATTEN" for desk in APEX_DESKS},
}

_TARGET_ID_RE = re.compile(r"^[a-z0-9_]{1,48}$")
_CMD_TOKEN_RE = re.compile(r"^(/[a-z0-9_]+)(?:@[A-Za-z0-9_]{3,64})?$", re.IGNORECASE)
_CHAT_ID_STR_RE = re.compile(r"^-?[1-9][0-9]{0,18}$")

# Scrubbing patterns (tokens, keys, 0x addresses, private RPC URLs)
_URL_RE = re.compile(r"""(?:https?|wss?)://[^\s<>"'\x60\\]+""", re.IGNORECASE)
_TG_URL_TOKEN_RE = re.compile(r"/bot[0-9]{6,14}:[A-Za-z0-9_-]{16,80}/")
_TG_TOKEN_RE = re.compile(r"\b[0-9]{6,14}:[A-Za-z0-9_-]{20,80}\b")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,24}PRIVATE\s+KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,24}PRIVATE\s+KEY-----|$)")
_HEX64_RE = re.compile(r"\b0x[0-9a-fA-F]{64}\b")
_ADDR40_RE = re.compile(r"\b0x[0-9a-fA-F]{40}\b")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b")
_GH_PAT_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_KV_SECRET_RE = re.compile(
    r"""(?i)(\b[A-Za-z0-9_]*(?:private[_-]?key|api[_-]?key|secret|token|password|passphrase|mnemonic|authorization)[A-Za-z0-9_]*\s*[:=]\s*)(?:"[^"\n]*"|'[^'\n]*'|[^\s,;&"']+)"""
)
_PROVIDER_DOMAINS: Tuple[str, ...] = (
    "quiknode.pro", "quicknode.com", "alchemy.com", "alchemyapi.io", "infura.io",
    "helius-rpc.com", "helius.xyz", "blastapi.io", "ankr.com", "nodereal.io", "p2pify.com",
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


def scrub_text(text: Any, *, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub Telegram bot tokens, private keys, 0x addresses, and private RPC URLs. Never throws."""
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


def _utc_iso(ts_s: int) -> str:
    return datetime.fromtimestamp(ts_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_env(env: Mapping[str, str], names: Sequence[str]) -> Optional[str]:
    for name in names:
        val = env.get(name)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _parse_chat_id(raw: Any) -> Optional[int]:
    if type(raw) is int and raw != 0:
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if _CHAT_ID_STR_RE.fullmatch(s):
            return int(s)
    return None


def _reject_dup_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("Duplicate JSON key")
        out[k] = v
    return out


def _reject_nonfinite(_val: str) -> Any:
    raise ValueError("Non-finite JSON constant")


# ---------------------------------------------------------------------------
# Errors & Configuration (strictly disarmed when env vars absent)
# ---------------------------------------------------------------------------
class BridgeError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = scrub_text(message)
        super().__init__(f"[{code}] {self.message}")


@dataclass(frozen=True)
class BridgeConfig:
    """Configuration for TelegramKillBridge. Ships strictly disarmed when credentials are absent."""

    root: Path
    owner_chat_id: Optional[int] = None
    bot_token: Optional[str] = None
    webhook_secret: Optional[str] = None
    owner_user_id: Optional[int] = None
    max_message_age_s: int = DEFAULT_MAX_MESSAGE_AGE_S
    max_future_skew_s: int = DEFAULT_MAX_FUTURE_SKEW_S
    rate_window_s: float = DEFAULT_RATE_WINDOW_S
    max_alerts_per_window: int = DEFAULT_MAX_ALERTS_PER_WINDOW
    max_commands_per_window: int = DEFAULT_MAX_COMMANDS_PER_WINDOW
    alert_dedupe_s: float = DEFAULT_ALERT_DEDUPE_S
    disarmed_reason: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.root, Path):
            object.__setattr__(self, "root", Path(self.root))
        if self.owner_chat_id is not None and (type(self.owner_chat_id) is not int or self.owner_chat_id == 0):
            raise BridgeError("INVALID_OWNER_CHAT_ID", "owner_chat_id must be a non-zero integer or None")
        if self.owner_user_id is not None and (type(self.owner_user_id) is not int or self.owner_user_id <= 0):
            raise BridgeError("INVALID_OWNER_USER_ID", "owner_user_id must be a positive integer or None")
        if type(self.max_message_age_s) is not int or not (1 <= self.max_message_age_s <= 3600):
            raise BridgeError("INVALID_CONFIG", "max_message_age_s must be in 1..3600")
        if type(self.max_future_skew_s) is not int or not (1 <= self.max_future_skew_s <= 300):
            raise BridgeError("INVALID_CONFIG", "max_future_skew_s must be in 1..300")
        if not math.isfinite(self.rate_window_s) or self.rate_window_s <= 0:
            raise BridgeError("INVALID_CONFIG", "rate_window_s must be finite and positive")
        if type(self.max_alerts_per_window) is not int or self.max_alerts_per_window < 1:
            raise BridgeError("INVALID_CONFIG", "max_alerts_per_window must be >= 1")
        if type(self.max_commands_per_window) is not int or self.max_commands_per_window < 1:
            raise BridgeError("INVALID_CONFIG", "max_commands_per_window must be >= 1")
        if not math.isfinite(self.alert_dedupe_s) or self.alert_dedupe_s < 0:
            raise BridgeError("INVALID_CONFIG", "alert_dedupe_s must be finite and >= 0")

    @property
    def armed(self) -> bool:
        """True ONLY when both owner_chat_id and bot_token are validly configured and no disarm reason exists."""
        return (
            self.disarmed_reason is None
            and self.owner_chat_id is not None
            and bool(self.bot_token and self.bot_token.strip())
        )

    @classmethod
    def from_env(
        cls,
        root: Path | str = Path("."),
        env: Optional[Mapping[str, str]] = None,
        *,
        require_webhook_secret: bool = False,
    ) -> "BridgeConfig":
        """Build BridgeConfig from environment. Strictly DISARMED when required env vars are absent or malformed."""
        src = os.environ if env is None else env
        bot_token = _first_env(src, BOT_TOKEN_ENV_VARS)
        raw_chat = _first_env(src, OWNER_CHAT_ID_ENV_VARS)
        owner_chat_id = _parse_chat_id(raw_chat)
        webhook_secret = _first_env(src, WEBHOOK_SECRET_ENV_VARS)

        reasons: List[str] = []
        if not bot_token:
            reasons.append("MISSING_TELEGRAM_BOT_TOKEN")
        if raw_chat is None:
            reasons.append("MISSING_TELEGRAM_OWNER_CHAT_ID")
        elif owner_chat_id is None:
            reasons.append("INVALID_TELEGRAM_OWNER_CHAT_ID")
        if require_webhook_secret and not webhook_secret:
            reasons.append("MISSING_TELEGRAM_WEBHOOK_SECRET")

        return cls(
            root=Path(root),
            owner_chat_id=owner_chat_id,
            bot_token=bot_token,
            webhook_secret=webhook_secret,
            disarmed_reason=",".join(reasons) if reasons else None,
        )

    def sanitized_summary(self) -> Dict[str, Any]:
        """Diagnostic summary — NEVER exposes tokens, secrets, or raw chat IDs."""
        return {
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "armed": self.armed,
            "disarmed_reason": self.disarmed_reason,
            "owner_chat_id_configured": self.owner_chat_id is not None,
            "bot_token_configured": bool(self.bot_token),
            "webhook_secret_configured": bool(self.webhook_secret),
            "rate_window_s": self.rate_window_s,
            "max_alerts_per_window": self.max_alerts_per_window,
            "max_commands_per_window": self.max_commands_per_window,
            "managed_bots": len(ZERO_CAP_BOTS),
            "managed_desks": len(APEX_DESKS),
        }


# ---------------------------------------------------------------------------
# Filesystem containment (strictly under <root>/state/paper, forbids ARMED)
# ---------------------------------------------------------------------------
def _paper_root(root: Path) -> Path:
    return root.resolve() / "state" / "paper"


def _assert_contained(root: Path, base: Path, target: Path) -> None:
    root_res = root.resolve()
    for anc in (root_res / "state", root_res / "state" / "paper"):
        if anc.is_symlink():
            raise BridgeError("SYMLINK_FORBIDDEN", f"Refusing symlink directory: {anc.name}")
    base_res = base.resolve()
    rel = target.relative_to(base)
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise BridgeError("SYMLINK_FORBIDDEN", f"Refusing symlink component: {part}")
    try:
        target.resolve().relative_to(base_res)
    except ValueError as exc:
        raise BridgeError("PATH_TRAVERSAL_BLOCKED", "Resolved path escapes state/paper root") from exc


def _safe_paper_path(root: Path, rel_posix: str) -> Path:
    if not isinstance(rel_posix, str) or not rel_posix or "\x00" in rel_posix or "\\" in rel_posix:
        raise BridgeError("INVALID_PATH", "Malformed relative state path")
    parts = [p for p in rel_posix.split("/") if p != ""]
    if rel_posix.startswith("/") or not parts or any(p in {".", ".."} for p in parts):
        raise BridgeError("PATH_TRAVERSAL_BLOCKED", "Path traversal component rejected")
    if any(p.upper() == "ARMED" for p in parts):
        raise BridgeError("FORBIDDEN_ARMED_PATH", "Telegram kill bridge NEVER touches ARMED paths")
    base = _paper_root(root)
    target = base.joinpath(*parts)
    _assert_contained(root, base, target)
    return target


def _safe_live_flag_path(root: Path, rel_posix: str) -> Path:
    """W62 E1: resolve one of the allowlisted live flag paths, refusing anything else, ARMED, and any symlink on the way."""
    if rel_posix not in _LIVE_FLAG_ALLOWLIST:
        raise BridgeError("LIVE_FLAG_NOT_ALLOWED", "Only the allowlisted live HALT/FLATTEN flags may be written")
    parts = rel_posix.split("/")
    if any(p.upper() == "ARMED" for p in parts):
        raise BridgeError("FORBIDDEN_ARMED_PATH", "Telegram kill bridge NEVER touches ARMED paths")
    root_res = root.resolve()
    cur = root_res
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise BridgeError("SYMLINK_FORBIDDEN", f"Refusing symlink component: {part}")
    try:
        cur.resolve().relative_to((root_res / "state").resolve())
    except ValueError as exc:
        raise BridgeError("PATH_TRAVERSAL_BLOCKED", "Resolved path escapes the state root") from exc
    return cur


def _bot_id_of(token: Any) -> Optional[int]:
    """The numeric bot id prefixing a Telegram bot token (``<id>:<secret>``); None when unknown. Never the secret part."""
    m = _BOT_ID_RE.match(token) if isinstance(token, str) else None
    return int(m.group(1)) if m else None


def _watermark_reset_reason(doc: Mapping[str, Any], bot_id: Optional[int], now_s: int) -> Optional[str]:
    """None when a durable update_id watermark may be trusted, else why it is reset (W62 H-1)."""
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
    """W62 H-2 disk-full fallback: every loop only tests that a HALT/FLATTEN flag exists, and an empty file needs a directory entry
    but no data block. O_EXCL never follows a symlink nor truncates. True only when ``path`` is a regular file afterwards."""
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
    """Write a HALT/FLATTEN flag with its payload; on a write error (disk full) create it empty instead. Raises the original error
    only when the flag still does not exist, so a halt is never reported that did not happen."""
    try:
        _atomic_write_json(path, payload)
    except OSError:
        if not _create_empty_flag(path):
            raise


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd: Optional[int] = None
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


def _write_flag_preserve_existing(path: Path, payload: Mapping[str, Any]) -> str:
    """Create a flag only when absent (an existing one is PRESERVED); created empty on a write error (W62 H-2)."""
    existed = path.is_file() and not path.is_symlink()
    try:
        return _write_flag_preserve_existing_full(path, payload)
    except OSError:
        if not _create_empty_flag(path):
            raise
        return "PRESERVED" if existed else "WROTE"


def _write_flag_preserve_existing_full(path: Path, payload: Mapping[str, Any]) -> str:
    if path.is_symlink():
        raise BridgeError("SYMLINK_FORBIDDEN", "Refusing symlink flag target")
    if path.exists():
        return "PRESERVED"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd: Optional[int] = None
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
            return "PRESERVED"
        except OSError:
            try:
                fd2 = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(fd2, raw)
                    os.fsync(fd2)
                finally:
                    os.close(fd2)
                return "WROTE"
            except FileExistsError:
                return "PRESERVED"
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


def _read_regular_json(path: Path) -> Dict[str, Any]:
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


# ---------------------------------------------------------------------------
# Injectable HTTP Transport (Strict HTTPS default, zero network in tests)
# ---------------------------------------------------------------------------
TransportFn = Callable[[str, Mapping[str, Any], float], Mapping[str, Any]]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any, headers: Any, newurl: Any) -> Any:
        return None


def make_https_transport(bot_token: str) -> TransportFn:
    """Create a strict HTTPS-only Telegram Bot API transport (no redirects, no proxy hijack, scrubbed errors)."""
    if not isinstance(bot_token, str) or not bot_token.strip():
        raise BridgeError("MISSING_BOT_TOKEN", "Telegram bot token is required for HTTPS transport")
    tok = bot_token.strip()

    def _call(method: str, payload: Mapping[str, Any], timeout_s: float = 10.0) -> Mapping[str, Any]:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,48}", method):
            raise BridgeError("INVALID_API_METHOD", f"Invalid Telegram method: {method!r}")
        if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise BridgeError("INVALID_TIMEOUT", "timeout_s must be finite and positive")
        url = f"https://api.telegram.org/bot{tok}/{method}"
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                raw = resp.read(_MAX_HTTP_BYTES + 1)
        except (URLError, OSError, TimeoutError) as exc:
            raise BridgeError(
                "TELEGRAM_TRANSPORT_ERROR",
                scrub_text(f"Telegram API {method} failed: {exc}", extra_secrets=(tok,)),
            ) from None
        if len(raw) > _MAX_HTTP_BYTES:
            raise BridgeError("TELEGRAM_OVERSIZED_RESPONSE", "Telegram response exceeded 1 MiB")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_dup_keys, parse_constant=_reject_nonfinite)
        except Exception:
            raise BridgeError("TELEGRAM_INVALID_JSON", "Telegram returned malformed JSON") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            desc = scrub_text(data.get("description", "unknown error") if isinstance(data, dict) else "invalid", extra_secrets=(tok,))
            raise BridgeError("TELEGRAM_API_ERROR", f"Telegram API {method} rejected: {desc}")
        return data

    return _call


# ---------------------------------------------------------------------------
# Sliding-Window Rate Limiter
# ---------------------------------------------------------------------------
class SlidingWindowLimiter:
    def __init__(self, max_events: int, window_s: float) -> None:
        self.max_events = max(1, int(max_events))
        self.window_s = float(window_s)
        self._stamps: Deque[float] = deque()

    def allow(self, now_s: float) -> bool:
        cutoff = now_s - self.window_s
        while self._stamps and self._stamps[0] <= cutoff:
            self._stamps.popleft()
        if len(self._stamps) >= self.max_events:
            return False
        self._stamps.append(now_s)
        return True

    def remaining(self, now_s: float) -> int:
        cutoff = now_s - self.window_s
        while self._stamps and self._stamps[0] <= cutoff:
            self._stamps.popleft()
        return max(0, self.max_events - len(self._stamps))


# ---------------------------------------------------------------------------
# Result Models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BridgeResult:
    ok: bool
    code: str
    authorized: bool
    command: Optional[str]
    update_id: Optional[int]
    reply_text: Optional[str]
    written_paths: Tuple[str, ...] = ()
    details: Mapping[str, Any] = ()  # type: ignore[assignment]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "authorized": self.authorized,
            "command": self.command,
            "update_id": self.update_id,
            "reply_text": self.reply_text,
            "written_paths": list(self.written_paths),
            "details": dict(self.details) if isinstance(self.details, Mapping) else {},
        }


@dataclass(frozen=True)
class AlertDispatchResult:
    ok: bool
    code: str
    sent: bool
    rate_limited: bool = False
    deduped: bool = False
    message_id: Optional[int] = None
    scrubbed_text: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "sent": self.sent,
            "rate_limited": self.rate_limited,
            "deduped": self.deduped,
            "message_id": self.message_id,
            "scrubbed_text": self.scrubbed_text,
        }


# ---------------------------------------------------------------------------
# Production Telegram Alert Dispatcher + Emergency Kill-Switch Bridge
# ---------------------------------------------------------------------------
class TelegramKillBridge:
    """Owner-authenticated Telegram alert dispatcher and emergency kill-switch bridge."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        transport: Optional[TransportFn] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(config, BridgeConfig):
            raise BridgeError("INVALID_CONFIG", "Expected BridgeConfig instance")
        self.config = config
        self._transport = transport
        self._clock = clock
        self._extra_secrets: Tuple[str, ...] = tuple(
            s for s in (config.bot_token, config.webhook_secret) if isinstance(s, str) and s.strip()
        )
        self._alert_limiter = SlidingWindowLimiter(config.max_alerts_per_window, config.rate_window_s)
        self._cmd_limiter = SlidingWindowLimiter(config.max_commands_per_window, config.rate_window_s)
        self._dedupe_at: Dict[str, float] = {}

        self._replay_path = _safe_paper_path(config.root, "telegram_kill_bridge/replay_state.json")
        self._audit_path = _safe_paper_path(config.root, "telegram_kill_bridge/audit.jsonl")
        self._global_halt_path = _safe_paper_path(config.root, "GLOBAL_HALT")
        self._global_flatten_path = _safe_paper_path(config.root, "GLOBAL_FLATTEN")
        self._bot_id: Optional[int] = _bot_id_of(config.bot_token)

    def _scrub(self, text: Any) -> str:
        return scrub_text(text, extra_secrets=self._extra_secrets)

    def _append_audit(self, event: Mapping[str, Any]) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            clean = {str(k): self._scrub(v) if isinstance(v, str) else v for k, v in event.items()}
            line = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n"
            with self._audit_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    # --- constant-time authentication checks ---
    def verify_secret_token(self, provided_token: Optional[str]) -> bool:
        """Constant-time hmac.compare_digest check against configured webhook/bridge secret."""
        expected = self.config.webhook_secret
        if not expected:
            return True
        if not isinstance(provided_token, str) or not provided_token:
            return False
        return hmac.compare_digest(provided_token.encode("utf-8"), expected.encode("utf-8"))

    def verify_bot_token(self, provided_token: Optional[str]) -> bool:
        """Constant-time hmac.compare_digest check against configured bot token."""
        expected = self.config.bot_token
        if not expected or not isinstance(provided_token, str) or not provided_token:
            return False
        return hmac.compare_digest(provided_token.encode("utf-8"), expected.encode("utf-8"))

    def verify_owner_message(self, message: Mapping[str, Any]) -> bool:
        """Strictly verify message.chat.id == TELEGRAM_OWNER_CHAT_ID using constant-time hmac.compare_digest."""
        if self.config.owner_chat_id is None:
            return False
        chat = message.get("chat")
        if not isinstance(chat, Mapping):
            return False
        chat_id = chat.get("id")
        if type(chat_id) is not int or chat_id == 0:
            return False
        if not hmac.compare_digest(str(chat_id).encode("ascii"), str(self.config.owner_chat_id).encode("ascii")):
            return False
        if self.config.owner_user_id is not None:
            sender = message.get("from")
            if not isinstance(sender, Mapping):
                return False
            uid = sender.get("id")
            if type(uid) is not int or not hmac.compare_digest(
                str(uid).encode("ascii"), str(self.config.owner_user_id).encode("ascii")
            ):
                return False
        return True

    def _require_transport(self) -> TransportFn:
        if not self.config.armed:
            raise BridgeError("BRIDGE_DISARMED", f"Telegram bridge is disarmed ({self.config.disarmed_reason})")
        if self._transport is not None:
            return self._transport
        assert self.config.bot_token is not None
        self._transport = make_https_transport(self.config.bot_token)
        return self._transport

    # --- durable anti-replay ---
    def _load_last_update_id(self, now_s: int) -> Tuple[int, bool]:
        """(last_update_id, healthy). A watermark from another bot token, undated or older than WATERMARK_MAX_AGE_S is reset to
        (-1, True) and audited (W62 H-1)."""
        if not self._replay_path.exists():
            return -1, True
        try:
            doc = _read_regular_json(self._replay_path)
            val = doc.get("last_update_id")
            if type(val) is not int or val < -1:
                return -1, False
        except Exception:
            return -1, False
        reason = _watermark_reset_reason(doc, self._bot_id, now_s)
        if reason is not None:
            if val >= 0:
                self._append_audit({"at": _utc_iso(now_s), "code": "REPLAY_WATERMARK_RESET", "reason": reason, "last_update_id": val})
            return -1, True
        return val, True

    def _save_last_update_id(self, update_id: int, now_s: int) -> None:
        _atomic_write_json(
            self._replay_path,
            {
                "schema": "apex.ops.telegram_kill_bridge.replay.v1",
                "last_update_id": update_id,
                "bot_id": self._bot_id,
                "updated_at_s": now_s,
                "updated_at_utc": _utc_iso(now_s),
            },
        )

    # --- outbound alert dispatcher ---
    def dispatch_alert(
        self,
        severity: str,
        topic: str,
        title: str,
        body: str,
        *,
        alert_key: Optional[str] = None,
        now_s: Optional[float] = None,
        timeout_s: float = 10.0,
    ) -> AlertDispatchResult:
        """Send a secret-scrubbed, rate-limited alert strictly to TELEGRAM_OWNER_CHAT_ID."""
        now = float(self._clock() if now_s is None else now_s)
        sev = str(severity or "INFO").strip().upper()
        if sev not in {"INFO", "WARN", "CRITICAL"}:
            sev = "INFO"

        if not self.config.armed or self.config.owner_chat_id is None:
            self._append_audit({"at": _utc_iso(int(now)), "event": "alert_blocked", "code": "BRIDGE_DISARMED", "topic": str(topic)[:32]})
            return AlertDispatchResult(ok=False, code="BRIDGE_DISARMED", sent=False)

        key = (alert_key or f"{sev}:{topic}:{title}")[:120]
        last_sent = self._dedupe_at.get(key)
        if sev != "CRITICAL" and last_sent is not None and (now - last_sent) < self.config.alert_dedupe_s:
            return AlertDispatchResult(ok=True, code="ALERT_DEDUPED", sent=False, deduped=True)

        if sev != "CRITICAL" and not self._alert_limiter.allow(now):
            self._append_audit({"at": _utc_iso(int(now)), "event": "alert_rate_limited", "topic": str(topic)[:32]})
            return AlertDispatchResult(ok=False, code="RATE_LIMITED", sent=False, rate_limited=True)

        text = self._scrub(f"[APEX {sev}] ({topic}) {title}\n{body}")[:3900]
        try:
            call = self._require_transport()
            resp = call(
                "sendMessage",
                {
                    "chat_id": self.config.owner_chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
                timeout_s,
            )
        except Exception as exc:
            self._append_audit({"at": _utc_iso(int(now)), "event": "alert_send_failed", "detail": self._scrub(exc)})
            return AlertDispatchResult(ok=False, code="SEND_FAILED", sent=False, scrubbed_text=text)

        self._dedupe_at[key] = now
        msg_id = None
        if isinstance(resp, Mapping) and isinstance(resp.get("result"), Mapping):
            raw_mid = resp["result"].get("message_id")
            if type(raw_mid) is int:
                msg_id = raw_mid
        self._append_audit({"at": _utc_iso(int(now)), "event": "alert_sent", "severity": sev, "topic": str(topic)[:32], "message_id": msg_id})
        return AlertDispatchResult(ok=True, code="ALERT_SENT", sent=True, message_id=msg_id, scrubbed_text=text)

    # --- flag payloads & emergency actions ---
    def _flag_payload(self, *, marker: str, scope: str, update_id: int, now_s: int) -> Dict[str, Any]:
        return {
            "marker": marker,
            "schema": "apex.kill_bridge.flag.v1",
            "source": "telegram_kill_bridge",
            "scope": scope,
            "triggered_at_utc": _utc_iso(now_s),
            "triggered_at_s": now_s,
            "update_id": update_id,
        }

    def _write_mev_family_halts(self, *, scope_prefix: str, update_id: int, now_s: int) -> Tuple[List[str], int, int]:
        """Write every ``MEV_FAMILY_HALT_TARGETS`` flag (existing files preserved); returns (paths, wrote, preserved)."""
        written: List[str] = []
        wrote = 0
        preserved = 0
        for tid, rel in MEV_FAMILY_HALT_TARGETS.items():
            p = _safe_paper_path(self.config.root, rel)
            outcome = _write_flag_preserve_existing(
                p,
                self._flag_payload(marker=HALT_MARKER, scope=f"{scope_prefix}:{tid}", update_id=update_id, now_s=now_s),
            )
            written.append(f"state/paper/{rel}")
            wrote += 1 if outcome == "WROTE" else 0
            preserved += 1 if outcome == "PRESERVED" else 0
        return written, wrote, preserved

    def _write_live_flags(self, flags: Mapping[str, str], *, marker: str, scope: str, update_id: int,
                          now_s: int) -> Tuple[List[str], int, int, List[str], Dict[str, str]]:
        """W62 E1: create the live loops' own allowlisted flags, create-only. A loop whose folder does not exist on this host is
        NOT_DEPLOYED (nothing created); an error is FAILED and never reported as halted. Returns (written, wrote, preserved, reply
        lines, {path: outcome})."""
        written: List[str] = []
        wrote = preserved = 0
        lines: List[str] = []
        outcomes: Dict[str, str] = {}
        for label, rel in flags.items():
            try:
                p = _safe_live_flag_path(self.config.root, rel)
                if not p.parent.is_dir():
                    outcome = "NOT_DEPLOYED"
                else:
                    outcome = _write_flag_preserve_existing(
                        p, self._flag_payload(marker=marker, scope=scope, update_id=update_id, now_s=now_s))
            except Exception as exc:
                outcome = "FAILED"
                self._append_audit({"at": _utc_iso(now_s), "code": "LIVE_FLAG_WRITE_FAILED", "path": rel, "error": type(exc).__name__})
            if outcome in {"WROTE", "PRESERVED"}:
                written.append(rel)
                wrote += 1 if outcome == "WROTE" else 0
                preserved += 1 if outcome == "PRESERVED" else 0
            outcomes[rel] = outcome
            lines.append(f"- {label} ({rel}): {outcome.replace('_', ' ')}")
        return written, wrote, preserved, lines, outcomes

    def _exec_halt(self, args: Sequence[str], *, update_id: int, now_s: int) -> BridgeResult:
        if not args or (len(args) == 1 and args[0].strip().lower() == "all"):
            _write_flag_json(
                self._global_halt_path,
                self._flag_payload(marker=HALT_MARKER, scope="GLOBAL_ALL", update_id=update_id, now_s=now_s),
            )
            written: List[str] = ["state/paper/GLOBAL_HALT"]
            wrote = 1
            preserved = 0
            for tid, rel in MANAGED_HALT_TARGETS.items():
                p = _safe_paper_path(self.config.root, rel)
                outcome = _write_flag_preserve_existing(
                    p,
                    self._flag_payload(marker=HALT_MARKER, scope=f"PROPAGATED:{tid}", update_id=update_id, now_s=now_s),
                )
                written.append(f"state/paper/{rel}")
                wrote += 1 if outcome == "WROTE" else 0
                preserved += 1 if outcome == "PRESERVED" else 0
            # Also halt the Wave 58 MEV-family sleeves (v3 fast/Felix keepers, v2.5 Felix keeper, Atom OEV solver) + legacy v3 path
            mev_written, mev_wrote, mev_preserved = self._write_mev_family_halts(
                scope_prefix="PROPAGATED", update_id=update_id, now_s=now_s,
            )
            written.extend(mev_written)
            wrote += mev_wrote
            preserved += mev_preserved
            live_written, live_wrote, live_preserved, live_lines, live = self._write_live_flags(
                LIVE_HALT_FLAGS, marker=HALT_MARKER, scope="GLOBAL_ALL", update_id=update_id, now_s=now_s)
            written.extend(live_written)
            wrote += live_wrote
            preserved += live_preserved
            failed = any(v == "FAILED" for v in live.values())
            all_live = not failed and any(v in {"WROTE", "PRESERVED"} for v in live.values())   # every loop deployed here got its flag

            reply = self._scrub(
                (f"APEX GLOBAL HALT INCOMPLETE ({_utc_iso(now_s)})\n" if failed else f"APEX GLOBAL HALT ACTIVE ({_utc_iso(now_s)})\n")
                + f"- GLOBAL_HALT: WRITTEN\n"
                f"- Desks halted: {len(APEX_DESKS)}/{len(APEX_DESKS)} + carry_exec\n"
                f"- Zero-cap bots halted: {len(ZERO_CAP_BOTS)}/{len(ZERO_CAP_BOTS)} (incl. mev_bot v2.5/v3/Felix/Atom)\n"
                + "".join(line + "\n" for line in live_lines)
                + f"- Newly written: {wrote}, existing preserved: {preserved}\n"
                f"- {LIVE_SCOPE_NOTE if all_live else GLOBAL_HALT_SCOPE_NOTE}"
            )
            return BridgeResult(
                ok=not failed,
                code="HALT_WRITE_FAILED" if failed else "GLOBAL_HALT_WRITTEN",
                authorized=True,
                command="/halt all",
                update_id=update_id,
                reply_text=reply,
                written_paths=tuple(written),
                details={"global_halt_active": True, "wrote": wrote, "preserved": preserved, "live_flags": live},
            )

        if len(args) != 1:
            return BridgeResult(
                ok=False, code="INVALID_TARGET", authorized=True, command="/halt", update_id=update_id,
                reply_text="HALT REJECTED: usage /halt [all|<desk_or_bot_id>].",
            )
        cand = args[0].strip().lower()
        if not _TARGET_ID_RE.fullmatch(cand) or cand not in MANAGED_HALT_TARGETS:
            return BridgeResult(
                ok=False, code="INVALID_TARGET", authorized=True, command="/halt", update_id=update_id,
                reply_text="HALT REJECTED: unknown or disallowed target id.",
            )
        rel = MANAGED_HALT_TARGETS[cand]
        p = _safe_paper_path(self.config.root, rel)
        _write_flag_json(p, self._flag_payload(marker=HALT_MARKER, scope=f"TARGET:{cand}", update_id=update_id, now_s=now_s))
        written = [f"state/paper/{rel}"]
        if cand == "mev_bot":
            written.extend(self._write_mev_family_halts(scope_prefix="TARGET", update_id=update_id, now_s=now_s)[0])
        return BridgeResult(
            ok=True,
            code="TARGET_HALT_WRITTEN",
            authorized=True,
            command=f"/halt {cand}",
            update_id=update_id,
            reply_text=self._scrub(
                f"APEX TARGET HALT ACTIVE ({_utc_iso(now_s)}): {cand} -> HALTED\n"
                f"- {HALT_SCOPE_DISCLAIMER}"
            ),
            written_paths=tuple(written),
            details={"target": cand, "halted": True},
        )

    def _exec_flatten(self, args: Sequence[str], *, update_id: int, now_s: int) -> BridgeResult:
        """Write paper/ops HALT + FLATTEN flags strictly under state/paper (never touches ARMED or signs orders)."""
        if not args or (len(args) == 1 and args[0].strip().lower() == "all"):
            _write_flag_json(
                self._global_halt_path,
                self._flag_payload(marker=HALT_MARKER, scope="FLATTEN_GLOBAL_HALT", update_id=update_id, now_s=now_s),
            )
            _write_flag_json(
                self._global_flatten_path,
                self._flag_payload(marker=FLATTEN_MARKER, scope="GLOBAL_FLATTEN", update_id=update_id, now_s=now_s),
            )
            written: List[str] = ["state/paper/GLOBAL_HALT", "state/paper/GLOBAL_FLATTEN"]
            for tid, rel in MANAGED_FLATTEN_TARGETS.items():
                p = _safe_paper_path(self.config.root, rel)
                _write_flag_preserve_existing(
                    p,
                    self._flag_payload(marker=FLATTEN_MARKER, scope=f"FLATTEN:{tid}", update_id=update_id, now_s=now_s),
                )
                written.append(f"state/paper/{rel}")
            # W62 E1: the mainnet book's FLATTEN first (its closes still go under HALT), then the live HALTs
            live_written, _, _, live_lines, live = self._write_live_flags(
                LIVE_FLATTEN_FLAGS, marker=FLATTEN_MARKER, scope="GLOBAL_FLATTEN", update_id=update_id, now_s=now_s)
            more_written, _, _, more_lines, more = self._write_live_flags(
                LIVE_HALT_FLAGS, marker=HALT_MARKER, scope="FLATTEN_GLOBAL_HALT", update_id=update_id, now_s=now_s)
            written.extend(live_written + more_written)
            live.update(more)
            failed = any(v == "FAILED" for v in live.values())
            all_live = not failed and any(v in {"WROTE", "PRESERVED"} for v in live.values())   # every loop deployed here got its flag
            reply = self._scrub(
                (f"APEX EMERGENCY FLATTEN INCOMPLETE ({_utc_iso(now_s)})\n" if failed else f"APEX EMERGENCY FLATTEN REQUESTED ({_utc_iso(now_s)})\n")
                + f"- GLOBAL_HALT + GLOBAL_FLATTEN: WRITTEN\n"
                f"- Targets flagged: {len(MANAGED_FLATTEN_TARGETS)} desks/carry\n"
                + "".join(line + "\n" for line in live_lines + more_lines)
                + (f"- {LIVE_SCOPE_NOTE}" if all_live else
                   "- Note: a live loop not flagged here needs Control Center owner action or HL API wallet revocation.")
            )
            return BridgeResult(
                ok=not failed,
                code="HALT_WRITE_FAILED" if failed else "GLOBAL_FLATTEN_WRITTEN",
                authorized=True,
                command="/flatten all",
                update_id=update_id,
                reply_text=reply,
                written_paths=tuple(written),
                details={"global_flatten_active": True, "targets_count": len(MANAGED_FLATTEN_TARGETS), "live_flags": live},
            )

        if len(args) != 1:
            return BridgeResult(
                ok=False, code="INVALID_TARGET", authorized=True, command="/flatten", update_id=update_id,
                reply_text="FLATTEN REJECTED: usage /flatten [all|<desk_id|carry_exec>].",
            )
        cand = args[0].strip().lower()
        if not _TARGET_ID_RE.fullmatch(cand) or cand not in MANAGED_FLATTEN_TARGETS:
            return BridgeResult(
                ok=False, code="INVALID_TARGET", authorized=True, command="/flatten", update_id=update_id,
                reply_text="FLATTEN REJECTED: unknown or disallowed flatten target id.",
            )
        rel = MANAGED_FLATTEN_TARGETS[cand]
        p = _safe_paper_path(self.config.root, rel)
        _write_flag_json(p, self._flag_payload(marker=FLATTEN_MARKER, scope=f"FLATTEN:{cand}", update_id=update_id, now_s=now_s))
        return BridgeResult(
            ok=True,
            code="TARGET_FLATTEN_WRITTEN",
            authorized=True,
            command=f"/flatten {cand}",
            update_id=update_id,
            reply_text=self._scrub(f"APEX TARGET FLATTEN ACTIVE ({_utc_iso(now_s)}): {cand} -> FLATTEN WRITTEN"),
            written_paths=(f"state/paper/{rel}",),
            details={"target": cand, "flatten": True},
        )

    def _exec_kill_bots(self, args: Sequence[str], *, update_id: int, now_s: int) -> BridgeResult:
        """Halt all 11/11 zero-cap bots (mev_bot v2.5/v3 + 10 standalone bots) or one allowlisted bot."""
        if not args or (len(args) == 1 and args[0].strip().lower() == "all"):
            _write_flag_json(
                self._global_halt_path,
                self._flag_payload(marker=HALT_MARKER, scope="KILL_BOTS_ALL", update_id=update_id, now_s=now_s),
            )
            written: List[str] = ["state/paper/GLOBAL_HALT"]
            wrote = 1
            preserved = 0
            for bot in ZERO_CAP_BOTS:
                rel = f"{bot}/HALT"
                p = _safe_paper_path(self.config.root, rel)
                outcome = _write_flag_preserve_existing(
                    p,
                    self._flag_payload(marker=HALT_MARKER, scope=f"KILL_BOT:{bot}", update_id=update_id, now_s=now_s),
                )
                written.append(f"state/paper/{rel}")
                wrote += 1 if outcome == "WROTE" else 0
                preserved += 1 if outcome == "PRESERVED" else 0
            mev_written, mev_wrote, mev_preserved = self._write_mev_family_halts(
                scope_prefix="KILL_BOT", update_id=update_id, now_s=now_s,
            )
            written.extend(mev_written)
            wrote += mev_wrote
            preserved += mev_preserved

            reply = self._scrub(
                f"APEX ZERO-CAP FLEET KILLED ({_utc_iso(now_s)})\n"
                f"- Bots halted: {len(ZERO_CAP_BOTS)}/{len(ZERO_CAP_BOTS)} (mev_bot v2.5/v3/Felix/Atom + 10 standalone)\n"
                f"- GLOBAL_HALT: WRITTEN\n"
                f"- Newly written: {wrote}, existing preserved: {preserved}"
            )
            return BridgeResult(
                ok=True,
                code="BOTS_KILLED",
                authorized=True,
                command="/kill_bots all",
                update_id=update_id,
                reply_text=reply,
                written_paths=tuple(written),
                details={"bots_halted": len(ZERO_CAP_BOTS), "bots_total": len(ZERO_CAP_BOTS), "wrote": wrote, "preserved": preserved},
            )

        if len(args) != 1:
            return BridgeResult(
                ok=False, code="INVALID_BOT_ID", authorized=True, command="/kill_bots", update_id=update_id,
                reply_text="KILL_BOTS REJECTED: usage /kill_bots [all|<bot_id>].",
            )
        cand = args[0].strip().lower()
        if not _TARGET_ID_RE.fullmatch(cand) or cand not in ZERO_CAP_BOTS:
            return BridgeResult(
                ok=False, code="INVALID_BOT_ID", authorized=True, command="/kill_bots", update_id=update_id,
                reply_text=f"KILL_BOTS REJECTED: unknown bot_id. Valid: {', '.join(ZERO_CAP_BOTS)}.",
            )
        rel = f"{cand}/HALT"
        p = _safe_paper_path(self.config.root, rel)
        _write_flag_json(p, self._flag_payload(marker=HALT_MARKER, scope=f"KILL_BOT:{cand}", update_id=update_id, now_s=now_s))
        written = [f"state/paper/{rel}"]
        if cand == "mev_bot":
            written.extend(self._write_mev_family_halts(scope_prefix="KILL_BOT", update_id=update_id, now_s=now_s)[0])
        return BridgeResult(
            ok=True,
            code="BOT_KILLED",
            authorized=True,
            command=f"/kill_bots {cand}",
            update_id=update_id,
            reply_text=self._scrub(f"APEX BOT KILLED ({_utc_iso(now_s)}): {cand} -> HALTED"),
            written_paths=tuple(written),
            details={"bot_id": cand, "halted": True},
        )

    def _exec_status(self, *, update_id: int, now_s: int) -> BridgeResult:
        snap = KS.snapshot(self.config.root, now=datetime.fromtimestamp(now_s, tz=timezone.utc))
        mn = snap["mainnet"]
        ce = snap["carry_exec"]
        zc = snap["zero_cap_bots"]
        uni = snap["unified"]
        lines = [
            f"APEX UNIFIED KILL STATUS ({uni['as_of_utc']})",
            f"- Overall severity: {uni['overall_severity'].upper()} | Fail-closed unknown: {'YES' if uni['fail_closed_unknown'] else 'NO'}",
            f"- Mainnet: {'ARMED' if mn['armed'] else 'DISARMED'} | HALT={mn['halt']['status']} | FLATTEN={mn['flatten']['status']} | {mn['summary']}",
            f"- Carry exec: {ce['state'].upper()} | prod_armed={'YES' if ce['armed'] else 'NO'} | halt={'YES' if ce['halt_active'] else 'NO'} | flatten={'YES' if ce['flatten_active'] else 'NO'}",
            f"- Zero-cap bots: {zc['halted_count']}/{zc['total']} halted | {zc['running_count']} running | {zc['unknown_count']} unknown | GLOBAL_HALT={'ACTIVE' if zc['global_halt_active'] else 'INACTIVE'}",
        ]
        if uni["unknown_targets"]:
            lines.append(f"- Unknown fail-closed targets: {', '.join(uni['unknown_targets'][:8])}")
        return BridgeResult(
            ok=True,
            code="STATUS_OK",
            authorized=True,
            command="/status",
            update_id=update_id,
            reply_text=self._scrub("\n".join(lines)),
            details={"unified": uni, "zero_cap_bots_total": zc["total"], "zero_cap_bots_halted": zc["halted_count"]},
        )

    # --- main update handler ---
    def handle_update(
        self,
        update: Mapping[str, Any],
        *,
        secret_token: Optional[str] = None,
        now_s: Optional[int] = None,
    ) -> BridgeResult:
        """Process one Telegram Update fail-closed: Armed -> Secret Token -> Owner Chat -> Freshness -> Replay -> Rate -> Dispatch."""
        now = int(self._clock() if now_s is None else now_s)
        if not self.config.armed:
            self._append_audit({"at": _utc_iso(now), "code": "BRIDGE_DISARMED"})
            return BridgeResult(ok=False, code="BRIDGE_DISARMED", authorized=False, command=None, update_id=None, reply_text=None)

        if not self.verify_secret_token(secret_token):
            self._append_audit({"at": _utc_iso(now), "code": "INVALID_SECRET_TOKEN"})
            return BridgeResult(ok=False, code="INVALID_SECRET_TOKEN", authorized=False, command=None, update_id=None, reply_text=None)

        if not isinstance(update, Mapping):
            self._append_audit({"at": _utc_iso(now), "code": "MALFORMED_UPDATE"})
            return BridgeResult(ok=False, code="MALFORMED_UPDATE", authorized=False, command=None, update_id=None, reply_text=None)

        update_id = update.get("update_id")
        if type(update_id) is not int or update_id < 0:
            self._append_audit({"at": _utc_iso(now), "code": "INVALID_UPDATE_ID"})
            return BridgeResult(ok=False, code="INVALID_UPDATE_ID", authorized=False, command=None, update_id=None, reply_text=None)

        message = update.get("message")
        if not isinstance(message, Mapping):
            self._append_audit({"at": _utc_iso(now), "code": "UNSUPPORTED_UPDATE_TYPE", "update_id": update_id})
            return BridgeResult(ok=False, code="UNSUPPORTED_UPDATE_TYPE", authorized=False, command=None, update_id=update_id, reply_text=None)

        # Constant-time owner check BEFORE replay state touch (prevents unauth DoS and zero info leak)
        if not self.verify_owner_message(message):
            self._append_audit({"at": _utc_iso(now), "code": "AUTH_DENIED", "update_id": update_id})
            return BridgeResult(ok=False, code="AUTH_DENIED", authorized=False, command=None, update_id=update_id, reply_text=None)

        msg_date = message.get("date")
        if type(msg_date) is not int or msg_date <= 0:
            return BridgeResult(ok=False, code="INVALID_MESSAGE_DATE", authorized=True, command=None, update_id=update_id, reply_text=None)
        if now - msg_date > self.config.max_message_age_s:
            return BridgeResult(
                ok=False, code="STALE_MESSAGE", authorized=True, command=None, update_id=update_id,
                reply_text=f"REJECTED: stale message ({now - msg_date}s > {self.config.max_message_age_s}s).",
            )
        if msg_date - now > self.config.max_future_skew_s:
            return BridgeResult(
                ok=False, code="FUTURE_MESSAGE", authorized=True, command=None, update_id=update_id,
                reply_text="REJECTED: future-dated message outside clock skew.",
            )

        raw_text = message.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return BridgeResult(ok=False, code="EMPTY_COMMAND", authorized=True, command=None, update_id=update_id, reply_text=None)
        parts = raw_text.strip().split()
        m_cmd = _CMD_TOKEN_RE.fullmatch(parts[0])
        if not m_cmd:
            return BridgeResult(
                ok=False, code="UNKNOWN_COMMAND", authorized=True, command=None, update_id=update_id,
                reply_text="Unknown command. Supported: /halt, /flatten, /kill_bots, /status.",
            )
        cmd = m_cmd.group(1).lower()
        args = parts[1:]
        is_risk_reduction = cmd in {"/halt", "/flatten", "/kill_bots"}

        # Durable anti-replay. Never blocks emergency risk reduction (W62 H-1): a corrupt file, a watermark from another bot token or
        # Telegram's week-idle random id reset must not swallow the owner's /halt; a repeated HALT/FLATTEN only re-asserts flags.
        last_uid, replay_healthy = self._load_last_update_id(now)
        if not replay_healthy:
            if not is_risk_reduction:
                return BridgeResult(
                    ok=False, code="REPLAY_STATE_CORRUPT", authorized=True, command=cmd, update_id=update_id,
                    reply_text="FAILED CLOSED: anti-replay state file unreadable.",
                )
        elif update_id <= last_uid and is_risk_reduction:
            self._append_audit({"at": _utc_iso(now), "code": "REPLAY_UPDATE_ID_RISK_REDUCTION_ALLOWED", "command": cmd,
                                "update_id": update_id, "last_update_id": last_uid})
        elif update_id <= last_uid:
            return BridgeResult(
                ok=False, code="REPLAY_UPDATE_ID", authorized=True, command=cmd, update_id=update_id,
                reply_text="REJECTED: replayed update_id.",
            )

        # Rate-limit non-emergency commands only (risk reduction is NEVER rate-limited)
        if not is_risk_reduction and not self._cmd_limiter.allow(float(now)):
            self._append_audit({"at": _utc_iso(now), "code": "RATE_LIMITED", "command": cmd, "update_id": update_id})
            return BridgeResult(
                ok=False, code="RATE_LIMITED", authorized=True, command=cmd, update_id=update_id,
                reply_text="RATE LIMITED: slow down non-emergency commands (emergency /halt, /flatten, /kill_bots remain unthrottled).",
            )

        try:
            self._save_last_update_id(max(update_id, last_uid), now)
        except OSError:
            if not is_risk_reduction:
                return BridgeResult(
                    ok=False, code="REPLAY_PERSIST_ERROR", authorized=True, command=cmd, update_id=update_id,
                    reply_text="FAILED CLOSED: could not persist anti-replay state.",
                )

        if cmd in {"/arm", "/arm_mainnet", "/arm_live", "/deploy", "/order"}:
            res = BridgeResult(
                ok=False, code="COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET", authorized=True, command=cmd, update_id=update_id,
                reply_text="FORBIDDEN: Telegram kill bridge NEVER arms mainnet or places orders.",
            )
        elif cmd in {"/unhalt", "/resume", "/clear_halt"}:
            res = BridgeResult(
                ok=False, code="UNHALT_REQUIRES_LOCAL_OPERATOR", authorized=True, command=cmd, update_id=update_id,
                reply_text="REFUSED: clearing HALT requires local operator intervention.",
            )
        elif cmd == "/halt":
            res = self._exec_halt(args, update_id=update_id, now_s=now)
        elif cmd == "/flatten":
            res = self._exec_flatten(args, update_id=update_id, now_s=now)
        elif cmd == "/kill_bots":
            res = self._exec_kill_bots(args, update_id=update_id, now_s=now)
        elif cmd == "/status":
            res = self._exec_status(update_id=update_id, now_s=now)
        else:
            res = BridgeResult(
                ok=False, code="UNKNOWN_COMMAND", authorized=True, command=cmd, update_id=update_id,
                reply_text="Unknown command. Supported: /halt, /flatten, /kill_bots, /status.",
            )

        self._append_audit({
            "at": _utc_iso(now),
            "code": res.code,
            "ok": res.ok,
            "command": res.command,
            "update_id": update_id,
            "written_count": len(res.written_paths),
        })
        return res

    def poll_once(
        self,
        *,
        secret_token: Optional[str] = None,
        now_s: Optional[int] = None,
        timeout_s: float = 10.0,
    ) -> List[BridgeResult]:
        """Poll updates once via injectable transport, execute commands, and reply ONLY to verified owner."""
        if not self.config.armed or self.config.owner_chat_id is None:
            raise BridgeError("BRIDGE_DISARMED", f"Telegram bridge is disarmed ({self.config.disarmed_reason})")
        now = int(self._clock() if now_s is None else now_s)
        call = self._require_transport()
        last_uid, healthy = self._load_last_update_id(now)   # foreign/stale watermarks are reset: never seed a high offset (W62 H-1)
        offset = (last_uid + 1) if (healthy and last_uid >= 0) else 0
        resp = call("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message"]}, timeout_s)
        updates = resp.get("result") if isinstance(resp, Mapping) else None
        if not isinstance(updates, list):
            raise BridgeError("INVALID_GET_UPDATES_RESULT", "Telegram getUpdates result must be a list")
        eff_secret = self.config.webhook_secret if secret_token is None else secret_token
        results: List[BridgeResult] = []
        for upd in updates:
            res = self.handle_update(upd, secret_token=eff_secret, now_s=now)
            results.append(res)
            if res.authorized and res.reply_text:
                call(
                    "sendMessage",
                    {
                        "chat_id": self.config.owner_chat_id,
                        "text": self._scrub(res.reply_text)[:3900],
                        "disable_web_page_preview": True,
                    },
                    timeout_s,
                )
        return results
