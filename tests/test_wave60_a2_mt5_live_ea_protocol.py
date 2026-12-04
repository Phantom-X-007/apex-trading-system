"""Wave 60 PR-A2: static and structural protocol checks of mt5/APEX_Live_Execution_Bridge.mq5 and its IC Markets preset.

Nothing here runs MetaTrader. The checks read the EA source with comments and string literals handled, and pin it against the Python
side it talks to: apex/live/deribit_mt5_pred_transports.py (build_mt5_command, mt5_comment, normalize_mt5_result, MT5 constants) and
apex/live/mt5_gold_fx_exec.py (symbols, clock slack). A Python reference signer documents the HMAC-SHA256 wire format the EA verifies.
"""
from __future__ import annotations

import codecs
import hashlib
import hmac
import json
import re
import secrets
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from apex.live import deribit_mt5_pred_transports as T
from apex.live import mt5_gold_fx_exec as R

ROOT = Path(__file__).resolve().parents[1]
EA = ROOT / "mt5" / "APEX_Live_Execution_Bridge.mq5"
PRESET = ROOT / "mt5" / "sets" / "APEX_Live_Execution_Bridge_ICMarkets.set"
SRC = EA.read_text(encoding="ascii")
BRIDGE_SCHEMA = "apex.mt5_live_bridge.v1"


# ----------------------------------------------------------------------------------------------------------------- source helpers
def strip_comments(src: str) -> str:
    """The source with // and /* */ comments blanked (string and char literals kept), so a guard written only in a comment never
    counts."""
    out: List[str] = []
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c in "\"'":
            j = i + 1
            while j < n and src[j] != c:
                j += 2 if src[j] == "\\" else 1
            out.append(src[i:j + 1])
            i = j + 1
        elif src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            assert j >= 0, "unterminated block comment"
            i = j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def strip_literals(code: str) -> str:
    """Code with every string / char literal emptied (for brace balance and token scans)."""
    return re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', '""', code)


CODE = strip_comments(SRC)
BARE = strip_literals(CODE)


def function_body(name: str) -> str:
    """The body of a free function or CJsonObject method, braces included."""
    m = re.search(rf"(?m)^[A-Za-z_][\w ]*?\b(?:CJsonObject::)?{name}\s*\([^;{{]*\)\s*(?:const\s*)?\{{", CODE)
    assert m, f"function {name} not found"
    return _slice_balanced(CODE, m.end() - 1)


def _slice_balanced(code: str, start: int) -> str:
    depth, i, n = 0, start, len(code)
    while i < n:
        c = code[i]
        if c in "\"'":
            j = i + 1
            while j < n and code[j] != c:
                j += 2 if code[j] == "\\" else 1
            i = j + 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return code[start:i + 1]
        i += 1
    raise AssertionError("unbalanced")


def ea_inputs() -> Dict[str, Tuple[str, str]]:
    out: Dict[str, Tuple[str, str]] = {}
    for typ, name, default in re.findall(r"(?m)^input\s+(\w+)\s+(\w+)\s*=\s*(.+?);", CODE):
        assert name not in out
        out[name] = (typ, default.strip())
    return out


def ea_define(name: str) -> str:
    m = re.search(rf"(?m)^#define\s+{name}\s+(.+?)\s*$", CODE)
    assert m, f"#define {name} missing"
    return m.group(1)


def ea_string_table(name: str) -> List[str]:
    m = re.search(rf"const\s+string\s+{name}\[\]\s*=\s*\{{(.*?)\}};", CODE, re.S)
    assert m, f"table {name} missing"
    return re.findall(r'"([^"]*)"', m.group(1))


def preset() -> Dict[str, str]:
    raw = PRESET.read_bytes()
    assert raw.startswith(codecs.BOM_UTF16_LE)
    out: Dict[str, str] = {}
    for line in raw.decode("utf-16").splitlines():
        if line and not line.startswith(";"):
            key, rest = line.split("=", 1)
            assert key not in out, f"duplicate preset key {key}"
            out[key] = rest.split("||")[0]
    return out


