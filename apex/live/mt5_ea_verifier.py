"""Wave 53-2: contract auditor and bridge-protocol simulator for the IC Markets MT5 file-bridge EA (apex/live/mt5_ea/ApexLiveBridgeEA.mq5).

What it is. Two offline tools for the EA side of Mt5BridgeTransport (apex/live/deribit_mt5_pred_transports.py):
  verify_mql5_ea_contract(ea_path)  reads the .mq5 source (comments stripped, so a guard written only in a comment does not count) and
                                    checks every safety invariant the owner relies on: disarmed / micro-canary input defaults, every
                                    opening gate as its exact statement, no #define of an input and no conditional compilation, the
                                    SHA-256 digest check, expiry, idempotency before any OrderSend (by the order that carried the comment,
                                    never by summing deals), reductions processed before openings, the reduce-only never-open-or-flip
                                    guards on hedging AND netting, the reduce path never consulting an opening gate, IOC-first fills for
                                    reductions, the mandatory stop loss, GLOBAL_HALT, atomic FileMove writes, fail-closed clocks, no
                                    WebRequest / sockets / notifications / DLL imports / URLs / secrets, and the JSON keys, folder names,
                                    schema and retcodes against the REAL transport (read from it, not copied).
  simulate_ea_cycle(bridge_dir, s)  runs one OnTimer of the EA's state machine in exact Decimal against a simulated MT5 terminal: the same
                                    steps, order and reason codes, on the files the real transport writes. Its acks are read back by the
                                    real Mt5BridgeTransport.lookup, so the two ends are tested against each other, byte for byte.

It places no order and opens no socket: the "terminal" is a Mt5SimState in memory. No live entry point imports this module, so
LIVE_ORDER_CAPABLE is False (tests/test_live_reachability.py). The EA itself ships disarmed (InpLiveArmed = false); arming it, and
building the transport for a REAL account, are the owner's decisions alone.

Server semantics the simulator models on purpose (not the EA's wishes): a hedging server refuses a close of a position ticket that is
gone (10036); a netting server may ignore MqlTradeRequest.position, so a reduction racing a stop-loss on a netting account can open the
other way. That is why the README requires a HEDGING account for strict ticket enforcement.

Clocks. The EA compares created_ms / expires_ms (stamped by the transport on this PC's clock) with TimeGMT(), the same PC clock, at
one-second resolution: it reads "now" as the END of the current second for expiry (never fresher than it is). The simulator does the
same with Mt5SimState.now_ms. Venue time (tick time_msc) is reported separately and never compared with either.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from . import deribit_mt5_pred_transports as T

LIVE_ORDER_CAPABLE = False             # offline auditor + simulator; nothing here reaches a venue
EXECUTION_MODE = "OFFLINE_EA_CONTRACT_AUDIT"

EA_PATH = Path(__file__).resolve().parent / "mt5_ea" / "ApexLiveBridgeEA.mq5"

# ===================================================================================================== the EA's contract constants
ACK_SCHEMA = "apex.mt5.bridge.ack.v1"
HEARTBEAT_SCHEMA = "apex.mt5.bridge.heartbeat.v1"
JOURNAL_SCHEMA = "apex.mt5.bridge.journal.v1"
EA_NAME = "ApexLiveBridgeEA"
EA_VERSION = "1.00"
COMMENT_MAX = 24
CLOID_MAX = 64
SYMBOL_MAX = 32
DECIMAL_MAX = 32
DIGEST_PREFIX = ',"digest":"'
DIGEST_SUFFIX_LEN = len(DIGEST_PREFIX) + 64 + len('"}')          # 77
CMD_MAX_BYTES = 4096
MAX_TTL_MS = 300_000
CLOCK_SLACK_MS = 5_000
MAX_DEVIATION = 1_000
MAX_CMDS_PER_TICK = 16
MAX_REDUCTIONS_PER_TICK = 256
MAX_INBOX_SCAN = 65_536
RECONCILE_EVERY_MS = 5_000
RECONCILE_PER_TICK = 8
RECONCILE_MAX_AGE_MS = 604_800_000
TMP_SUFFIX = ".ea.tmp"
HALT_FILE = "GLOBAL_HALT"
LONG_MAX = 9_223_372_036_854_775_807

# MQL5 TRADE_RETCODE_* values the EA and the simulator use
RC_PLACED, RC_DONE, RC_DONE_PARTIAL = 10008, 10009, 10010
RC_REJECT, RC_ERROR, RC_TIMEOUT, RC_INVALID = 10006, 10011, 10012, 10013
RC_INVALID_VOLUME, RC_LOCKED, RC_CONNECTION, RC_POSITION_CLOSED = 10014, 10028, 10031, 10036
AMBIGUOUS_RETCODES = (0, RC_TIMEOUT, RC_CONNECTION, RC_ERROR, RC_LOCKED)

# Every reason the EA writes (its R_* defines). tests/test_wave53_mt5_ea_contract.py pins this set to the .mq5 both ways.
EA_REASON_CODES: Tuple[str, ...] = (
    "OK", "ALREADY_EXECUTED", "SEND_INTERRUPTED",
    "BAD_COMMAND_SIZE", "BAD_COMMAND_JSON", "SHA256_MISMATCH", "BAD_COMMAND_SCHEMA", "BAD_COMMAND_FIELD", "ACTION_UNSUPPORTED",
    "COMMENT_FILENAME_MISMATCH", "COMMENT_CLOID_MISMATCH", "REDUCE_TAKES_NO_SL_TP", "OPENING_TAKES_NO_TICKET", "HISTORY_UNAVAILABLE",
    "COMMAND_EXPIRED", "COMMAND_EXPIRY_MISSING", "COMMAND_TTL_INVALID", "COMMAND_CLOCK_SKEW",
    "INPUTS_INVALID", "EA_DISARMED", "GLOBAL_HALT", "ACCOUNT_CONTEST_REFUSED", "ACCOUNT_NOT_REAL", "ACCOUNT_TRADE_MODE_UNKNOWN",
    "MARGIN_MODE_UNSUPPORTED", "TRADING_NOT_ALLOWED", "SYMBOL_NOT_ALLOWED", "SYMBOL_UNAVAILABLE", "SYMBOL_TRADE_DISABLED",
    "QUOTE_INVALID", "SPREAD_TOO_WIDE", "ACCOUNT_CURRENCY_NOT_USD", "DAILY_PNL_UNAVAILABLE", "DAILY_LOSS_LIMIT",
    "VOLUME_OFF_STEP", "BELOW_MIN_LOT", "ABOVE_MAX_LOT_PER_ORDER", "ABOVE_BROKER_MAX_LOT",
    "STOP_LOSS_MISSING", "STOP_LOSS_OFF_POINT", "STOP_LOSS_WRONG_SIDE", "STOP_LOSS_INSIDE_STOPS_LEVEL",
    "TAKE_PROFIT_OFF_POINT", "TAKE_PROFIT_WRONG_SIDE", "TAKE_PROFIT_INSIDE_STOPS_LEVEL",
    "ORDER_CHECK_FAILED", "JOURNAL_WRITE_FAILED",
    "REDUCE_ONLY_POSITION_NOT_FOUND", "REDUCE_ONLY_WRONG_SIDE", "REDUCE_ONLY_WOULD_OPEN_OR_FLIP", "REDUCE_ONLY_NOTHING_TO_REDUCE",
    "ORDER_SEND_REJECTED", "ORDER_SEND_UNKNOWN",
)

# The EA's inputs: name -> (MQL5 type, default). The shipped defaults are disarmed and micro-canary.
EA_INPUT_DEFAULTS: Dict[str, Tuple[str, Any]] = {
    "InpBridgeSubdir": ("string", "apex_mt5_bridge"),
    "InpLiveArmed": ("bool", False),
    "InpRequireRealAccount": ("bool", False),
    "InpMaxLotPerOrder": ("double", Decimal("0.01")),
    "InpMaxSpreadPoints": ("double", Decimal("50")),
    "InpMaxDailyLossUsd": ("double", Decimal("100")),
    "InpAllowedSymbols": ("string", "XAUUSD,EURUSD,GBPUSD,USDJPY"),
    "InpTimerMs": ("int", 250),
    "InpDeviationPoints": ("int", 20),
    "InpMagicNumber": ("ulong", 530001),
}

# Every non-reason #define of the EA, value text pinned: a limit, path or schema cannot drift without this file changing too.
EA_DEFINES: Dict[str, str] = {
    "APEX_EA_NAME": '"ApexLiveBridgeEA"', "APEX_EA_VERSION": '"1.00"', "APEX_CMD_SCHEMA": '"apex.mt5.bridge.cmd.v1"',
    "APEX_ACK_SCHEMA": '"apex.mt5.bridge.ack.v1"', "APEX_HB_SCHEMA": '"apex.mt5.bridge.heartbeat.v1"',
    "APEX_JOURNAL_SCHEMA": '"apex.mt5.bridge.journal.v1"', "APEX_INBOX": '"inbox"', "APEX_OUTBOX": '"outbox"',
    "APEX_JOURNAL": '"journal"', "APEX_QUARANTINE": '"quarantine"', "APEX_HEARTBEAT_FILE": '"heartbeat.json"',
    "APEX_HALT_FILE": '"GLOBAL_HALT"', "APEX_LOCK_FILE": '"ea.lock"', "APEX_TMP_SUFFIX": '".ea.tmp"',
    "APEX_DIGEST_PREFIX": '",\\"digest\\":\\""', "APEX_DIGEST_SUFFIX_LEN": "77", "APEX_COMMENT_MAX": "24", "APEX_CLOID_MAX": "64",
    "APEX_SYMBOL_MAX": "32", "APEX_DECIMAL_MAX": "32", "APEX_CMD_MAX_BYTES": "4096", "APEX_MAX_TTL_MS": "300000",
    "APEX_CLOCK_SLACK_MS": "5000", "APEX_MAX_DEVIATION": "1000", "APEX_MAX_CMDS_PER_TICK": "16", "APEX_RECONCILE_EVERY_MS": "5000",
    "APEX_RECONCILE_MAX_AGE_MS": "604800000", "APEX_HISTORY_LOOKBACK_SEC": "2592000", "APEX_TIMER_MIN_MS": "50",
    "APEX_TIMER_MAX_MS": "5000", "APEX_JOURNAL_PENDING": '"pending"', "APEX_MAX_REDUCTIONS_PER_TICK": "256",
    "APEX_MAX_INBOX_SCAN": "65536", "APEX_RECONCILE_PER_TICK": "8", "APEX_FILEMOVE_RETRIES": "5",
}

# What Mt5BridgeTransport reads: normalize_mt5_result (ack) and _opening_gate (heartbeat)
ACK_KEYS_READ_BY_TRANSPORT = ("comment", "retcode", "status", "volume_filled", "order", "deal", "position_ticket")
HEARTBEAT_KEYS = ("schema", "ts_ms", "account_login_masked", "trade_mode", "margin_mode", "live_armed", "global_halt", "connected",
                  "equity", "balance", "free_margin", "margin_level", "open_positions_count", "symbol_specs")
SYMBOL_SPEC_KEYS = ("point", "volume_min", "volume_step", "volume_max", "digits", "spread_points", "bid", "ask")
# Names the reduce path (and the dispatch around it) must never consult: an opening gate there could block a risk reduction.
OPENING_ONLY_GATES = ("InpLiveArmed", "g_halt", "HaltPresent", "InpMaxLotPerOrder", "InpMaxSpreadPoints", "InpMaxDailyLossUsd",
                      "InpRequireRealAccount", "SymbolAllowed", "OrderCheck", "DailyPnl", "OpeningRefusal", "g_inputs_ok", "TradingAllowed",
                      "ACCOUNT_TRADE_MODE", "ACCOUNT_CURRENCY", "SYMBOL_TRADE_MODE", "SYMBOL_VOLUME_MIN")
REDUCE_PATH_FUNCTIONS = ("ExecuteReduce", "ReduceTarget", "ProcessCommandFile", "SendDeal", "ProcessInbox", "PeekReduceOnly")
# Every opening gate as its exact statement in OpeningRefusal, each at a statement boundary (a disabled or loosened gate fails).
OPENING_GATE_STATEMENTS: Tuple[str, ...] = (
    r"if\(!g_inputs_ok\)\s*return R_INPUTS_INVALID;",
    r"if\(!InpLiveArmed\)\s*return R_EA_DISARMED;",
    r"if\(g_halt \|\| HaltPresent\(\)\)\s*return R_GLOBAL_HALT;",
    r"if\(tm == ACCOUNT_TRADE_MODE_CONTEST\)\s*return R_ACCOUNT_CONTEST_REFUSED;",
    r"if\(tm != ACCOUNT_TRADE_MODE_REAL && tm != ACCOUNT_TRADE_MODE_DEMO\)\s*return R_ACCOUNT_TRADE_MODE_UNKNOWN;",
    r"if\(InpRequireRealAccount && tm != ACCOUNT_TRADE_MODE_REAL\)\s*return R_ACCOUNT_NOT_REAL;",
    r"if\(mm != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING && mm != ACCOUNT_MARGIN_MODE_RETAIL_NETTING\)\s*return R_MARGIN_MODE_UNSUPPORTED;",
    r"if\(!TradingAllowed\(\)\)\s*return R_TRADING_NOT_ALLOWED;",
    r"if\(!SymbolAllowed\(c\.symbol\)\)\s*return R_SYMBOL_NOT_ALLOWED;",
    r"if\(!SymbolSelect\(c\.symbol, true\)\)\s*return R_SYMBOL_UNAVAILABLE;",
    r"if\(!\(sm == SYMBOL_TRADE_MODE_FULL \|\| \(buy && sm == SYMBOL_TRADE_MODE_LONGONLY\) \|\| "
    r"\(!buy && sm == SYMBOL_TRADE_MODE_SHORTONLY\)\)\)\s*return R_SYMBOL_TRADE_DISABLED;",
    r"if\(!SymbolInfoTick\(c\.symbol, tick\)\)\s*return R_QUOTE_INVALID;",
    r"if\(!MathIsValidNumber\(bid\) \|\| !MathIsValidNumber\(ask\) \|\| !MathIsValidNumber\(point\) \|\| bid <= 0\.0 \|\| ask < bid "
    r"\|\| point <= 0\.0\)\s*return R_QUOTE_INVALID;",
    r"if\(spread_points > InpMaxSpreadPoints \+ 1e-9\)\s*return R_SPREAD_TOO_WIDE;",
    r'if\(AccountInfoString\(ACCOUNT_CURRENCY\) != "USD"\)\s*return R_ACCOUNT_CURRENCY_NOT_USD;',
    r"if\(!DailyPnl\(pnl\)\)\s*return R_DAILY_PNL_UNAVAILABLE;",
    r"if\(pnl <= -InpMaxDailyLossUsd\)\s*return R_DAILY_LOSS_LIMIT;",
    r"if\(!MathIsValidNumber\(step\) \|\| !MathIsValidNumber\(vmin\) \|\| !MathIsValidNumber\(vmax\) \|\| step <= 0\.0 \|\| "
    r"vmin <= 0\.0 \|\| vmax <= 0\.0\)\s*return R_SYMBOL_UNAVAILABLE;",
    r"if\(DecimalPlaces\(c\.volume_text\) > StepDigits\(step\)\)\s*return R_VOLUME_OFF_STEP;",
    r"if\(!OnStep\(vol, step\)\)\s*return R_VOLUME_OFF_STEP;",
    r"if\(vol < vmin - step \* 1e-6\)\s*return R_BELOW_MIN_LOT;",
    r"if\(vol > InpMaxLotPerOrder \+ 1e-9\)\s*return R_ABOVE_MAX_LOT_PER_ORDER;",
    r"if\(vol > vmax \+ 1e-9\)\s*return R_ABOVE_BROKER_MAX_LOT;",
    r"if\(!c\.has_sl\)\s*return R_STOP_LOSS_MISSING;",
    r"if\(DecimalPlaces\(c\.sl_text\) > digits\)\s*return R_STOP_LOSS_OFF_POINT;",
    r"if\(!\(sl < bid - half\)\)\s*return R_STOP_LOSS_WRONG_SIDE;",
    r"if\(bid - sl < min_dist - half\)\s*return R_STOP_LOSS_INSIDE_STOPS_LEVEL;",
    r"if\(!\(sl > ask \+ half\)\)\s*return R_STOP_LOSS_WRONG_SIDE;",
    r"if\(sl - ask < min_dist - half\)\s*return R_STOP_LOSS_INSIDE_STOPS_LEVEL;",
    r"if\(DecimalPlaces\(c\.tp_text\) > digits\)\s*return R_TAKE_PROFIT_OFF_POINT;",
    r"if\(!\(tp > ask \+ half\)\)\s*return R_TAKE_PROFIT_WRONG_SIDE;",
    r"if\(tp - bid < min_dist - half\)\s*return R_TAKE_PROFIT_INSIDE_STOPS_LEVEL;",
    r"if\(!\(tp < bid - half\)\)\s*return R_TAKE_PROFIT_WRONG_SIDE;",
    r"if\(ask - tp < min_dist - half\)\s*return R_TAKE_PROFIT_INSIDE_STOPS_LEVEL;",
)


def transport_command_keys() -> Tuple[str, ...]:
    """The command envelope's keys in the order the REAL transport writes them (digest last), read by building one."""
    cmd = T.build_mt5_command({"venue": T.MT5_VENUE, "symbol": "XAUUSD", "side": "BUY", "volume": Decimal("0.01"),
                               "sl": Decimal("2300"), "cloid": "apx" + "0" * 21, "reduce_only": False, "magic": 1}, now_ms=1)
    return tuple(cmd)