def mql_default(typ: str, default: str) -> str:
    if typ == "string":
        assert default.startswith('"') and default.endswith('"')
        return default[1:-1].replace("\\\\", "\\")
    return default


# ----------------------------------------------------------------------------------------------------------------- reference signer
def sign_command(secret: bytes, op: str, ts_ms: int, nonce: str, args_raw: str) -> bytes:
    """The bytes APEX Stage 4 writes to commands/cmd_*.json. args_raw is written ONCE (dumps_exact) and both the HMAC and the file
    carry those exact bytes; the EA recomputes HMAC-SHA256(secret, schema \\n op \\n ts_ms \\n nonce \\n args_raw)."""
    msg = f"{BRIDGE_SCHEMA}\n{op}\n{ts_ms}\n{nonce}\n{args_raw}".encode("ascii")
    mac = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return ('{"schema":"%s","op":%s,"ts_ms":%d,"nonce":"%s","args":%s,"hmac_sha256":"%s"}'
            % (BRIDGE_SCHEMA, json.dumps(op), ts_ms, nonce, args_raw, mac)).encode("ascii")


def _raw_object_after(text: str, key: str) -> str:
    """The exact text of the JSON object value of a top-level key (what the EA's CJsonObject keeps as raw)."""
    i = text.index(f'"{key}":') + len(key) + 3
    while text[i] in " \t\r\n":
        i += 1
    assert text[i] == "{"
    depth, j, in_str = 0, i, False
    while j < len(text):
        c = text[j]
        if in_str:
            if c == "\\":
                j += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[i:j + 1]
        j += 1
    raise ValueError("unterminated")


def reference_verify(secret: bytes, data: bytes) -> Optional[str]:
    """A Python mirror of the EA's authentication order: envelope shape, HMAC over the exact raw bytes, then None (freshness and
    replay are clock / state checks, tested structurally on the EA)."""
    text = data.decode("ascii")
    doc = json.loads(text)
    if set(doc) != {"schema", "op", "ts_ms", "nonce", "args", "hmac_sha256"} or doc["schema"] != BRIDGE_SCHEMA:
        return "ENVELOPE_INVALID"
    ts_raw = re.search(r'"ts_ms":(-?\d+)', text).group(1)
    msg = f"{BRIDGE_SCHEMA}\n{doc['op']}\n{ts_raw}\n{doc['nonce']}\n{_raw_object_after(text, 'args')}".encode("ascii")
    if not hmac.compare_digest(hmac.new(secret, msg, hashlib.sha256).hexdigest(), doc["hmac_sha256"]):
        return "AUTH_HMAC_INVALID"
    return None


# ================================================================================================================ file hygiene
def test_ea_is_ascii_lf_and_balanced():
    raw = EA.read_bytes()
    assert raw and b"\r" not in raw and b"\x00" not in raw and all(b < 128 for b in raw)
    for open_c, close_c in ("{}", "()", "[]"):
        depth = 0
        for ch in BARE:
            depth += (ch == open_c) - (ch == close_c)
            assert depth >= 0, f"stray {close_c}"
        assert depth == 0, f"unbalanced {open_c}{close_c}"


def test_preset_is_utf16_crlf_like_the_other_mt5_presets():
    raw = PRESET.read_bytes()
    assert raw.startswith(codecs.BOM_UTF16_LE)
    text = raw.decode("utf-16")
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")


def test_lifecycle_hooks_strict_and_ctrade():
    assert re.search(r"(?m)^#property\s+strict\s*$", CODE)
    assert re.search(r"(?m)^#include\s+<Trade\\Trade\.mqh>\s*$", CODE)
    assert re.search(r"(?m)^CTrade\s+g_trade;", CODE)
    for sig in (r"int\s+OnInit\s*\(\s*(void)?\s*\)", r"void\s+OnDeinit\s*\(\s*const\s+int\s+reason\s*\)",
                r"void\s+OnTimer\s*\(\s*(void)?\s*\)", r"void\s+OnTick\s*\(\s*(void)?\s*\)"):
        assert len(re.findall(rf"(?m)^{sig}", CODE)) == 1, sig
    assert "EventSetMillisecondTimer(InpTimerMs)" in function_body("OnInit")
    assert "EventKillTimer()" in function_body("OnDeinit")


def test_no_network_dll_or_conditional_compilation():
    for banned in ("#import", "WebRequest", "SocketCreate", "SocketConnect", "SendNotification", "SendMail", "SendFTP", "#ifdef",
                   "#ifndef", "#if ", "http://", "https://", "ExpertRemove"):
        assert banned not in CODE, banned


# ================================================================================================================ disarmed defaults
def test_shipped_disarmed_and_real_account_defaults():
    inp = ea_inputs()
    assert inp["InpLiveArmed"] == ("bool", "false")
    assert inp["InpRequireRealAccount"] == ("bool", "true")
    assert inp["InpMagicNumber"] == ("long", "260420")
    assert inp["InpTimerMs"] == ("int", "250")
    assert inp["InpMaxCommandAgeMs"] == ("int", "5000")
    assert inp["InpSharedSecretHex"] == ("string", '""')
    # InpLiveArmed is read in exactly one place: the opening path. Nothing ever assigns it.
    users = [f for f in ("OpOpen", "OpReduce", "OpFlatten", "RunFlatten", "FlattenAll", "HandleCommandFile", "OnTimer")
             if "InpLiveArmed" in function_body(f)]
    assert users == ["OpOpen"]
    assert not re.search(r"(?m)^(?!input\b).*\bInpLiveArmed\s*=[^=]", CODE)


def test_preset_matches_inputs_and_ships_safe_values():
    inp = ea_inputs()
    p = preset()
    assert set(p) == set(inp), set(p) ^ set(inp)
    for name, (typ, default) in inp.items():
        assert p[name] == mql_default(typ, default), name
    assert p["InpLiveArmed"] == "false"
    assert p["InpMagicNumber"] == "260420"
    assert p["InpMaxLotsPerOrder"] == "0.10"
    assert p["InpMaxSpreadPoints"] == "45"
    assert p["InpTimerMs"] == "250"
    assert p["InpRequireRealAccount"] == "true"
    assert p["InpSharedSecretHex"] == ""


# ================================================================================================================ account guard
def test_contest_refused_unconditionally_and_demo_when_real_required():
    init = function_body("OnInit")
    contest = re.search(r"if\s*\(\s*mode\s*==\s*ACCOUNT_TRADE_MODE_CONTEST\s*\)\s*\{[^}]*return\s+INIT_FAILED;", init)
    assert contest, "OnInit must return INIT_FAILED on a CONTEST account with no input in the condition"
    assert "Inp" not in contest.group(0).split(")")[0]
    assert re.search(r"if\s*\(\s*InpRequireRealAccount\s*&&\s*mode\s*==\s*ACCOUNT_TRADE_MODE_DEMO\s*\)\s*\{[^}]*return\s+INIT_FAILED;",
                     init)
    # the contest check comes before anything else in OnInit
    assert init.index("ACCOUNT_TRADE_MODE_CONTEST") < init.index("CryptoSelfTest") < init.index("EventSetMillisecondTimer")
    pol = function_body("AccountPolicyRefusal")
    assert '"MT5_CONTEST_ACCOUNT_REFUSED"' in pol and '"MT5_REAL_ACCOUNT_REQUIRED"' in pol
    assert "AccountPolicyRefusal()" in function_body("OpOpen")            # checked again at every opening


# ================================================================================================================ HMAC authentication
def test_sha256_from_cryptencode_and_hmac_construction():
    sha = function_body("Sha256")
    assert "CryptEncode(CRYPT_HASH_SHA256" in sha and "== 32" in sha
    h = function_body("HmacSha256")
    assert "0x36" in h and "0x5c" in h and "HMAC_BLOCK" in h and "Sha256(key, k)" in h
    assert ea_define("HMAC_BLOCK") == "64"