# ===================================================================================================== MQL5 source reading

def strip_mql5_comments(src: str) -> str:
    """src without // and /* */ comments (string and character literals kept whole, line numbers kept)."""
    out: List[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c in "\"'":
            j = i + 1
            while j < n and src[j] != c and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            out.append(src[i:j + 1])
            i = j + 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("\n" * src.count("\n", i, j))
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _skip_literal(code: str, i: int) -> int:
    q, j = code[i], i + 1
    while j < len(code) and code[j] != q:
        j += 2 if code[j] == "\\" else 1
    return j + 1


def _match_close(code: str, i: int, open_c: str, close_c: str) -> int:
    depth = 0
    while i < len(code):
        c = code[i]
        if c in "\"'":
            i = _skip_literal(code, i)
            continue
        if c == open_c:
            depth += 1
        elif c == close_c:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def extract_function(code: str, name: str) -> Optional[str]:
    """The {...} body of the function DEFINED as name (a definition starts its line with a type; calls are indented)."""
    for m in re.finditer(r"(?m)^[A-Za-z_][\w \t\*&]*?\b" + re.escape(name) + r"\s*\(", code):
        close = _match_close(code, m.end() - 1, "(", ")")
        if close < 0:
            continue
        k = close + 1
        while k < len(code) and code[k].isspace():
            k += 1
        if k < len(code) and code[k] == "{":
            end = _match_close(code, k, "{", "}")
            if end > 0:
                return code[k:end + 1]
    return None


def _unquote(v: str) -> Optional[str]:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] == '"':
        return re.sub(r"\\(.)", r"\1", v[1:-1])
    return None


def parse_defines(code: str) -> Dict[str, str]:
    return {k: v.strip() for k, v in re.findall(r"(?m)^[ \t]*#define[ \t]+(\w+)[ \t]+(.*?)[ \t]*$", code)}


def parse_ea_inputs(code: str) -> Dict[str, Tuple[str, Any]]:
    """{name: (type, default)} of every `input` line, defaults as Python values (bool, int, Decimal, str)."""
    out: Dict[str, Tuple[str, Any]] = {}
    for typ, name, raw in re.findall(r"(?m)^[ \t]*input[ \t]+(\w+)[ \t]+(\w+)[ \t]*=[ \t]*(.+?)[ \t]*;", code):
        raw = raw.strip()
        val: Any = raw
        if typ == "string":
            val = _unquote(raw)
        elif typ == "bool":
            val = {"true": True, "false": False}.get(raw, raw)
        elif typ in ("int", "long", "uint", "ulong"):
            val = int(raw) if re.fullmatch(r"\d+", raw) else raw
        elif typ == "double":
            val = Decimal(raw) if re.fullmatch(r"\d+(?:\.\d+)?", raw) else raw
        out[name] = (typ, val)
    return out


def _ordered(body: str, *needles: str) -> bool:
    pos = -1
    for nd in needles:
        nxt = body.find(nd, pos + 1)
        if nxt < 0:
            return False
        pos = nxt
    return True


def _has_all(body: Optional[str], *needles: str) -> bool:
    return body is not None and all(nd in body for nd in needles)


def _has_none(body: Optional[str], *names: str) -> bool:
    return body is not None and not any(re.search(r"\b" + re.escape(nm) + r"\b", body) for nm in names)


def _kv_keys(body: Optional[str]) -> List[str]:
    return re.findall(r'KV\("(\w+)"', body or "")


def _statement(body: Optional[str], pattern: str) -> bool:
    """pattern matches a whole statement of body: the first non-blank character before it ends a statement or opens a block, so
    `if(false)` (or any condition) wrapped around a gate on the line above does not count."""
    if not body:
        return False
    for m in re.finditer(pattern, body):
        before = body[:m.start()].rstrip()
        if before and before[-1] in ";{}":
            return True
    return False