def test_crypto_known_answers_in_ea_match_python():
    kat = function_body("CryptoSelfTest")
    assert hashlib.sha256(b"abc").hexdigest() in kat
    assert hmac.new(b"Jefe", b"what do ya want for nothing?", hashlib.sha256).hexdigest() in kat
    tc6 = hmac.new(b"\xaa" * 131, b"Test Using Larger Than Block-Size Key - Hash Key First", hashlib.sha256).hexdigest()
    assert tc6 in kat and "ArrayFill(k6, 0, 131, 0xaa)" in kat
    assert re.search(r"if\s*\(\s*!CryptoSelfTest\(\)\s*\)\s*\{[^}]*return\s+INIT_FAILED;", function_body("OnInit"))


def test_hmac_message_is_schema_op_ts_nonce_args_over_exact_bytes():
    body = function_body("HandleCommandFile")
    assert 'string msg = APEX_BRIDGE_SCHEMA + "\\n" + op + "\\n" + ts_raw + "\\n" + nonce + "\\n" + args_raw;' in body
    assert 'env.GetRaw("ts_ms", ts_raw)' in body and 'env.GetRaw("args", args_raw)' in body
    assert "DigestEqual(expect, mac)" in body
    assert ea_string_table("ENVELOPE_KEYS") == ["schema", "op", "ts_ms", "nonce", "args", "hmac_sha256"]
    assert ea_define("APEX_BRIDGE_SCHEMA") == f'"{BRIDGE_SCHEMA}"'
    assert ea_define("NONCE_HEX_LEN") == "32" and ea_define("HMAC_HEX_LEN") == "64"


def test_authentication_order_hmac_then_freshness_then_replay_then_dispatch():
    body = function_body("HandleCommandFile")
    steps = ['"AUTH_SECRET_MISSING"', '"AUTH_HMAC_INVALID"', '"AUTH_STALE"', '"AUTH_FUTURE"', '"AUTH_BEFORE_START"', '"AUTH_REPLAY"',
             '"AUTH_NONCE_RING_FULL"', "OpFlatten(", "OpReduce(", "OpOpen("]
    idx = [body.index(s) for s in steps]
    assert idx == sorted(idx), "every command is authenticated before any op runs"
    assert "FileDelete(path, FILE_COMMON)" in body                        # consumed once
    assert "if(now - ts > InpMaxCommandAgeMs)" in body and "if(ts - now > CLOCK_SLACK_MS)" in body


def test_freshness_window_capped_at_5000_ms_and_clock_slack_matches_rail():
    assert ea_define("MAX_COMMAND_AGE_CAP_MS") == "5000"
    assert "InpMaxCommandAgeMs > MAX_COMMAND_AGE_CAP_MS" in function_body("OnInit")
    assert int(ea_define("CLOCK_SLACK_MS")) == R.CLOCK_SLACK_MS
    clock = function_body("PcUtcMs")
    assert "TimeGMT()" in clock and "TimeTradeServer" not in clock and "TimeCurrent" not in clock


def test_replay_nonce_ring():
    assert int(ea_define("NONCE_RING_SIZE")) >= 256
    seen, remember = function_body("NonceSeen"), function_body("NonceRemember")
    assert "NONCE_RING_SIZE" in seen and "== nonce" in seen
    # a slot is reused only once its command is outside the freshness window (no replay can outlive its nonce)
    assert "InpMaxCommandAgeMs - CLOCK_SLACK_MS" in remember and "return false;" in remember
    assert "g_init_ms = ((long)TimeGMT() + 1) * 1000;" in function_body("OnInit")


def test_secret_comes_from_file_or_input_never_hardcoded():
    load = function_body("LoadSecret")
    assert "InpSecretFile" in load and "FILE_COMMON" in function_body("ReadAsciiFile") and "InpSharedSecretHex" in load
    assert "MIN_SECRET_BYTES" in load and int(ea_define("MIN_SECRET_BYTES")) >= 32
    assert "ArrayFill(g_secret" in function_body("WipeSecret") and "WipeSecret();" in function_body("OnDeinit")
    # the only long hex literals in the EA are the public known-answer vectors
    known = {hashlib.sha256(b"abc").hexdigest(),
             hmac.new(b"Jefe", b"what do ya want for nothing?", hashlib.sha256).hexdigest(),
             hmac.new(b"\xaa" * 131, b"Test Using Larger Than Block-Size Key - Hash Key First", hashlib.sha256).hexdigest()}
    assert set(re.findall(r"[0-9a-fA-F]{32,}", SRC)) == known
    for pat in (r"(?i)password\s*=", r"(?i)passwd", r"(?i)\blogin\s*=\s*\d", r"(?i)api[_-]?key", r"(?i)private[_ ]?key",
                r"\b\d{7,10}\b(?!\s*ms)"):
        hits = [h for h in re.findall(pat, CODE)]
        assert not hits, (pat, hits)
    text = PRESET.read_bytes().decode("utf-16")
    assert not re.search(r"[0-9a-fA-F]{32,}", text) and not re.search(r"(?i)passw|login=", text)


def test_reference_signer_roundtrip_and_tamper_detection():
    secret = secrets.token_bytes(32)
    cmd = T.build_mt5_command({"cloid": "wave60-a2-cycle-7", "symbol": "XAUUSD", "side": "BUY", "volume": Decimal("0.05"),
                               "sl": Decimal("2600.00"), "tp": Decimal("2700.00"), "magic": 260420, "reduce_only": False},
                              now_ms=1_780_000_000_000)
    args_raw = T.dumps_exact(cmd)
    nonce = secrets.token_hex(16)
    data = sign_command(secret, "open", 1_780_000_000_000, nonce, args_raw)
    assert data.isascii() and reference_verify(secret, data) is None
    assert reference_verify(secrets.token_bytes(32), data) == "AUTH_HMAC_INVALID"
    assert reference_verify(secret, data.replace(b'"volume":"0.05"', b'"volume":"0.5"')) == "AUTH_HMAC_INVALID"
    assert reference_verify(secret, data.replace(b'"args":{', b'"args": {').replace(b',"hmac', b' ,"hmac')) is None
    assert reference_verify(secret, data.replace(b'"op":"open"', b'"op":"reduce_only"')) == "AUTH_HMAC_INVALID"
    assert reference_verify(secret, data.replace(b"1780000000000,", b"1780000000001,", 1)) == "AUTH_HMAC_INVALID"
    # the bytes a whitespace change inside args alters are the bytes signed: refused
    assert reference_verify(secret, data.replace(b'"schema":"apex.mt5.bridge.cmd.v1",', b'"schema": "apex.mt5.bridge.cmd.v1",')) \
        == "AUTH_HMAC_INVALID"


# ================================================================================================================ execution invariants
def test_lookup_first_idempotency_by_magic_and_comment():
    look = function_body("VenueLookup")
    for magic, comment in (("POSITION_MAGIC", "POSITION_COMMENT"), ("ORDER_MAGIC", "ORDER_COMMENT"), ("DEAL_MAGIC", "DEAL_COMMENT")):
        assert magic in look and comment in look, magic
    assert look.count("!= InpMagicNumber") >= 4
    assert "HistorySelect(" in look and "HistoryDealsTotal()" in look and "HistoryOrdersTotal()" in look
    assert "PositionsTotal()" in look and "OrdersTotal()" in look
    assert "venue_comment == comment" in function_body("CommentMatches")
    for op in ("OpOpen", "OpReduce"):
        body = function_body(op)
        send = body.index("g_trade.OrderSend(")
        assert body.index("OutboxState(d.comment) == 1") < body.index("VenueLookup(d.comment, hit)") < send, op
        assert '"DUPLICATE"' in body
    opn = function_body("OpOpen")
    assert re.search(r'if\(!VenueLookup\(d\.comment, hit\)\)\s*\{\s*reason = "LOOKUP_UNAVAILABLE";', opn)  # openings fail closed
    assert opn.count("g_trade.OrderSend(") == 1                         # sent once, never retried
    assert "req.comment = d.comment;" in opn and "req.magic = (ulong)InpMagicNumber;" in opn