def verify_mql5_ea_source(source: str) -> Dict[str, Any]:
    """Every safety invariant of the EA, as {"ok", "checks": {name: bool}, "failed": [names]}. Pure: reads only the text given."""
    source = source.replace("\r\n", "\n")
    code = strip_mql5_comments(source)
    d = parse_defines(code)
    fn = {name: extract_function(code, name) for name in (
        "ParseCommand", "VerifyAndParse", "TimeRefusal", "ProcessCommandFile", "FindByComment", "SendDeal", "OpeningRefusal",
        "ExecuteOpen", "ReduceTarget", "ExecuteReduce", "HaltPresent", "CancelPendingOrders", "WriteAtomic", "FinishCommand",
        "AckJson", "HeartbeatJson", "SymbolSpecJson", "TradeModeText", "MarginModeText", "OnInit", "OnDeinit", "OnTimer",
        "MaskedLogin", "CommentForCloid", "IsCommentChar", "ValidComment", "ReconcilePass", "ReconcileOne", "Sha256Hex",
        "ProcessInbox", "PeekReduceOnly", "Quarantine", "DealsOfOrder", "DailyPnl", "IsChargeDeal", "TerminalConnected",
        "TradingAllowed", "FillingFor", "FloorToStep", "WriteJournal", "NeedsReconcile", "RetcodeAmbiguous", "FillFromOrderDeals",
        "PriceText", "SymbolDigits", "OutboxTerminal")}
    inputs = parse_ea_inputs(code)
    reasons = {k[2:]: _unquote(v) for k, v in d.items() if k.startswith("R_")}
    reduce_bodies = "".join(fn[f] or "" for f in REDUCE_PATH_FUNCTIONS)
    tsrc = inspect.getsource(T.Mt5BridgeTransport)
    op = fn["OpeningRefusal"] or ""
    rt = fn["ReduceTarget"] or ""
    sd = fn["SendDeal"] or ""
    pcf = fn["ProcessCommandFile"] or ""
    c: Dict[str, bool] = {}

    c["ascii_only"] = source.isascii()
    c["property_strict"] = bool(re.search(r"(?m)^[ \t]*#property[ \t]+strict\b", code))
    c["includes_trade_mqh"] = bool(re.search(r"(?m)^[ \t]*#include[ \t]+<Trade\\Trade\.mqh>", code))
    c["inputs_exact_defaults"] = inputs == EA_INPUT_DEFAULTS
    c["live_armed_default_false"] = inputs.get("InpLiveArmed") == ("bool", False)
    c["max_lot_default_micro"] = inputs.get("InpMaxLotPerOrder") == ("double", Decimal("0.01"))
    c["no_shadowing_or_conditional_compilation"] = not re.search(r"(?m)^[ \t]*#[ \t]*(?:if|ifdef|ifndef|else|elif|endif|undef)\b", code) \
        and all(k.startswith(("APEX_", "R_")) for k in d) \
        and {k: v for k, v in d.items() if not k.startswith("R_")} == EA_DEFINES
    c["no_webrequest_or_sockets"] = not re.search(r"\b(?:WebRequest|Socket\w+|SendFTP|SendMail|SendNotification|InternetOpen\w*|"
                                                  r"HttpOpen\w*|ShellExecute\w*)\s*\(", code)
    c["no_dll_imports"] = not re.search(r"(?m)^[ \t]*#import\b", code) and ".dll" not in code.lower()
    c["no_urls"] = not re.search(r"(?i)\b(?:https?|wss?|ftp)://", source)
    c["no_hardcoded_secrets"] = not re.search(r"(?i)\b(?:password|passwd|api_?key|secret|token|private_?key)\w*\s*=", code) \
        and not re.search(r"\b0x[0-9a-fA-F]{64}\b", source)
    c["login_only_masked"] = code.count("ACCOUNT_LOGIN") == 1 and _has_all(fn["MaskedLogin"], "ACCOUNT_LOGIN") \
        and "account_login_masked" in _kv_keys(fn["HeartbeatJson"])
    c["sha256_digest_verified"] = _has_all(fn["Sha256Hex"], "CryptEncode(CRYPT_HASH_SHA256") \
        and _has_all(fn["VerifyAndParse"], "Sha256Hex(body)", "R_SHA256_MISMATCH", "APEX_DIGEST_PREFIX", "APEX_DIGEST_SUFFIX_LEN") \
        and _ordered(fn["VerifyAndParse"] or "", "R_SHA256_MISMATCH", "ParseCommand(") \
        and _unquote(d.get("APEX_DIGEST_PREFIX", "")) == DIGEST_PREFIX and d.get("APEX_DIGEST_SUFFIX_LEN") == str(DIGEST_SUFFIX_LEN)
    c["command_keys_match_transport"] = tuple(re.findall(r'ExpectKey\(s, pos, "(\w+)"', fn["ParseCommand"] or "")) + ("digest",) \
        == transport_command_keys()
    c["command_schema_matches_transport"] = _unquote(d.get("APEX_CMD_SCHEMA", "")) == T.MT5_BRIDGE_SCHEMA
    c["comment_rules_match_transport"] = d.get("APEX_COMMENT_MAX") == str(T.MT5_COMMENT_LEN) \
        and _has_all(fn["CommentForCloid"], '"apx"', "APEX_COMMENT_MAX - 3", "Sha256Hex(") \
        and _has_all(fn["IsCommentChar"], "'_'", "'-'") and "'.'" not in (fn["IsCommentChar"] or "'.'") \
        and "':'" not in (fn["IsCommentChar"] or "':'") \
        and _has_all(fn["ValidComment"], "APEX_COMMENT_MAX", "IsCommentChar") \
        and _has_all(fn["ParseCommand"], "R_COMMENT_FILENAME_MISMATCH", "R_COMMENT_CLOID_MISMATCH", "CommentForCloid(c.cloid)")
    tr = fn["TimeRefusal"] or ""
    c["expiry_checked"] = _has_all(tr, "expires_ms", "R_COMMAND_EXPIRED", "R_COMMAND_EXPIRY_MISSING", "NowMsCeil()") \
        and bool(re.search(r"if\(!c\.has_expiry\)\s*return R_COMMAND_EXPIRY_MISSING;", tr)) \
        and bool(re.search(r"if\(now_ceil > c\.expires_ms\)\s*return R_COMMAND_EXPIRED;", tr)) \
        and _ordered(pcf, "TimeRefusal(cmd)", "ExecuteReduce(cmd, ack)")
    c["idempotency_before_send"] = _ordered(pcf, "g_outbox", "g_journal", "VerifyAndParse(", "FindByComment(stem, ack)",
                                            "ExecuteReduce(", "ExecuteOpen(") \
        and _has_all(fn["FindByComment"], "POSITION_COMMENT", "ORDER_COMMENT", "HistorySelect(", "HistoryOrderByComment(cmt)",
                     "EarliestDealOrderByComment(cmt)")
    fb, dob = fn["FindByComment"] or "", fn["DealsOfOrder"] or ""
    c["find_by_comment_order_exact"] = bool(re.search(r"if\(now <= 0\)\s*return -1;", fb)) \
        and _ordered(fb, "HistoryOrderByComment(cmt)", "EarliestDealOrderByComment(cmt)", "DealsOfOrder(order, ack)") \
        and _has_all(fb, "ORDER_VOLUME_INITIAL", "ORDER_VOLUME_CURRENT", '"partially_filled"') \
        and bool(re.search(r'if\(st == ORDER_STATE_FILLED \|\| st == ORDER_STATE_PARTIAL\)\s*ack\.status = "unknown";', fb)) \
        and _ordered(fb, "if(filled > 0.0)", '"cancelled"') \
        and bool(re.search(r"\(ulong\)HistoryDealGetInteger\(d, DEAL_ORDER\) != order", dob)) and "DEAL_COMMENT" not in dob \
        and _has_all(dob, "DEAL_VOLUME", "DEAL_PRICE", "all_priced = false", "&& all_priced", "notional / vol")
    c["journal_before_ordersend"] = _ordered(sd, 'WriteJournal(c.comment, "SENDING"', "OrderSend(req, res)") \
        and _has_all(sd, "R_JOURNAL_WRITE_FAILED")
    c["single_ordersend_site"] = len(re.findall(r"\bOrderSend(?:Async)?\s*\(", code)) == 1 and "OrderSend(" in sd \
        and set(re.findall(r"\bg_trade\.(\w+)", code)) <= {"SetExpertMagicNumber", "SetAsyncMode", "OrderDelete"} \
        and code.count("CTrade") == 1 \
        and not re.search(r"\.\s*(?:Buy|Sell|BuyLimit|SellLimit|BuyStop|SellStop|PositionOpen|PositionClose\w*|PositionModify|"
                          r"OrderOpen|OrderModify)\s*\(", code)
    c["contest_always_refused"] = _statement(op, r"if\(tm == ACCOUNT_TRADE_MODE_CONTEST\)\s*return R_ACCOUNT_CONTEST_REFUSED;")
    c["real_account_enforced"] = _statement(op, r"if\(InpRequireRealAccount && tm != ACCOUNT_TRADE_MODE_REAL\)\s*"
                                                r"return R_ACCOUNT_NOT_REAL;") \
        and _statement(op, r"if\(tm != ACCOUNT_TRADE_MODE_REAL && tm != ACCOUNT_TRADE_MODE_DEMO\)\s*return R_ACCOUNT_TRADE_MODE_UNKNOWN;")
    c["hedging_reduce_ticket_guard"] = _has_all(rt, "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING", "PositionSelectByTicket(", "POSITION_SYMBOL",
                                                "R_REDUCE_ONLY_POSITION_NOT_FOUND", "R_REDUCE_ONLY_WRONG_SIDE") \
        and bool(re.search(r"!c\.has_ticket \|\| !PositionSelectByTicket", rt))
    c["netting_reduce_never_opens_or_flips"] = _has_all(rt, "ACCOUNT_MARGIN_MODE_RETAIL_NETTING", "PositionSelect(c.symbol)") \
        and bool(re.search(r"if\(!PositionSelect\(c\.symbol\)\)\s*return R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP;", rt)) \
        and bool(re.search(r'\(pt == POSITION_TYPE_BUY && c\.side == "SELL"\) \|\| \(pt == POSITION_TYPE_SELL && c\.side == "BUY"\)', rt)) \
        and bool(re.search(r"return hedging \? R_REDUCE_ONLY_WRONG_SIDE : R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP;", rt)) \
        and "return R_MARGIN_MODE_UNSUPPORTED;" in rt
    er = fn["ExecuteReduce"] or ""
    c["reduce_volume_clamped_to_position"] = _has_all(er, "MathMin(want, PositionGetDouble(POSITION_VOLUME))", "FloorToStep(",
                                                      "req.position = ticket") \
        and er.count("ReduceTarget(") == 2 and bool(re.search(r"if\(step <= 0\.0 \|\| !MathIsValidNumber\(step\)\)", er)) \
        and "1e-12" in (fn["FloorToStep"] or "") \
        and bool(re.search(r"if\(res > v\)\s*res = NormalizeDouble\(res - step, d\);", fn["FloorToStep"] or ""))
    c["reduce_bypasses_opening_gates"] = bool(reduce_bodies) and all(fn[f] for f in REDUCE_PATH_FUNCTIONS) \
        and _has_none(reduce_bodies, *OPENING_ONLY_GATES)
    ff = fn["FillingFor"] or ""
    reduce_branch = ff[ff.find("if(reduce_only)"):ff.find("if(fok)")] if "if(fok)" in ff else ""
    c["reduce_fills_ioc_first"] = bool(re.search(r"(?m)^ENUM_ORDER_TYPE_FILLING FillingFor\(const string sym, const bool reduce_only\)",
                                                 code)) \
        and _ordered(reduce_branch, "if(ioc)", "ORDER_FILLING_IOC", "ORDER_FILLING_FOK") and "ORDER_FILLING_RETURN" not in reduce_branch \
        and ff.count("ORDER_FILLING_RETURN") == 1 and _ordered(ff, "SYMBOL_TRADE_EXECUTION_MARKET", "ORDER_FILLING_RETURN") \
        and "FillingFor(c.symbol, true)" in er and "FillingFor(c.symbol, false)" in (fn["ExecuteOpen"] or "")
    c["opening_gates_complete"] = all(_statement(op, p) for p in OPENING_GATE_STATEMENTS) \
        and op.count('return "";') == 1 and bool(re.search(r'return "";\s*\}\s*$', op)) \
        and _ordered(op, "R_INPUTS_INVALID", "R_EA_DISARMED", "R_GLOBAL_HALT", "R_ACCOUNT_CONTEST_REFUSED") \
        and bool(re.search(r'string why = OpeningRefusal\(c, vol, sl, tp, bid, ask\);\s*if\(why != ""\)\s*\{\s*ack\.status = "rejected";'
                           r'\s*ack\.reason = why;\s*ack\.retcode = 0;\s*return;\s*\}', fn["ExecuteOpen"] or "")) \
        and _ordered(fn["ExecuteOpen"] or "", "OpeningRefusal(", "OrderCheck(", "SendDeal(")
    c["mandatory_stop_loss"] = _statement(op, r"if\(!c\.has_sl\)\s*return R_STOP_LOSS_MISSING;") \
        and _statement(op, r"if\(!\(sl < bid - half\)\)\s*return R_STOP_LOSS_WRONG_SIDE;") \
        and _statement(op, r"if\(!\(sl > ask \+ half\)\)\s*return R_STOP_LOSS_WRONG_SIDE;") \
        and "SYMBOL_TRADE_STOPS_LEVEL" in op
    c["fail_closed_clocks_and_connection"] = bool(re.search(r"if\(now <= 0\)\s*return false;", fn["DailyPnl"] or "")) \
        and _has_all(fn["DailyPnl"], "TimeGMT()", "IsChargeDeal(t)") and _has_all(fn["IsChargeDeal"], "DEAL_TYPE_COMMISSION", "DEAL_TYPE_CHARGE") \
        and "TERMINAL_CONNECTED" in (fn["TerminalConnected"] or "") and "TerminalConnected()" in (fn["TradingAllowed"] or "") \
        and "connected" in _kv_keys(fn["HeartbeatJson"])
    pi = fn["ProcessInbox"] or ""
    c["inbox_reductions_first"] = bool(re.search(r"(?m)^bool ProcessCommandFile\(const string name\)", code)) \
        and bool(re.search(r"if\(size == -1\)\s*return false;", pcf)) \
        and _ordered(pi, "PeekReduceOnly(", "if(ProcessCommandFile(reduces[i]))", "reductions_left--",
                     "if(reductions_left > 0 || g_inbox_unreadable > 0)", "return;", "if(ProcessCommandFile(opens[i]))", "done++") \
        and "count < APEX_MAX_INBOX_SCAN" in pi and "1024" not in pi \
        and _has_all(fn["Quarantine"], "GetTickCount64()", "FILE_COMMON | FILE_REWRITE") \
        and "StringToLower(" in pcf \
        and _statement(pcf, r'if\(ext != "\.json" \|\| !ValidComment\(stem\)\)\s*\{[^}]*Quarantine\(name\);\s*return true;')
    c["global_halt_checked"] = _unquote(d.get("APEX_HALT_FILE", "")) == HALT_FILE \
        and _has_all(fn["HaltPresent"], "APEX_HALT_FILE", "FileIsExist(") \
        and _ordered(fn["OnTimer"] or "", "HaltPresent()", "CancelPendingOrders()", "ProcessInbox()") \
        and _has_all(fn["CancelPendingOrders"], "InpMagicNumber", "OrderDelete(")
    wa = fn["WriteAtomic"] or ""
    c["atomic_writes"] = bool(re.search(r"FileMove\(tmp, FILE_COMMON, path, FILE_REWRITE \| FILE_COMMON\)", wa)) \
        and _ordered(wa, "FileOpen(tmp", "FileWriteArray(", "FileFlush(", "FileMove(") \
        and len(re.findall(r"FileOpen\([^;]*FILE_WRITE", code)) == 2 and "FileOpen(tmp" in wa \
        and "APEX_LOCK_FILE" in (fn["OnInit"] or "") and _unquote(d.get("APEX_TMP_SUFFIX", "")) == TMP_SUFFIX \
        and bool(re.search(r"for\(int attempt = 0; attempt < APEX_FILEMOVE_RETRIES && !moved; attempt\+\+\)", wa)) and "Sleep(5)" in wa
    fc = fn["FinishCommand"] or ""
    c["ack_durable_before_inbox_delete"] = bool(re.search(r"if\(!WriteAtomic\(g_outbox", fc)) \
        and 0 <= fc.find("WriteAtomic(g_outbox") < fc.find("return false;") < fc.find("FileDelete(") \
        and "FileDelete(g_inbox" in fc
    wj, ro = fn["WriteJournal"] or "", fn["ReconcileOne"] or ""
    c["reconcile_round_robin_and_retire"] = _has_all(fn["ReconcilePass"], "g_pending", "g_reconcile_index", "APEX_RECONCILE_PER_TICK") \
        and "g_journal" not in (fn["ReconcilePass"] or "g_journal") \
        and _has_all(ro, "APEX_RECONCILE_MAX_AGE_MS", '"ABANDONED"', "OutboxTerminal(", "JournalCloid(", "JournalReduceOnly(") \
        and _has_all(wj, 'KV("cloid"', 'KV("reduce_only"', "g_pending", "FileDelete(pending") \
        and len(re.findall(r'FinishCommand\(stem, ack, NeedsReconcile\(ack\) \? "RECONCILE" : "FINAL"\)', pcf)) == 2 \
        and _has_all(fn["NeedsReconcile"], '"placed"', '"unknown"', "ack.deal == 0") \
        and _has_all(pcf, "JournalCloid(jt)", "JournalReduceOnly(jt)")
    c["send_result_completeness"] = _has_all(sd, "res.deal == 0", "FillFromOrderDeals(res.order, c, ack)", "ack.needs_reconcile") \
        and "TRADE_RETCODE_LOCKED" in (fn["RetcodeAmbiguous"] or "") \
        and _has_all(fn["FillFromOrderDeals"], "DealsOfOrder(order, ack)", "PositionSelect(c.symbol)") \
        and _has_all(fn["SymbolDigits"], "SymbolSelect(sym, true)") and "DecText(price)" in (fn["PriceText"] or "") \
        and "MathIsValidNumber(a.price)" in (fn["AckJson"] or "") and "PriceText(" in (fn["AckJson"] or "")
    ss = fn["SymbolSpecJson"] or ""
    c["precision_nan_guards"] = "JDec(SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE))" in ss \
        and _has_all(ss, "MathIsValidNumber(point)", "MathIsValidNumber(bid)", "MathIsValidNumber(ask)") \
        and _statement(op, r"if\(DecimalPlaces\(c\.volume_text\) > StepDigits\(step\)\)\s*return R_VOLUME_OFF_STEP;")
    ack_keys = _kv_keys(fn["AckJson"])
    c["ack_keys_match_transport"] = all(k in ack_keys for k in ACK_KEYS_READ_BY_TRANSPORT) \
        and 'KV("volume_filled", Q(' in (fn["AckJson"] or "") and _unquote(d.get("APEX_ACK_SCHEMA", "")) == ACK_SCHEMA
    hb_keys, spec_keys = _kv_keys(fn["HeartbeatJson"]), _kv_keys(fn["SymbolSpecJson"])
    c["heartbeat_keys"] = all(k in hb_keys for k in HEARTBEAT_KEYS) and all(k in spec_keys for k in SYMBOL_SPEC_KEYS) \
        and _has_all(fn["TradeModeText"], '"REAL"', '"DEMO"', '"CONTEST"') and _has_all(fn["MarginModeText"], '"HEDGING"', '"NETTING"') \
        and _has_all(fn["SymbolSpecJson"], "SymbolInfoDouble(", "SymbolInfoInteger(")
    c["bridge_paths_match_transport"] = all(f'"{p}"' in tsrc for p in ("inbox", "outbox", "heartbeat.json")) \
        and _unquote(d.get("APEX_INBOX", "")) == "inbox" and _unquote(d.get("APEX_OUTBOX", "")) == "outbox" \
        and _unquote(d.get("APEX_HEARTBEAT_FILE", "")) == "heartbeat.json" and "FILE_COMMON" in (fn["OnInit"] or "")
    c["retcodes_match_transport"] = T.MT5_RETCODES == {RC_PLACED: "placed", RC_DONE: "filled", RC_DONE_PARTIAL: "partially_filled"} \
        and '"filled" : "partially_filled"' in sd and _ordered(sd, "TRADE_RETCODE_PLACED", '"placed"') \
        and _has_all(sd, "RetcodeAmbiguous(", "FindByComment(c.comment, ack)", '"unknown"')
    c["single_instance_lock"] = bool(re.search(r"FileOpen\(g_dir \+ \"\\\\\" \+ APEX_LOCK_FILE, FILE_WRITE \| FILE_BIN \| FILE_COMMON\)",
                                               fn["OnInit"] or "")) and "FILE_SHARE" not in (fn["OnInit"] or "")
    c["heartbeat_removed_on_stop"] = _has_all(fn["OnDeinit"], "FileDelete(", "APEX_HEARTBEAT_FILE", "g_lock_handle != INVALID_HANDLE")
    c["reason_codes_registered"] = sorted(reasons) == sorted(EA_REASON_CODES) and all(k == v for k, v in reasons.items()) \
        and not re.search(r'\.reason\s*=\s*"[^"]', code) \
        and all(re.search(r"\bR_" + k + r"\b", code.replace(f"#define R_{k} ", "", 1)) for k in reasons)
    failed = [k for k, ok in c.items() if not ok]
    return {"ok": not failed, "checks": c, "failed": failed}