def test_comment_derivation_matches_transport():
    assert int(ea_define("COMMENT_LEN")) == T.MT5_COMMENT_LEN
    assert int(ea_define("COMMENT_MAX")) == T.MT5_COMMENT_MAX
    exp = function_body("ExpectedComment")
    assert 'comment = "apx" + StringSubstr(h, 0, COMMENT_LEN - 3);' in exp and "Sha256HexOfText(cloid)" in exp
    # the Python side: a non-rail cloid maps to apx + 21 hex of its SHA-256; a 24-char rail cloid is its own comment
    assert T.mt5_comment("wave60-a2-cycle-7") == "apx" + hashlib.sha256(b"wave60-a2-cycle-7").hexdigest()[:21]
    rail = "apx" + "0" * 21
    assert T.mt5_comment(rail) == rail
    assert '"COMMENT_MISMATCH"' in function_body("ParseDealArgs")


def test_opening_requires_server_side_sl_on_the_right_side():
    opn = function_body("OpOpen")
    assert 'refusal = "OPENING_NEEDS_STOP_LOSS"' in opn and "!d.has_sl" in opn
    assert "if(buy ? !(sl < tick.bid) : !(sl > tick.ask))" in opn and '"STOP_LOSS_INVERTED"' in opn
    assert "if(buy ? !(tp > tick.ask) : !(tp < tick.bid))" in opn and '"TAKE_PROFIT_INVERTED"' in opn
    # SL moved toward the entry (tighter): BUY rounds up, SELL rounds down
    assert "sl = NormalizeDouble(buy ? CeilStep(d.sl, tick_size) : FloorStep(d.sl, tick_size), digits);" in opn
    assert "req.sl = sl;" in opn and '"STOP_LOSS_INSIDE_STOPS_LEVEL"' in opn
    assert opn.index('"STOP_LOSS_INVERTED"') < opn.index("g_trade.OrderSend(")


def test_lots_round_down_and_caps():
    opn = function_body("OpOpen")
    assert "lots = NormalizeDouble(FloorStep(d.volume, vstep), vdig);" in opn
    assert "CeilStep(d.volume" not in CODE and "MathRound(d.volume" not in CODE
    assert "SYMBOL_VOLUME_STEP" in opn and "lots > InpMaxLotsPerOrder" in opn and '"ABOVE_MAX_LOT"' in opn
    assert '"BELOW_MIN_LOT"' in opn and "SYMBOL_VOLUME_MIN" in opn
    assert "return MathFloor(v / step + 1e-9) * step;" in CODE


def test_spread_slippage_quote_and_margin_guards():
    opn = function_body("OpOpen")
    assert "spread_points > (double)InpMaxSpreadPoints" in opn and '"SPREAD_TOO_WIDE"' in opn
    assert "d.deviation < (long)InpMaxSlippagePoints ? d.deviation : (long)InpMaxSlippagePoints" in opn
    assert "req.deviation = (ulong)dev;" in opn and '"SLIPPAGE_EXCEEDED "' in opn
    assert "TimeTradeServer() - tick.time" in opn and '"QUOTE_STALE"' in opn                    # server clock vs server clock
    assert "OrderCalcMargin(" in opn and '"INSUFFICIENT_MARGIN"' in opn
    assert '"COMMAND_EXPIRED"' in opn and '"OPENING_NEEDS_EXPIRY"' in opn and '"MAGIC_MISMATCH"' in opn
    assert re.search(r'if\(Halted\(\)\)\s*refusal = "HALTED";\s*else\s*if\(!InpLiveArmed\)\s*refusal = "NOT_ARMED";', opn)
    assert '"SYMBOL_NOT_ALLOWLISTED"' in opn


def test_reductions_and_flatten_are_never_blocked_by_opening_gates():
    gates = ("InpLiveArmed", "Halted()", "AccountPolicyRefusal", "TradePermitted", "InpMaxSpreadPoints", "InpMaxLotsPerOrder",
             "InpMaxQuoteAgeSec", "expires_ms", "g_auth_ready")
    for fn in ("OpReduce", "OpFlatten", "RunFlatten", "FlattenAll", "RefreshRiskFiles", "OwnExposure"):
        body = function_body(fn)
        assert not [g for g in gates if g in body], fn
    red = function_body("OpReduce")
    assert '"REDUCE_NEEDS_POSITION_TICKET"' in red and "IsHedging()" in red and "req.position = ticket;" in red
    assert '"SIDE_WOULD_ADD_RISK"' in red and '"POSITION_NOT_OURS"' in red
    assert "MathMin(d.volume, pvol)" in red                                  # never closes more than the position holds
    flat = function_body("FlattenAll")
    assert "PositionGetInteger(POSITION_MAGIC) != InpMagicNumber" in flat and "g_trade.PositionClose(" in flat
    assert "ORDER_MAGIC" in flat and "g_trade.OrderDelete(" in flat
    assert "SetTypeFillingBySymbol" in flat


def test_halt_and_flatten_files_checked_every_timer_tick_before_commands():
    timer = function_body("OnTimer")
    order = [timer.index(s) for s in ("RefreshRiskFiles();", "RunFlatten(false);", "ProcessCommands();", "PublishHeartbeat();")]
    assert order == sorted(order)
    risk = function_body("RefreshRiskFiles")
    assert "FileIsExist(HaltPath(), FILE_COMMON)" in risk and "FileIsExist(FlattenPath(), FILE_COMMON)" in risk
    assert 'LatchHalt("FLATTEN_FILE")' in risk and "RunFlatten(true)" in risk
    assert 'LatchHalt("FLATTEN_COMMAND")' in function_body("OpFlatten")
    assert 'Root() + "\\\\HALT"' in CODE and 'Root() + "\\\\FLATTEN"' in CODE
    halted = function_body("Halted")
    assert all(f in halted for f in ("g_halt_latched", "g_halt_file", "g_flatten_file", "g_flatten_cmd_active"))
    assert "RunFlatten(false)" in function_body("OnTick")


def test_unsigned_legacy_inbox_is_never_executed():
    legacy = function_body("ProcessLegacyInbox")
    assert "OrderSend" not in legacy and "OpOpen" not in legacy and "OpReduce" not in legacy
    assert 'OutboxRefusal(stem, "", "UNSIGNED_COMMAND_REFUSED")' in legacy
    assert "OrderSend" not in function_body("ProcessCommands")


# ================================================================================================================ schema parity
def test_command_args_keys_match_build_mt5_command():
    cmd = T.build_mt5_command({"cloid": "wave60-a2-cycle-9", "symbol": "EURUSD", "side": "SELL", "volume": Decimal("0.01"),
                               "sl": Decimal("1.20000"), "magic": 260420, "reduce_only": False}, now_ms=1)
    assert ea_string_table("DEAL_ARG_KEYS") == list(cmd)
    assert ea_define("APEX_CMD_SCHEMA") == f'"{T.MT5_BRIDGE_SCHEMA}"' == f'"{cmd["schema"]}"'
    assert '"DEAL"' in function_body("ParseDealArgs")
    assert T.MT5_VENUE == R.VENUE == "icmarkets_mt5"


def test_supported_symbols_match_rail_allowlist():
    assert set(ea_string_table("SUPPORTED_SYMBOLS")) == set(R.DEFAULT_SYMBOLS)
    assert set(ea_inputs()["InpSymbols"][1].strip('"').split(",")) == set(R.DEFAULT_SYMBOLS)
    assert set(T.MT5_SYMBOL_SPECS) <= set(R.DEFAULT_SYMBOLS)