def verify_mql5_ea_contract(ea_path: Union[str, Path, None] = None) -> Dict[str, Any]:
    """verify_mql5_ea_source on the file, plus its path and SHA-256 (the bytes the owner copies into MQL5/Experts)."""
    p = Path(ea_path) if ea_path is not None else EA_PATH
    raw = p.read_bytes()
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    rep = verify_mql5_ea_source(text)
    rep["path"] = str(p)
    rep["sha256"] = hashlib.sha256(raw).hexdigest()
    return rep


# ===================================================================================================== simulated MT5 terminal

class SimulatedCrash(RuntimeError):
    """The terminal died after OrderSend and before the ack: the next cycle must reconcile, never resend."""


@dataclass
class EaInputs:
    """The EA's inputs, defaults identical to the .mq5 (pinned by the tests)."""
    bridge_subdir: str = "apex_mt5_bridge"
    live_armed: bool = False
    require_real_account: bool = False
    max_lot_per_order: Decimal = Decimal("0.01")
    max_spread_points: Decimal = Decimal("50")
    max_daily_loss_usd: Decimal = Decimal("100")
    allowed_symbols: str = "XAUUSD,EURUSD,GBPUSD,USDJPY"
    timer_ms: int = 250
    deviation_points: int = 20
    magic_number: int = 530001

    def allowed(self) -> Tuple[str, ...]:
        out: List[str] = []
        for part in self.allowed_symbols.split(","):
            s = part.strip()
            if _valid_symbol(s) and s not in out:
                out.append(s)
        return tuple(out)

    def valid(self) -> bool:
        return Decimal(0) < self.max_lot_per_order <= Decimal(100) and self.max_spread_points > 0 and self.max_daily_loss_usd > 0 \
            and 0 <= self.deviation_points <= MAX_DEVIATION and self.magic_number > 0 and bool(self.allowed())


INPUT_FIELD_FOR = {"InpBridgeSubdir": "bridge_subdir", "InpLiveArmed": "live_armed", "InpRequireRealAccount": "require_real_account",
                   "InpMaxLotPerOrder": "max_lot_per_order", "InpMaxSpreadPoints": "max_spread_points",
                   "InpMaxDailyLossUsd": "max_daily_loss_usd", "InpAllowedSymbols": "allowed_symbols", "InpTimerMs": "timer_ms",
                   "InpDeviationPoints": "deviation_points", "InpMagicNumber": "magic_number"}


@dataclass
class SimSymbol:
    digits: int
    bid: Decimal
    ask: Decimal
    volume_min: Decimal = Decimal("0.01")
    volume_step: Decimal = Decimal("0.01")
    volume_max: Decimal = Decimal("100")
    stops_level: int = 0
    tick_size: Optional[Decimal] = None
    trade_mode: str = "FULL"           # FULL / LONGONLY / SHORTONLY / CLOSEONLY / DISABLED
    selected: bool = True
    filling_fok: bool = True           # SYMBOL_FILLING_MODE flags
    filling_ioc: bool = True
    exec_mode: str = "MARKET"          # SYMBOL_TRADE_EXEMODE: MARKET / INSTANT / REQUEST / EXCHANGE

    @property
    def point(self) -> Decimal:
        return Decimal(1).scaleb(-self.digits)


@dataclass
class SimPosition:
    ticket: int
    symbol: str
    side: str                          # BUY = long, SELL = short
    volume: Decimal
    price_open: Decimal
    comment: str = ""
    magic: int = 0
    profit: Decimal = Decimal(0)
    swap: Decimal = Decimal(0)


@dataclass
class SimDeal:
    ticket: int
    order: int
    position_id: int
    symbol: str
    side: str
    volume: Decimal
    price: Decimal
    comment: str
    magic: int


@dataclass
class SimOrder:
    ticket: int
    symbol: str
    comment: str
    magic: int
    state: str = "PLACED"              # working orders: PLACED; history: FILLED / PARTIAL / CANCELED / REJECTED / EXPIRED
    side: str = ""
    volume_initial: Decimal = Decimal(0)
    volume_current: Decimal = Decimal(0)


def _ic_markets_symbols() -> Dict[str, SimSymbol]:
    return {"XAUUSD": SimSymbol(2, Decimal("2650.00"), Decimal("2650.20")),
            "EURUSD": SimSymbol(5, Decimal("1.08000"), Decimal("1.08008")),
            "GBPUSD": SimSymbol(5, Decimal("1.27000"), Decimal("1.27010")),
            "USDJPY": SimSymbol(3, Decimal("151.000"), Decimal("151.012"))}


@dataclass
class Mt5SimState:
    """The terminal the EA sees: account, symbols, positions, working orders, history. Every number is an exact Decimal."""
    inputs: EaInputs = field(default_factory=EaInputs)
    now_ms: int = 1_800_000_000_000              # the PC clock (TimeGMT), the transport's clock
    login: int = 51234567
    trade_mode: str = "REAL"                     # REAL / DEMO / CONTEST (anything else: unknown)
    margin_mode: str = "HEDGING"                 # HEDGING / NETTING / EXCHANGE
    currency: str = "USD"
    balance: Decimal = Decimal("1000")
    equity: Decimal = Decimal("1000")
    free_margin: Decimal = Decimal("1000")
    margin_level: Decimal = Decimal("0")
    trade_allowed: bool = True                   # terminal / EA / account trading switches
    connected: bool = True                       # TERMINAL_CONNECTED
    server_clock_ok: bool = True                 # False: TimeTradeServer() and TimeCurrent() both read 0
    history_available: bool = True
    journal_writable: bool = True
    symbols: Dict[str, SimSymbol] = field(default_factory=_ic_markets_symbols)
    positions: List[SimPosition] = field(default_factory=list)
    working_orders: List[SimOrder] = field(default_factory=list)
    history_orders: List[SimOrder] = field(default_factory=list)
    deals: List[SimDeal] = field(default_factory=list)
    unsynced_deals: List[SimDeal] = field(default_factory=list)
    realized_today: Decimal = Decimal(0)         # trade deals since UTC midnight
    charges_today: Decimal = Decimal(0)          # commission / charge deals since UTC midnight
    next_ticket: int = 900_000
    send_retcode: Optional[int] = None           # force the next OrderSend answer (one shot)
    fill_on_ambiguous: bool = False              # the server executed although its answer was lost
    crash_after_send: bool = False               # SimulatedCrash after OrderSend, before the ack (one shot)
    done_without_deal: bool = False              # one shot: DONE with deal 0 and price 0 (some ECN answers)
    deal_sync_lag: bool = False                  # new deals wait in unsynced_deals until sync_deals()
    netting_honours_position: bool = False       # real netting servers may ignore MqlTradeRequest.position
    before_order_send: Optional[Callable[["Mt5SimState", Dict[str, Any]], None]] = None   # runs just before the server applies
    order_check_retcode: int = 0                 # non-zero: OrderCheck fails with it
    unreadable: Set[str] = field(default_factory=set)   # inbox names that read as locked (ReadAllBytes == -1)
    unreadable_on_run: Set[str] = field(default_factory=set)   # readable when peeked, locked when ProcessCommandFile reads them
    sent_requests: List[Dict[str, Any]] = field(default_factory=list)
    flips: int = 0                               # netting sign flips the simulated server performed
    cancelled_orders: List[int] = field(default_factory=list)
    halt: bool = False
    inbox_pending: int = 0
    inbox_unreadable: int = 0
    last_reconcile_ms: int = 0
    reconcile_index: int = 0
    quarantine_seq: int = 0

    def ticket(self) -> int:
        self.next_ticket += 1
        return self.next_ticket

    def sync_deals(self) -> None:
        self.deals.extend(self.unsynced_deals)
        self.unsynced_deals.clear()


# ----------------------------------------------------------------------------------------------------- text rules (as the EA)

def _comment_char(ch: str) -> bool:
    return ch.isascii() and (ch.isalnum() or ch in "_-")


def _valid_comment(s: str) -> bool:
    return 1 <= len(s) <= COMMENT_MAX and all(_comment_char(ch) for ch in s)


def _valid_cloid(s: str) -> bool:
    return 1 <= len(s) <= CLOID_MAX and all(_comment_char(ch) or ch in ".:" for ch in s)


def _valid_symbol(s: str) -> bool:
    return 1 <= len(s) <= SYMBOL_MAX and all(_comment_char(ch) or ch in ".#+" for ch in s)


def inbox_name_valid(name: str) -> bool:
    """exactly <comment>.json: a lower-case ".json" (Windows lists "*.json" case-insensitively) and a valid comment."""
    return len(name) > 5 and name.endswith(".json") and _valid_comment(name[:-5])


_DEC_TEXT_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _positive_decimal(s: str) -> bool:
    return len(s) <= DECIMAL_MAX and bool(_DEC_TEXT_RE.fullmatch(s)) and Decimal(s) > 0


def _decimal_places(s: str) -> int:
    return len(s) - s.index(".") - 1 if "." in s else 0


def _step_digits(step: Decimal) -> int:
    exp = step.normalize().as_tuple().exponent
    return -int(exp) if int(exp) < 0 else 0


def _on_step(x: Decimal, step: Decimal) -> bool:
    return step > 0 and x % step == 0