def test_outbox_record_is_what_the_transport_reads():
    out = function_body("WriteOutbox")
    for key in ("comment", "retcode", "status", "volume_filled", "order", "deal", "position_ticket"):
        assert f'JStr("{key}")' in out, key
    assert 'JStr("volume_filled") + ":" + JDec(' in out                       # exact text, not a float
    status = function_body("StatusForRetcode")
    mql_rc = {"TRADE_RETCODE_PLACED": 10008, "TRADE_RETCODE_DONE": 10009, "TRADE_RETCODE_DONE_PARTIAL": 10010}
    for name, code in mql_rc.items():
        assert re.search(rf'if\(rc == {name}\)\s*return "{T.MT5_RETCODES[code]}";', status), name
    assert '"unknown"' in status and "TRADE_RETCODE_TIMEOUT" in status and "TRADE_RETCODE_CONNECTION" in status
    # a record shaped like the EA's is read back by the transport's own reader
    comment = T.mt5_comment("wave60-a2-cycle-9")
    rec = json.loads('{"schema":"apex.mt5.bridge.result.v1","comment":"%s","cloid":"wave60-a2-cycle-9","status":"rejected",'
                     '"retcode":0,"reason":"NOT_ARMED","volume_filled":"0.00","order":null,"deal":null,"position_ticket":null,'
                     '"price":null,"slippage_points":0.0,"magic":260420,"ts_ms":1}' % comment)
    norm = T.normalize_mt5_result(rec, comment)
    assert norm["status"] == "rejected" and norm["filled_amount"] == 0
    assert R.venue_record_dead({"status": norm["status"], "filled_amount": str(norm["filled_amount"])})
    # never overwrite a live record with a refusal
    assert "OutboxState(comment) == 1" in function_body("OutboxRefusal")


def test_heartbeat_schema_fields_and_atomic_publish():
    hb = function_body("PublishHeartbeat") + function_body("AccountJson") + function_body("SymbolsJson")
    for key in ("schema", "ts_ms", "account_mode", "equity", "balance", "margin", "free_margin", "margin_level", "live_armed",
                "symbols", "positions", "bid", "ask", "spread_points", "digits", "volume_step",
                "trade_mode", "margin_mode"):                               # trade_mode / margin_mode: Mt5BridgeTransport._opening_gate
        assert f'JStr("{key}")' in hb, key
    assert 'JStr("schema") + ":" + JStr(APEX_BRIDGE_SCHEMA)' in function_body("PublishHeartbeat")
    assert set(re.findall(r'return "([A-Z]+)";', function_body("AccountModeName"))) == set(T.MT5_TRADE_MODES) | {"UNKNOWN"}
    assert {"HEDGING", "NETTING"} <= set(re.findall(r'"([A-Z]+)"', function_body("MarginModeName")))
    atomic = function_body("WriteAtomic")
    assert 'path + ".tmp"' in atomic and "FileMove(tmp, FILE_COMMON, path, FILE_REWRITE | FILE_COMMON)" in atomic
    assert 'Root() + "\\\\telemetry\\\\heartbeat.json"' in CODE and 'Root() + "\\\\heartbeat.json"' in CODE
    assert 'Root() + "\\\\commands"' in CODE and '"\\\\cmd_*.json"' in CODE
    # a stopped EA removes its heartbeat so the rail reads "bridge down" at once
    assert "FileDelete(HeartbeatPath(), FILE_COMMON)" in function_body("OnDeinit")
    assert "PublishHeartbeat()" in function_body("OnTimer")


def test_json_reader_is_strict():
    parse = function_body("Parse")
    assert '"JSON_DUPLICATE_KEY"' in parse and '"JSON_TRAILING_DATA"' in parse
    assert '"FILE_NOT_ASCII"' in function_body("ReadAsciiFile")
    assert "MAX_COMMAND_BYTES" in function_body("HandleCommandFile")


def test_files_are_lane_a_not_lane_b():
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_lane_guard", ROOT / "scripts" / "check_lane_guard.py")
    lg = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(lg)
    for rel in ("mt5/APEX_Live_Execution_Bridge.mq5", "mt5/sets/APEX_Live_Execution_Bridge_ICMarkets.set",
                "tests/test_wave60_a2_mt5_live_ea_protocol.py"):
        assert not lg.is_lane_b(rel), rel


@pytest.mark.parametrize("name", ["OpOpen", "OpReduce", "HandleCommandFile", "VenueLookup", "FlattenAll"])
def test_helpers_find_function_bodies(name):
    body = function_body(name)
    assert body.startswith("{") and body.endswith("}") and len(body) > 100