def _floor_step(x: Decimal, step: Decimal) -> Decimal:
    return (x // step) * step if step > 0 and x > 0 else Decimal(0)


def comment_for_cloid(cloid: str) -> str:
    """The EA's CommentForCloid: identical to the transport's mt5_comment for every valid cloid."""
    if len(cloid) == COMMENT_MAX and _valid_comment(cloid):
        return cloid
    return "apx" + hashlib.sha256(cloid.encode("ascii")).hexdigest()[:COMMENT_MAX - 3]


def _comment_matches(stored: str, cmt: str) -> bool:
    return stored == cmt or (len(cmt) == COMMENT_MAX and len(stored) > len(cmt) and stored[:len(cmt)] == cmt)


def filling_for(spec: SimSymbol, reduce_only: bool) -> str:
    """The EA's FillingFor: a reduction IOC before FOK and never RETURN; an opening FOK, IOC, and RETURN only outside Market
    Execution."""
    if reduce_only:
        return "IOC" if spec.filling_ioc else "FOK"
    if spec.filling_fok:
        return "FOK"
    if spec.filling_ioc:
        return "IOC"
    return "FOK" if spec.exec_mode == "MARKET" else "RETURN"


# ----------------------------------------------------------------------------------------------------- envelope (as the EA)

class _Cursor:
    def __init__(self, s: str) -> None:
        self.s, self.pos = s, 0

    def lit(self, text: str) -> bool:
        if self.s.startswith(text, self.pos):
            self.pos += len(text)
            return True
        return False

    def key(self, name: str, first: bool) -> bool:
        return (first or self.lit(",")) and self.lit(f'"{name}":')

    def string(self, max_len: int) -> Optional[str]:
        if not self.lit('"'):
            return None
        start = self.pos
        while self.pos < len(self.s) and self.s[self.pos] != '"':
            ch = self.s[self.pos]
            if ch == "\\" or not 0x20 <= ord(ch) <= 0x7E:
                return None
            self.pos += 1
        if self.pos >= len(self.s) or not 1 <= self.pos - start <= max_len:
            return None
        out = self.s[start:self.pos]
        self.pos += 1
        return out

    def null(self) -> bool:
        return self.lit("null")

    def boolean(self) -> Optional[bool]:
        if self.lit("true"):
            return True
        if self.lit("false"):
            return False
        return None

    def integer(self) -> Optional[int]:
        m = re.compile(r"-?([0-9]+)").match(self.s, self.pos)
        if not m:
            return None
        digits = m.group(1)
        if len(digits) > 19 or (len(digits) > 1 and digits[0] == "0") or int(digits) > LONG_MAX:
            return None
        self.pos = m.end()
        return int(m.group(0))


def _parse_command(s: str, stem: str) -> Tuple[str, Dict[str, Any]]:
    """The EA's ParseCommand: the transport's key order and types, nothing else, then the same field rules."""
    k = _Cursor(s)
    c: Dict[str, Any] = {}
    bad = ("BAD_COMMAND_JSON", c)
    if not k.lit("{"):
        return bad
    for name, kind, first in (("schema", ("str", 64), True), ("cloid", ("str", CLOID_MAX), False),
                              ("comment", ("str", COMMENT_MAX), False), ("magic", ("int",), False), ("action", ("str", 16), False),
                              ("symbol", ("str", SYMBOL_MAX), False), ("side", ("str", 4), False),
                              ("volume", ("str", DECIMAL_MAX), False), ("sl", ("str?", DECIMAL_MAX), False),
                              ("tp", ("str?", DECIMAL_MAX), False), ("position_ticket", ("int?",), False),
                              ("reduce_only", ("bool",), False), ("deviation_points", ("int",), False),
                              ("created_ms", ("int",), False), ("expires_ms", ("int?",), False)):
        if not k.key(name, first):
            return bad
        t = kind[0]
        if t.endswith("?") and k.null():
            c[name] = None
            continue
        v = k.string(kind[1]) if t.startswith("str") else k.integer() if t.startswith("int") else k.boolean()
        if v is None:
            return bad
        c[name] = v
    if not k.lit("}") or k.pos != len(s):
        return bad
    if c["schema"] != T.MT5_BRIDGE_SCHEMA:
        return "BAD_COMMAND_SCHEMA", c
    if c["action"] != "DEAL":
        return "ACTION_UNSUPPORTED", c
    if not (_valid_cloid(c["cloid"]) and _valid_comment(c["comment"]) and _valid_symbol(c["symbol"])) \
            or c["side"] not in ("BUY", "SELL") or c["magic"] < 0 or not _positive_decimal(c["volume"]) \
            or (c["sl"] is not None and not _positive_decimal(c["sl"])) or (c["tp"] is not None and not _positive_decimal(c["tp"])) \
            or (c["position_ticket"] is not None and c["position_ticket"] <= 0) or not 0 <= c["deviation_points"] <= MAX_DEVIATION \
            or c["created_ms"] <= 0 or (c["expires_ms"] is not None and c["expires_ms"] <= 0):
        return "BAD_COMMAND_FIELD", c
    if c["comment"] != stem:
        return "COMMENT_FILENAME_MISMATCH", c
    if c["comment"] != comment_for_cloid(c["cloid"]):
        return "COMMENT_CLOID_MISMATCH", c
    if c["reduce_only"] and (c["sl"] is not None or c["tp"] is not None):
        return "REDUCE_TAKES_NO_SL_TP", c
    if not c["reduce_only"] and c["position_ticket"] is not None:
        return "OPENING_TAKES_NO_TICKET", c
    return "", c


def verify_and_parse(raw: bytes, stem: str) -> Tuple[str, Dict[str, Any]]:
    """The EA's VerifyAndParse: printable ASCII only, the digest suffix, SHA-256 of the bytes read, then the strict parse."""
    n = len(raw)
    if any(b < 0x20 or b > 0x7E for b in raw) or n <= DIGEST_SUFFIX_LEN + 2:
        return "BAD_COMMAND_JSON", {}
    cut = n - DIGEST_SUFFIX_LEN
    tail = raw[cut:].decode("ascii")
    claimed = tail[len(DIGEST_PREFIX):len(DIGEST_PREFIX) + 64]
    if not tail.startswith(DIGEST_PREFIX) or not tail.endswith('"}') or not re.fullmatch(r"[0-9a-f]{64}", claimed):
        return "BAD_COMMAND_JSON", {}
    body = raw[:cut] + b"}"
    if hashlib.sha256(body).hexdigest() != claimed:
        return "SHA256_MISMATCH", {}
    return _parse_command(body.decode("ascii"), stem)


def _now_floor(s: Mt5SimState) -> int:
    return (s.now_ms // 1000) * 1000


def _now_ceil(s: Mt5SimState) -> int:
    return _now_floor(s) + 999


def time_refusal(c: Mapping[str, Any], s: Mt5SimState) -> str:
    if c["reduce_only"]:
        return "COMMAND_EXPIRED" if c["expires_ms"] is not None and _now_ceil(s) > c["expires_ms"] else ""
    if c["expires_ms"] is None:
        return "COMMAND_EXPIRY_MISSING"
    if c["expires_ms"] <= c["created_ms"] or c["expires_ms"] - c["created_ms"] > MAX_TTL_MS:
        return "COMMAND_TTL_INVALID"
    if c["created_ms"] > _now_floor(s) + CLOCK_SLACK_MS:
        return "COMMAND_CLOCK_SKEW"
    if _now_ceil(s) > c["expires_ms"]:
        return "COMMAND_EXPIRED"
    return ""


# ----------------------------------------------------------------------------------------------------- files (as the EA)

def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + TMP_SUFFIX)
    tmp.write_bytes(text.encode("ascii"))
    os.replace(tmp, path)


def _dumps(obj: Mapping[str, Any]) -> str:
    return T.dumps_exact(obj)


def _halt_present(d: Path) -> bool:
    return (d / HALT_FILE).exists() or (d / (HALT_FILE + ".txt")).is_file()


def _new_ack(comment: str) -> Dict[str, Any]:
    return {"comment": comment, "cloid": None, "retcode": 0, "status": "rejected", "reason": "", "volume_filled": Decimal(0),
            "order": 0, "deal": 0, "position_ticket": 0, "price": None, "price_digits": 8, "symbol": None, "side": None,
            "reduce_only": None, "idempotent": False, "sent": False, "needs_reconcile": False}


def _price_text(price: Optional[Decimal], digits: int) -> Optional[str]:
    if price is None or price <= 0:
        return None
    if digits > 0:
        return format(price.quantize(Decimal(1).scaleb(-digits)), "f")
    return T.plain(price.quantize(Decimal("1E-8")))                   # the EA's DecText: up to 8 decimals, never rounded to 0


def ack_document(a: Mapping[str, Any], s: Mt5SimState) -> Dict[str, Any]:
    """The EA's AckJson, key for key."""
    return {"schema": ACK_SCHEMA, "comment": a["comment"], "cloid": a["cloid"], "retcode": a["retcode"], "status": a["status"],
            "reason": a["reason"], "volume_filled": T.plain(a["volume_filled"]), "order": a["order"] or None, "deal": a["deal"] or None,
            "position_ticket": a["position_ticket"] or None, "price": _price_text(a["price"], a["price_digits"]),
            "symbol": a["symbol"], "side": a["side"], "reduce_only": a["reduce_only"], "idempotent": a["idempotent"],
            "ts_ms": _now_floor(s)}


def needs_reconcile(a: Mapping[str, Any]) -> bool:
    """The EA's NeedsReconcile: no definite answer, a resting order, or a fill without its deal ticket / price yet."""
    return bool(a["needs_reconcile"]) or a["status"] in ("unknown", "placed") \
        or (a["status"] in ("filled", "partially_filled") and not a["deal"])


def _write_journal(d: Path, s: Mt5SimState, comment: str, phase: str, ts_ms: int, cloid: Optional[str],
                   reduce_only: Optional[bool]) -> bool:
    """journal/<comment>.json is the permanent marker; journal/pending/<comment>.json lives only while SENDING / RECONCILE."""
    if not s.journal_writable:
        return False
    text = _dumps({"schema": JOURNAL_SCHEMA, "comment": comment, "phase": phase, "ts_ms": ts_ms, "cloid": cloid,
                   "reduce_only": reduce_only})
    _write_atomic(d / "journal" / f"{comment}.json", text)
    pending = d / "journal" / "pending" / f"{comment}.json"
    if phase in ("SENDING", "RECONCILE"):
        _write_atomic(pending, text)
    else:
        pending.unlink(missing_ok=True)
    return True


def _read_journal(p: Path) -> Dict[str, Any]:
    try:
        doc = json.loads(p.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _finish(d: Path, s: Mt5SimState, comment: str, ack: Dict[str, Any], phase: str) -> Dict[str, Any]:
    doc = ack_document(ack, s)
    _write_atomic(d / "outbox" / f"{comment}.json", _dumps(doc))          # durable ack first ...
    if phase:
        _write_journal(d, s, comment, phase, _now_floor(s), ack["cloid"], ack["reduce_only"])
    (d / "inbox" / f"{comment}.json").unlink(missing_ok=True)              # ... then the inbox command goes
    return doc


def _refuse(d: Path, s: Mt5SimState, comment: str, ack: Dict[str, Any], why: str) -> Dict[str, Any]:
    ack.update(status="rejected", reason=why, retcode=0)
    return _finish(d, s, comment, ack, "")


# ----------------------------------------------------------------------------------------------------- venue lookups (as the EA)

def _symbol_digits(s: Mt5SimState, sym: Optional[str]) -> int:
    spec = s.symbols.get(sym) if sym else None
    return spec.digits if spec is not None else 0


def _deals_of_order(s: Mt5SimState, order: int, ack: Dict[str, Any]) -> Decimal:
    """Volume and VWAP of the deals of ONE order: a later close carrying a rewritten copy of the comment is never added."""
    vol = Decimal(0)
    notional = Decimal(0)
    all_priced = True
    for x in s.deals:
        if x.order != order:
            continue
        if x.volume > 0:
            vol += x.volume
            if x.price > 0:
                notional += x.volume * x.price
            else:
                all_priced = False
        ack.update(deal=x.ticket, position_ticket=x.position_id, symbol=x.symbol, side=x.side)
    if vol > 0 and notional > 0 and all_priced:
        ack["price"] = notional / vol
    else:
        ack["price"] = None
    return vol


def find_by_comment(s: Mt5SimState, cmt: str, ack: Dict[str, Any]) -> int:
    """1 found (ack filled in), 0 not found, -1 unknowable (no server clock, or history unreadable and nothing found live)."""
    if not s.server_clock_ok:
        return -1
    if s.history_available:
        matched = [o for o in s.history_orders if _comment_matches(o.comment, cmt)]
        o = min(matched, key=lambda x: x.ticket) if matched else None
        order = o.ticket if o is not None else min((x.order for x in s.deals if _comment_matches(x.comment, cmt) and x.order > 0),
                                                   default=0)
        if order:
            ack["order"], ack["deal"] = order, 0
            filled = _deals_of_order(s, order, ack)
            initial, st = Decimal(0), "FILLED"
            if o is not None:
                st, initial = o.state, o.volume_initial
                by_order = o.volume_initial - o.volume_current
                if filled <= 0 and by_order > 0:
                    filled = by_order                                  # deals not synced yet: the order says what traded
                if not ack["symbol"]:
                    ack["symbol"] = o.symbol
                if o.side in ("BUY", "SELL"):
                    ack["side"] = o.side
            ack.update(price_digits=_symbol_digits(s, ack["symbol"]), reason="ALREADY_EXECUTED")
            if filled > 0:
                full = o is None or initial <= 0 or filled >= initial
                ack.update(volume_filled=filled, status="filled" if full else "partially_filled",
                           retcode=RC_DONE if full else RC_DONE_PARTIAL)
                return 1
            ack["retcode"] = 0
            ack["status"] = "unknown" if st in ("FILLED", "PARTIAL") else \
                {"CANCELED": "cancelled", "REJECTED": "rejected", "EXPIRED": "expired"}.get(st, "placed")
            return 1
    for p in reversed(s.positions):
        if _comment_matches(p.comment, cmt):
            ack.update(position_ticket=p.ticket, volume_filled=p.volume, price=p.price_open, symbol=p.symbol, side=p.side,
                       price_digits=_symbol_digits(s, p.symbol), retcode=RC_DONE, status="filled", reason="ALREADY_EXECUTED")
            return 1
    for w in reversed(s.working_orders):
        if _comment_matches(w.comment, cmt):
            ack.update(order=w.ticket, symbol=w.symbol, retcode=RC_PLACED, status="placed", reason="ALREADY_EXECUTED")
            return 1
    if not s.history_available:
        return -1
    return 0


def daily_pnl(s: Mt5SimState) -> Optional[Decimal]:
    """Since UTC midnight: trade deals + commission / charge deals + floating. None (fail closed) without a clock or history."""
    if not s.server_clock_ok or not s.history_available:
        return None
    return s.realized_today + s.charges_today + sum((p.profit + p.swap for p in s.positions), Decimal(0))


def trading_allowed(s: Mt5SimState) -> bool:
    return s.connected and s.trade_allowed


# ----------------------------------------------------------------------------------------------------- the simulated server

def _apply_deal(s: Mt5SimState, req: Mapping[str, Any]) -> Dict[str, Any]:
    """MT5 market-deal semantics. Hedging: with position = ticket it closes (part of) that ticket and refuses a ticket that is gone
    (10036); without it, it opens a new position. Netting: one position per symbol, and MqlTradeRequest.position is NOT enforced
    unless netting_honours_position: an opposite deal larger than the position FLIPS it (counted in s.flips), and a deal on a flat
    symbol opens one, whatever ticket the request named."""
    sym, side, vol, ticket = req["symbol"], req["type"], req["volume"], req["position"]
    spec = s.symbols[sym]
    price = spec.ask if side == "BUY" else spec.bid
    if s.margin_mode == "HEDGING":
        if ticket:
            pos = next((p for p in s.positions if p.ticket == ticket), None)
            if pos is None:
                return {"retcode": RC_POSITION_CLOSED}
            if pos.side == side or pos.symbol != sym:
                return {"retcode": RC_INVALID}
            if vol > pos.volume:
                return {"retcode": RC_INVALID_VOLUME}
            pos.volume -= vol
            if pos.volume == 0:
                s.positions.remove(pos)
            pos_id = pos.ticket
        else:
            pos_id = s.ticket()
            s.positions.append(SimPosition(pos_id, sym, side, vol, price, req["comment"], req["magic"]))
        order = pos_id if not ticket else s.ticket()
    else:
        pos = next((p for p in s.positions if p.symbol == sym), None)
        if s.netting_honours_position and ticket and (pos is None or pos.ticket != ticket):
            return {"retcode": RC_POSITION_CLOSED}
        order = s.ticket()
        if pos is None:
            pos = SimPosition(order, sym, side, vol, price, req["comment"], req["magic"])
            s.positions.append(pos)
        elif pos.side == side:
            pos.volume += vol
        elif vol < pos.volume:
            pos.volume -= vol
        elif vol == pos.volume:
            s.positions.remove(pos)
        else:
            s.flips += 1
            pos.side, pos.volume = side, vol - pos.volume
        pos_id = pos.ticket
    deal = s.ticket()
    (s.unsynced_deals if s.deal_sync_lag else s.deals).append(
        SimDeal(deal, order, pos_id, sym, side, vol, price, req["comment"], req["magic"]))
    s.history_orders.append(SimOrder(order, sym, req["comment"], req["magic"], "FILLED", side, vol, Decimal(0)))
    return {"retcode": RC_DONE, "order": order, "deal": deal, "volume": vol, "price": price, "position_id": pos_id}


def _order_send(s: Mt5SimState, req: Dict[str, Any]) -> Dict[str, Any]:
    s.sent_requests.append(dict(req))
    if s.before_order_send is not None:
        s.before_order_send(s, req)
    forced, s.send_retcode = s.send_retcode, None
    if forced is not None and forced not in (RC_DONE, RC_DONE_PARTIAL):
        if forced in AMBIGUOUS_RETCODES and s.fill_on_ambiguous:
            _apply_deal(s, req)                                   # it filled; the answer was lost
        if forced == RC_PLACED:
            order = s.ticket()
            s.working_orders.append(SimOrder(order, req["symbol"], req["comment"], req["magic"], "PLACED", req["type"],
                                             req["volume"], req["volume"]))
            return {"retcode": RC_PLACED, "order": order, "deal": 0, "volume": Decimal(0), "price": Decimal(0)}
        return {"retcode": forced, "order": 0, "deal": 0, "volume": Decimal(0), "price": Decimal(0)}
    res = {"order": 0, "deal": 0, "volume": Decimal(0), "price": Decimal(0), **_apply_deal(s, req)}
    if s.done_without_deal and res["retcode"] == RC_DONE:
        s.done_without_deal = False
        res.update(deal=0, price=Decimal(0))                      # an ECN answer without its deal ticket or price
    return res


def _fill_from_order_deals(s: Mt5SimState, order: int, c: Mapping[str, Any], ack: Dict[str, Any]) -> bool:
    found = False
    if order and s.server_clock_ok and s.history_available:
        before = ack["deal"]
        ack["deal"] = 0
        vol = _deals_of_order(s, order, ack)
        found = vol > 0 and bool(ack["deal"])
        if found and ack["volume_filled"] <= 0:
            ack["volume_filled"] = vol
        if not found:
            ack["deal"] = before
    if not ack["position_ticket"] and s.margin_mode != "HEDGING":
        pos = next((p for p in s.positions if p.symbol == c["symbol"]), None)
        if pos is not None:
            ack["position_ticket"] = pos.ticket
    return found and ack["price"] is not None and ack["price"] > 0


def _send_deal(d: Path, s: Mt5SimState, c: Mapping[str, Any], req: Dict[str, Any], ack: Dict[str, Any], fallback_position: int) -> None:
    if not _write_journal(d, s, c["comment"], "SENDING", _now_floor(s), c["cloid"], c["reduce_only"]) and not c["reduce_only"]:
        ack.update(status="rejected", reason="JOURNAL_WRITE_FAILED", retcode=0)
        return
    ack["sent"] = True
    res = _order_send(s, req)
    if s.crash_after_send:
        s.crash_after_send = False
        raise SimulatedCrash(c["comment"])
    rc = res["retcode"]
    ack.update(retcode=rc, order=res["order"], deal=res["deal"], price_digits=_symbol_digits(s, c["symbol"]))
    if rc in (RC_DONE, RC_DONE_PARTIAL):
        pos_id = res.get("position_id", 0) if res["deal"] else 0
        ack.update(status="filled" if rc == RC_DONE else "partially_filled", reason="OK", volume_filled=res["volume"],
                   price=res["price"], position_ticket=pos_id or fallback_position or res["order"])
        if not res["deal"] or not res["price"] or res["price"] <= 0:
            ack["needs_reconcile"] = not _fill_from_order_deals(s, res["order"], c, ack)
    elif rc == RC_PLACED:
        ack.update(status="placed", reason="OK")
    elif rc in AMBIGUOUS_RETCODES:
        if find_by_comment(s, c["comment"], ack) != 1:
            ack.update(status="unknown", reason="ORDER_SEND_UNKNOWN")
    else:
        ack.update(status="rejected", reason="ORDER_SEND_REJECTED")


# ----------------------------------------------------------------------------------------------------- openings / reductions (as the EA)

def opening_refusal(c: Mapping[str, Any], s: Mt5SimState, d: Path) -> Tuple[str, Dict[str, Decimal]]:
    inp, out = s.inputs, {}
    if not inp.valid():
        return "INPUTS_INVALID", out
    if not inp.live_armed:
        return "EA_DISARMED", out
    if s.halt or _halt_present(d):
        return "GLOBAL_HALT", out
    if s.trade_mode == "CONTEST":
        return "ACCOUNT_CONTEST_REFUSED", out
    if s.trade_mode not in ("REAL", "DEMO"):
        return "ACCOUNT_TRADE_MODE_UNKNOWN", out
    if inp.require_real_account and s.trade_mode != "REAL":
        return "ACCOUNT_NOT_REAL", out
    if s.margin_mode not in ("HEDGING", "NETTING"):
        return "MARGIN_MODE_UNSUPPORTED", out
    if not trading_allowed(s):
        return "TRADING_NOT_ALLOWED", out
    if c["symbol"] not in inp.allowed():
        return "SYMBOL_NOT_ALLOWED", out
    spec = s.symbols.get(c["symbol"])
    if spec is None or not spec.selected:
        return "SYMBOL_UNAVAILABLE", out
    buy = c["side"] == "BUY"
    if not (spec.trade_mode == "FULL" or (buy and spec.trade_mode == "LONGONLY") or (not buy and spec.trade_mode == "SHORTONLY")):
        return "SYMBOL_TRADE_DISABLED", out
    bid, ask, point = spec.bid, spec.ask, spec.point
    if bid <= 0 or ask < bid:
        return "QUOTE_INVALID", out
    if (ask - bid) / point > inp.max_spread_points:
        return "SPREAD_TOO_WIDE", out
    if s.currency != "USD":
        return "ACCOUNT_CURRENCY_NOT_USD", out
    pnl = daily_pnl(s)
    if pnl is None:
        return "DAILY_PNL_UNAVAILABLE", out
    if pnl <= -inp.max_daily_loss_usd:
        return "DAILY_LOSS_LIMIT", out
    if spec.volume_step <= 0 or spec.volume_min <= 0 or spec.volume_max <= 0:
        return "SYMBOL_UNAVAILABLE", out
    if _decimal_places(c["volume"]) > _step_digits(spec.volume_step):
        return "VOLUME_OFF_STEP", out
    vol = Decimal(c["volume"])
    if not _on_step(vol, spec.volume_step):
        return "VOLUME_OFF_STEP", out
    if vol < spec.volume_min:
        return "BELOW_MIN_LOT", out
    if vol > inp.max_lot_per_order:
        return "ABOVE_MAX_LOT_PER_ORDER", out
    if vol > spec.volume_max:
        return "ABOVE_BROKER_MAX_LOT", out
    tick = spec.tick_size if spec.tick_size is not None else point
    min_dist = spec.stops_level * point
    if c["sl"] is None:
        return "STOP_LOSS_MISSING", out
    if _decimal_places(c["sl"]) > spec.digits:
        return "STOP_LOSS_OFF_POINT", out
    sl = Decimal(c["sl"])
    if tick > point and not _on_step(sl, tick):
        return "STOP_LOSS_OFF_POINT", out
    if buy and not sl < bid or not buy and not sl > ask:
        return "STOP_LOSS_WRONG_SIDE", out
    if (bid - sl if buy else sl - ask) < min_dist:
        return "STOP_LOSS_INSIDE_STOPS_LEVEL", out
    tp = Decimal(0)
    if c["tp"] is not None:
        if _decimal_places(c["tp"]) > spec.digits:
            return "TAKE_PROFIT_OFF_POINT", out
        tp = Decimal(c["tp"])
        if tick > point and not _on_step(tp, tick):
            return "TAKE_PROFIT_OFF_POINT", out
        if buy and not tp > ask or not buy and not tp < bid:
            return "TAKE_PROFIT_WRONG_SIDE", out
        if (tp - bid if buy else ask - tp) < min_dist:
            return "TAKE_PROFIT_INSIDE_STOPS_LEVEL", out
    return "", {"volume": vol, "sl": sl, "tp": tp, "bid": bid, "ask": ask}


def _execute_open(d: Path, s: Mt5SimState, c: Mapping[str, Any], ack: Dict[str, Any]) -> None:
    why, v = opening_refusal(c, s, d)
    if why:
        ack.update(status="rejected", reason=why, retcode=0)
        return
    buy = c["side"] == "BUY"
    spec = s.symbols[c["symbol"]]
    req = {"action": "DEAL", "symbol": c["symbol"], "volume": v["volume"], "type": c["side"], "price": v["ask"] if buy else v["bid"],
           "sl": v["sl"], "tp": v["tp"], "deviation": min(c["deviation_points"], s.inputs.deviation_points),
           "magic": s.inputs.magic_number, "comment": c["comment"], "position": 0, "filling": filling_for(spec, False)}
    if s.order_check_retcode:
        ack.update(status="rejected", reason="ORDER_CHECK_FAILED", retcode=s.order_check_retcode)
        return
    _send_deal(d, s, c, req, ack, 0)


def reduce_target(c: Mapping[str, Any], s: Mt5SimState) -> Tuple[str, Optional[SimPosition]]:
    hedging = s.margin_mode == "HEDGING"
    if hedging:
        pos = next((p for p in s.positions if p.ticket == c["position_ticket"]), None) if c["position_ticket"] is not None else None
        if pos is None or pos.symbol != c["symbol"]:
            return "REDUCE_ONLY_POSITION_NOT_FOUND", None
    elif s.margin_mode in ("NETTING", "EXCHANGE"):
        pos = next((p for p in s.positions if p.symbol == c["symbol"]), None)
        if pos is None:
            return "REDUCE_ONLY_WOULD_OPEN_OR_FLIP", None
        if c["position_ticket"] is not None and c["position_ticket"] != pos.ticket:
            return "REDUCE_ONLY_POSITION_NOT_FOUND", None
    else:
        return "MARGIN_MODE_UNSUPPORTED", None
    closes = (pos.side == "BUY" and c["side"] == "SELL") or (pos.side == "SELL" and c["side"] == "BUY")
    if not closes:
        return ("REDUCE_ONLY_WRONG_SIDE" if hedging else "REDUCE_ONLY_WOULD_OPEN_OR_FLIP"), None
    if pos.volume <= 0:
        return ("REDUCE_ONLY_POSITION_NOT_FOUND" if hedging else "REDUCE_ONLY_WOULD_OPEN_OR_FLIP"), None
    return "", pos


def _execute_reduce(d: Path, s: Mt5SimState, c: Mapping[str, Any], ack: Dict[str, Any]) -> None:
    spec = s.symbols.get(c["symbol"])
    if spec is None or not spec.selected:
        ack.update(status="rejected", reason="SYMBOL_UNAVAILABLE")
        return
    why, pos = reduce_target(c, s)
    if why or pos is None:
        ack.update(status="rejected", reason=why)
        return
    if spec.volume_step <= 0:
        ack.update(status="rejected", reason="SYMBOL_UNAVAILABLE")
        return
    vol = min(Decimal(c["volume"]), pos.volume)                          # never more than the position: cannot open or flip
    if spec.volume_max > 0:
        vol = min(vol, spec.volume_max)
    vol = _floor_step(vol, spec.volume_step)
    if vol <= 0:
        ack.update(status="rejected", reason="REDUCE_ONLY_NOTHING_TO_REDUCE")
        return
    why, pos = reduce_target(c, s)
    if why or pos is None:
        ack.update(status="rejected", reason=why)
        return
    if vol > pos.volume:
        vol = _floor_step(pos.volume, spec.volume_step)
    if vol <= 0:
        ack.update(status="rejected", reason="REDUCE_ONLY_NOTHING_TO_REDUCE")
        return
    buy = c["side"] == "BUY"
    req = {"action": "DEAL", "symbol": c["symbol"], "volume": vol, "type": c["side"], "price": spec.ask if buy else spec.bid,
           "sl": Decimal(0), "tp": Decimal(0), "deviation": max(c["deviation_points"], s.inputs.deviation_points),
           "magic": s.inputs.magic_number, "comment": c["comment"], "position": pos.ticket, "filling": filling_for(spec, True)}
    _send_deal(d, s, c, req, ack, pos.ticket)


# ----------------------------------------------------------------------------------------------------- one command, one cycle

def _read_inbox(d: Path, s: Mt5SimState, name: str, peek: bool = False) -> Optional[bytes]:
    """ReadAllBytes: None = not readable this tick (-1)."""
    if name in s.unreadable or (not peek and name in s.unreadable_on_run):
        return None
    try:
        return (d / "inbox" / name).read_bytes()
    except OSError:
        return None


def _quarantine(d: Path, s: Mt5SimState, name: str) -> None:
    s.quarantine_seq += 1
    os.replace(d / "inbox" / name, d / "quarantine" / f"q{_now_floor(s)}_{s.quarantine_seq}_{s.quarantine_seq}.bad")


def _process_command_file(d: Path, s: Mt5SimState, name: str, acks: List[Dict[str, Any]]) -> bool:
    """The EA's ProcessCommandFile: True = handled, False = skipped this tick (unreadable)."""
    if not inbox_name_valid(name):
        _quarantine(d, s, name)
        return True
    stem = name[:-5]
    inbox = d / "inbox"
    ack = _new_ack(stem)
    if (d / "outbox" / name).exists():                                     # (1) handled once already
        (inbox / name).unlink(missing_ok=True)
        return True
    if (d / "journal" / name).exists():                                    # (2) handed to OrderSend before: never resend
        jt = _read_journal(d / "journal" / name)
        ack.update(cloid=jt.get("cloid"), reduce_only=jt.get("reduce_only"))
        if find_by_comment(s, stem, ack) != 1:
            ack.update(status="unknown", reason="SEND_INTERRUPTED", retcode=0)
        ack["idempotent"] = True
        acks.append(_finish(d, s, stem, ack, "RECONCILE" if needs_reconcile(ack) else "FINAL"))
        return True
    raw = _read_inbox(d, s, name)                                          # (3) integrity
    if raw is None:
        return False
    why, c = ("BAD_COMMAND_SIZE", {}) if not 0 < len(raw) <= CMD_MAX_BYTES else verify_and_parse(raw, stem)
    if why:
        acks.append(_refuse(d, s, stem, ack, why))
        return True
    ack.update(cloid=c["cloid"], symbol=c["symbol"], side=c["side"], reduce_only=c["reduce_only"])
    seen = find_by_comment(s, stem, ack)                                   # (4) idempotency before any OrderSend
    if seen == 1:
        ack["idempotent"] = True
        acks.append(_finish(d, s, stem, ack, "RECONCILE" if needs_reconcile(ack) else "FINAL"))
        return True
    if seen < 0 and not c["reduce_only"]:
        acks.append(_refuse(d, s, stem, ack, "HISTORY_UNAVAILABLE"))
        return True
    why = time_refusal(c, s)                                               # (5) expiry
    if why:
        acks.append(_refuse(d, s, stem, ack, why))
        return True
    if c["reduce_only"]:                                                   # (6) route
        _execute_reduce(d, s, c, ack)
    else:
        _execute_open(d, s, c, ack)
    phase = "" if not ack["sent"] else ("RECONCILE" if needs_reconcile(ack) else "FINAL")
    acks.append(_finish(d, s, stem, ack, phase))
    return True


def _peek_reduce_only(d: Path, s: Mt5SimState, name: str) -> int:
    raw = _read_inbox(d, s, name, peek=True)
    if raw is None:
        return -1
    if not 0 < len(raw) <= CMD_MAX_BYTES:
        return 0
    return 1 if b'"reduce_only":true' in raw else 0


def _process_inbox(d: Path, s: Mt5SimState) -> List[Dict[str, Any]]:
    """The EA's ProcessInbox: every reduction before any opening; skipped files never use up the opening budget."""
    acks: List[Dict[str, Any]] = []
    s.inbox_unreadable = 0
    names = sorted(p.name for p in (d / "inbox").iterdir() if p.is_file() and p.name.lower().endswith(".json"))[:MAX_INBOX_SCAN]
    s.inbox_pending = len(names)
    reduces: List[str] = []
    opens: List[str] = []
    for n in names:
        if not inbox_name_valid(n):
            _process_command_file(d, s, n, acks)
            continue
        kind = _peek_reduce_only(d, s, n)
        if kind < 0:
            s.inbox_unreadable += 1
            continue
        (reduces if kind == 1 else opens).append(n)
    left = len(reduces)
    for n in reduces[:MAX_REDUCTIONS_PER_TICK]:
        if _process_command_file(d, s, n, acks):
            left -= 1
    if left > 0 or s.inbox_unreadable > 0:
        return acks
    done = 0
    for n in opens:
        if done >= MAX_CMDS_PER_TICK:
            break
        if _process_command_file(d, s, n, acks):
            done += 1
    return acks


def _outbox_terminal(doc: Mapping[str, Any]) -> bool:
    st = doc.get("status")
    return st in ("rejected", "cancelled", "expired") or (st in ("filled", "partially_filled") and doc.get("deal") is not None)


def _reconcile_one(d: Path, s: Mt5SimState, name: str, now: int) -> None:
    pending = d / "journal" / "pending" / name
    if not inbox_name_valid(name):
        pending.unlink(missing_ok=True)
        return
    stem = name[:-5]
    if (d / "inbox" / name).exists():
        return
    doc = _read_journal(pending)
    if not doc:
        return
    ts, cloid, reduce_only = doc.get("ts_ms") or 0, doc.get("cloid"), doc.get("reduce_only")
    if ts <= 0 or now - ts > RECONCILE_MAX_AGE_MS:
        _write_journal(d, s, stem, "ABANDONED", ts, cloid, reduce_only)
        return
    out = d / "outbox" / name
    has_out = out.exists()
    if doc.get("phase") == "SENDING" and has_out and _outbox_terminal(_read_journal(out)):
        _write_journal(d, s, stem, "FINAL", ts, cloid, reduce_only)
        return
    ack = _new_ack(stem)
    ack.update(cloid=cloid, reduce_only=reduce_only, idempotent=True)
    if find_by_comment(s, stem, ack) == 1:
        if ack["status"] != "placed" or not has_out:
            _write_atomic(out, _dumps(ack_document(ack, s)))
            _write_journal(d, s, stem, "RECONCILE" if needs_reconcile(ack) else "FINAL", ts, cloid, reduce_only)
        return
    if not has_out:
        ack.update(status="unknown", reason="SEND_INTERRUPTED", retcode=0)
        _write_atomic(out, _dumps(ack_document(ack, s)))
        _write_journal(d, s, stem, "RECONCILE", ts, cloid, reduce_only)


def _reconcile_pass(d: Path, s: Mt5SimState) -> None:
    """Only journal/pending is scanned, RECONCILE_PER_TICK markers per pass, round robin."""
    now = _now_floor(s)
    if now - s.last_reconcile_ms < RECONCILE_EVERY_MS:
        return
    s.last_reconcile_ms = now
    names = sorted(p.name for p in (d / "journal" / "pending").iterdir() if p.is_file() and p.name.lower().endswith(".json"))
    names = names[:MAX_INBOX_SCAN]
    if not names:
        return
    start = s.reconcile_index % len(names)
    todo = min(len(names), RECONCILE_PER_TICK)
    for k in range(todo):
        _reconcile_one(d, s, names[(start + k) % len(names)], now)
    s.reconcile_index = start + todo


def _cancel_pending(s: Mt5SimState) -> None:
    for o in list(s.working_orders):
        if o.magic == s.inputs.magic_number:
            s.working_orders.remove(o)
            s.cancelled_orders.append(o.ticket)
            s.history_orders.append(SimOrder(o.ticket, o.symbol, o.comment, o.magic, "CANCELED", o.side, o.volume_initial,
                                             o.volume_current))


def _masked_login(login: int) -> str:
    t = str(login)
    return "***" if len(t) <= 3 else "*" * (len(t) - 3) + t[-3:]


def heartbeat_document(s: Mt5SimState) -> Dict[str, Any]:
    """The EA's HeartbeatJson, key for key (symbol_specs read from the terminal's live SymbolInfo)."""
    specs: Dict[str, Any] = {}
    for sym in s.inputs.allowed():
        spec = s.symbols.get(sym)
        if spec is None or not spec.selected:
            specs[sym] = {"available": False}
            continue
        q = Decimal(1).scaleb(-spec.digits)
        specs[sym] = {"available": True, "point": spec.point, "digits": spec.digits,
                      "tick_size": spec.tick_size if spec.tick_size is not None else spec.point,
                      "volume_min": spec.volume_min, "volume_step": spec.volume_step, "volume_max": spec.volume_max,
                      "stops_level": spec.stops_level, "trade_mode": spec.trade_mode,
                      "spread_points": int(((spec.ask - spec.bid) / spec.point).to_integral_value()), "bid": spec.bid.quantize(q),
                      "ask": spec.ask.quantize(q), "tick_time_msc_server": None}
    pnl = daily_pnl(s)
    return {"schema": HEARTBEAT_SCHEMA, "ts_ms": _now_floor(s), "ea": EA_NAME, "ea_version": EA_VERSION,
            "account_login_masked": _masked_login(s.login), "trade_mode": s.trade_mode, "margin_mode": s.margin_mode,
            "currency": s.currency, "live_armed": s.inputs.live_armed, "require_real_account": s.inputs.require_real_account,
            "inputs_ok": s.inputs.valid(), "global_halt": s.halt, "connected": s.connected, "trade_allowed": trading_allowed(s),
            "equity": s.equity, "balance": s.balance, "free_margin": s.free_margin, "margin_level": s.margin_level,
            "open_positions_count": len(s.positions), "daily_pnl": pnl, "max_lot_per_order": s.inputs.max_lot_per_order,
            "max_spread_points": s.inputs.max_spread_points, "max_daily_loss_usd": s.inputs.max_daily_loss_usd,
            "magic": s.inputs.magic_number, "inbox_pending": s.inbox_pending, "inbox_unreadable": s.inbox_unreadable,
            "symbol_specs": specs}


def write_heartbeat(d: Path, s: Mt5SimState) -> Dict[str, Any]:
    doc = heartbeat_document(s)
    p = d / "heartbeat.json"
    _write_atomic(p, _dumps(doc))
    os.utime(p, ns=(s.now_ms * 1_000_000, s.now_ms * 1_000_000))   # written "now" on the PC clock
    return doc


def simulate_ea_cycle(bridge_dir: Union[str, Path], state: Mt5SimState) -> Dict[str, Any]:
    """One OnTimer of ApexLiveBridgeEA against `state`: GLOBAL_HALT (cancel this magic's pending orders), the inbox (every
    reduction first, then up to 16 openings), the reconcile pass, then the heartbeat. Returns {"acks": [ack documents written this
    cycle], "halt": bool, "heartbeat": doc}. SimulatedCrash propagates (state.crash_after_send): the files are left exactly as a dead
    terminal would leave them."""
    d = Path(bridge_dir)
    for sub in ("inbox", "outbox", "journal", "journal/pending", "quarantine"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    state.halt = _halt_present(d)
    if state.halt:
        _cancel_pending(state)
    acks = _process_inbox(d, state)
    _reconcile_pass(d, state)
    hb = write_heartbeat(d, state)
    return {"acks": acks, "halt": state.halt, "heartbeat": hb}


def write_signed_command(bridge_dir: Union[str, Path], cmd: Mapping[str, Any]) -> Path:
    """Test helper for commands the transport would refuse to build (a missing stop loss, an off-step lot): the same envelope, key
    order and SHA-256 digest as build_mt5_command, written into the inbox. Never used on a live bridge."""
    body = {k: v for k, v in cmd.items() if k != "digest"}
    body["digest"] = hashlib.sha256(T.dumps_exact(body).encode("utf-8")).hexdigest()
    p = Path(bridge_dir) / "inbox" / f"{cmd['comment']}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(T.dumps_exact(body).encode("utf-8"))
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    """python -m apex.live.mt5_ea_verifier [path]: prints the contract report; exit 0 only when every check passes."""
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    rep = verify_mql5_ea_contract(args[0] if args else None)
    print(json.dumps(rep, indent=1, sort_keys=True))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
