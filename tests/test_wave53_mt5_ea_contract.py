"""Wave 53-2: the IC Markets MT5 file-bridge EA (apex/live/mt5_ea/ApexLiveBridgeEA.mq5) against the REAL Mt5BridgeTransport.

Offline only. The MT5 terminal is a Mt5SimState in memory and the bridge a tmp_path folder: commands are written by the real transport
(apex/live/deribit_mt5_pred_transports.py), executed by simulate_ea_cycle (the EA's state machine, step for step, in exact Decimal),
and read back by the real transport's lookup(). The static half checks the .mq5 source itself and fails on every guard mutated away."""
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import random
import re
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict

import pytest

from apex.live import deribit_mt5_pred_transports as T
from apex.live import mt5_ea_verifier as V
from apex.live.mt5_gold_fx_exec import venue_record_dead

ROOT = Path(__file__).resolve().parents[1]
EA = ROOT / "apex" / "live" / "mt5_ea" / "ApexLiveBridgeEA.mq5"
README = ROOT / "apex" / "live" / "mt5_ea" / "README.md"
NOW = 1_800_000_000_000                       # a whole second on the PC clock
ARMED_ENV = {"APEX_MT5_BRIDGE_ARMED": "1"}


def cloid(tag: str) -> str:
    return "apx" + hashlib.sha256(tag.encode("utf-8")).hexdigest()[:21]


def opening(cl: str, **kw: Any) -> Dict[str, Any]:
    p = {"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": "BUY", "volume": D("0.01"), "sl": D("2640"), "tp": None, "cloid": cl,
         "reduce_only": False, "magic": 7, "risk_action": None}
    p.update(kw)
    return p


def reduction(cl: str, *, side: str = "SELL", volume: str = "0.01", ticket: Any = None, symbol: str = "XAUUSD") -> Dict[str, Any]:
    return {"venue": "icmarkets_mt5", "symbol": symbol, "side": side, "volume": D(volume), "cloid": cl, "reduce_only": True,
            "position_ticket": ticket, "magic": 7, "risk_action": "FLATTEN"}


class Desk:
    """One bridge folder, the simulated terminal and the real transport, all on the same PC clock (state.now_ms)."""

    def __init__(self, tmp_path: Path, *, margin_mode: str = "HEDGING", trade_mode: str = "REAL", armed: bool = False,
                 require_demo_account: bool = False, **state_kw: Any) -> None:
        self.bridge = tmp_path / "bridge"
        self.s = V.Mt5SimState(now_ms=NOW, margin_mode=margin_mode, trade_mode=trade_mode, **state_kw)
        self.s.inputs.live_armed = armed
        V.simulate_ea_cycle(self.bridge, self.s)                       # OnInit: the first heartbeat
        self.t = T.Mt5BridgeTransport(bridge_dir=self.bridge, allow_network=True, env=dict(ARMED_ENV), clock_ms=lambda: self.s.now_ms,
                                      require_demo_account=require_demo_account, hedging_account=margin_mode == "HEDGING")

    def send(self, payload: Dict[str, Any]) -> str:
        ack = self.t.send(payload)
        assert ack["accepted"] is True, ack
        return payload["cloid"]

    def cycle(self, dt_ms: int = 500) -> Dict[str, Any]:
        self.s.now_ms += dt_ms
        return V.simulate_ea_cycle(self.bridge, self.s)

    def run(self, payload: Dict[str, Any], dt_ms: int = 500) -> Dict[str, Any]:
        """send through the transport, one EA cycle, the transport's lookup."""
        cl = self.send(payload)
        self.cycle(dt_ms)
        rec = self.t.lookup(cl)
        assert rec is not None
        return rec

    def ack(self, cl: str) -> Dict[str, Any]:
        return json.loads((self.bridge / "outbox" / f"{T.mt5_comment(cl)}.json").read_text(encoding="ascii"))

    def position(self, ticket: int = 900_500, side: str = "BUY", volume: str = "0.05", symbol: str = "XAUUSD",
                 comment: str = "manual", **kw: Any) -> V.SimPosition:
        p = V.SimPosition(ticket, symbol, side, D(volume), D("2650.00"), comment, 1, **kw)
        self.s.positions.append(p)
        return p

    def signed(self, cl: str, **fields: Any) -> str:
        """A command the transport would refuse to build, with the transport's exact envelope and digest."""
        cmd = {"schema": T.MT5_BRIDGE_SCHEMA, "cloid": cl, "comment": T.mt5_comment(cl), "magic": 7, "action": "DEAL",
               "symbol": "XAUUSD", "side": "BUY", "volume": "0.01", "sl": "2640", "tp": None, "position_ticket": None,
               "reduce_only": False, "deviation_points": 20, "created_ms": self.s.now_ms, "expires_ms": self.s.now_ms + 10_000}
        cmd.update(fields)
        V.write_signed_command(self.bridge, cmd)
        return cl


def refused(desk: Desk, payload_or_cl: Any, reason: str, *, signed: bool = False) -> Dict[str, Any]:
    before = len(desk.s.sent_requests)
    if signed:
        cl = payload_or_cl
        desk.cycle()
        rec = desk.t.lookup(cl)
    else:
        rec = desk.run(payload_or_cl)
        cl = payload_or_cl["cloid"]
    assert desk.ack(cl)["reason"] == reason, desk.ack(cl)
    assert rec["status"] == "rejected" and rec["filled_amount"] == 0 and rec["retcode"] in (0, desk.ack(cl)["retcode"])
    assert venue_record_dead(rec)                                      # the rails read it as "never traded": no duplicate block
    assert len(desk.s.sent_requests) == before, "a refused command must never reach OrderSend"
    return rec


# ===================================================================================================== static contract

def test_verifier_passes_on_the_shipped_ea(capsys):
    rep = V.verify_mql5_ea_contract(EA)
    assert rep["ok"] is True and rep["failed"] == [], rep["failed"]
    assert len(rep["checks"]) >= 36 and all(rep["checks"].values())
    assert rep["sha256"] == hashlib.sha256(EA.read_bytes()).hexdigest()
    assert V.main([str(EA)]) == 0 and '"ok": true' in capsys.readouterr().out
    assert V.verify_mql5_ea_contract()["path"] == str(V.EA_PATH)


MUTATIONS = [
    ("live armed by default", "input bool   InpLiveArmed          = false;", "input bool   InpLiveArmed          = true;",
     "live_armed_default_false"),
    ("big lot default", "input double InpMaxLotPerOrder     = 0.01;", "input double InpMaxLotPerOrder     = 1.00;", "max_lot_default_micro"),
    ("spread default", "input double InpMaxSpreadPoints    = 50.0;", "input double InpMaxSpreadPoints    = 500.0;", "inputs_exact_defaults"),
    ("md5 instead of sha256", "CryptEncode(CRYPT_HASH_SHA256, data, key, digest)", "CryptEncode(CRYPT_HASH_MD5, data, key, digest)",
     "sha256_digest_verified"),
    ("digest mismatch ignored", "   if(actual == \"\" || actual != claimed)\n      return R_SHA256_MISMATCH;\n", "",
     "sha256_digest_verified"),
    ("web request", "   ProcessInbox();\n   ReconcilePass();",
     "   char d[]; char r[]; string h; WebRequest(\"GET\", \"x\", \"\", 0, d, r, h);\n   ProcessInbox();\n   ReconcilePass();",
     "no_webrequest_or_sockets"),
    ("socket", "   ProcessInbox();\n   ReconcilePass();", "   int sk = SocketCreate();\n   ProcessInbox();\n   ReconcilePass();",
     "no_webrequest_or_sockets"),
    ("dll import", "#include <Trade\\Trade.mqh>", "#include <Trade\\Trade.mqh>\n#import \"kernel32.dll\"\nint GetTickCount();\n#import",
     "no_dll_imports"),
    ("hardcoded url", "#define APEX_EA_VERSION            \"1.00\"",
     "#define APEX_EA_VERSION            \"1.00\"\n#define APEX_URL \"https://example.invalid/hook\"", "no_urls"),
    ("hardcoded secret", "#define APEX_EA_VERSION            \"1.00\"",
     "#define APEX_EA_VERSION            \"1.00\"\nstring api_key = \"k\";", "no_hardcoded_secrets"),
    ("raw login printed", "   PrintFormat(\"APEX bridge: stopped (reason %d)\", reason);",
     "   PrintFormat(\"APEX bridge: stopped %I64d\", AccountInfoInteger(ACCOUNT_LOGIN));", "login_only_masked"),
    ("contest allowed unless real required", "   if(tm == ACCOUNT_TRADE_MODE_CONTEST)\n      return R_ACCOUNT_CONTEST_REFUSED;",
     "   if(InpRequireRealAccount && tm == ACCOUNT_TRADE_MODE_CONTEST)\n      return R_ACCOUNT_CONTEST_REFUSED;", "contest_always_refused"),
    ("contest guard only in a comment", "   if(tm == ACCOUNT_TRADE_MODE_CONTEST)\n      return R_ACCOUNT_CONTEST_REFUSED;",
     "   // if(tm == ACCOUNT_TRADE_MODE_CONTEST)\n   //    return R_ACCOUNT_CONTEST_REFUSED;", "contest_always_refused"),
    ("real account not enforced", "   if(InpRequireRealAccount && tm != ACCOUNT_TRADE_MODE_REAL)\n      return R_ACCOUNT_NOT_REAL;\n", "",
     "real_account_enforced"),
    ("netting flat would open", "         if(!PositionSelect(c.symbol))\n            return R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP;",
     "         if(!PositionSelect(c.symbol))\n            return \"\";", "netting_reduce_never_opens_or_flips"),
    ("same side accepted", "   bool closes = (pt == POSITION_TYPE_BUY && c.side == \"SELL\") || (pt == POSITION_TYPE_SELL && c.side == \"BUY\");",
     "   bool closes = true;", "netting_reduce_never_opens_or_flips"),
    ("unknown margin mode guessed", "      else\n         return R_MARGIN_MODE_UNSUPPORTED;", "",
     "netting_reduce_never_opens_or_flips"),
    ("hedging close without ticket", "      if(!c.has_ticket || !PositionSelectByTicket((ulong)c.position_ticket))",
     "      if(!PositionSelectByTicket((ulong)c.position_ticket))", "hedging_reduce_ticket_guard"),
    ("volume not clamped", "MathMin(want, PositionGetDouble(POSITION_VOLUME))", "want", "reduce_volume_clamped_to_position"),
    ("no re-check before send", "   why = ReduceTarget(c, mm, ticket, pos_vol);\n   if(why != \"\")\n     {\n      ack.status = \"rejected\";\n"
     "      ack.reason = why;\n      return;\n     }\n   if(vol > pos_vol", "   if(vol > pos_vol", "reduce_volume_clamped_to_position"),
    ("arming blocks reductions", "   ulong ticket = 0;\n   double pos_vol = 0.0;\n   string why = ReduceTarget(c, mm, ticket, pos_vol);",
     "   if(!InpLiveArmed)\n      return;\n   ulong ticket = 0;\n   double pos_vol = 0.0;\n   string why = ReduceTarget(c, mm, ticket, pos_vol);",
     "reduce_bypasses_opening_gates"),
    ("halt blocks reductions", "   ulong ticket = 0;\n   double pos_vol = 0.0;\n   string why = ReduceTarget(c, mm, ticket, pos_vol);",
     "   if(HaltPresent())\n      return;\n   ulong ticket = 0;\n   double pos_vol = 0.0;\n   string why = ReduceTarget(c, mm, ticket, pos_vol);",
     "reduce_bypasses_opening_gates"),
    ("lot cap on reductions", "   if(vmax > 0.0 && MathIsValidNumber(vmax))\n      vol = MathMin(vol, vmax);",
     "   if(vmax > 0.0 && MathIsValidNumber(vmax))\n      vol = MathMin(vol, vmax);\n   vol = MathMin(vol, InpMaxLotPerOrder);",
     "reduce_bypasses_opening_gates"),
    ("disarm gate removed", "   if(!InpLiveArmed)\n      return R_EA_DISARMED;\n", "", "opening_gates_complete"),
    ("lot cap removed", "   if(vol > InpMaxLotPerOrder + 1e-9)\n      return R_ABOVE_MAX_LOT_PER_ORDER;\n", "", "opening_gates_complete"),
    ("daily loss removed", "   if(pnl <= -InpMaxDailyLossUsd)\n      return R_DAILY_LOSS_LIMIT;\n", "", "opening_gates_complete"),
    ("stop loss optional", "   if(!c.has_sl)\n      return R_STOP_LOSS_MISSING;\n", "", "mandatory_stop_loss"),
    ("stop loss side unchecked", "      if(!(sl < bid - half))", "      if(!(sl != bid - half))", "mandatory_stop_loss"),
    ("halt file renamed", "#define APEX_HALT_FILE             \"GLOBAL_HALT\"", "#define APEX_HALT_FILE             \"HALT\"",
     "global_halt_checked"),
    ("halt never read", "   g_halt = HaltPresent();\n   if(g_halt)\n      CancelPendingOrders();\n", "", "global_halt_checked"),
    ("non-atomic move", "moved = FileMove(tmp, FILE_COMMON, path, FILE_REWRITE | FILE_COMMON);",
     "moved = FileMove(tmp, FILE_COMMON, path, FILE_COMMON);", "atomic_writes"),
    ("direct write", "void WriteHeartbeat()\n  {\n", "void WriteHeartbeat()\n  {\n   int hh = FileOpen(\"x.json\", FILE_WRITE | FILE_COMMON);\n",
     "atomic_writes"),
    ("inbox deleted before the ack", "   if(!WriteAtomic(g_outbox + \"\\\\\" + comment + \".json\", AckJson(ack)))",
     "   FileDelete(g_inbox + \"\\\\\" + comment + \".json\", FILE_COMMON);\n   if(!WriteAtomic(g_outbox + \"\\\\\" + comment + \".json\", AckJson(ack)))",
     "ack_durable_before_inbox_delete"),
    ("journal marker renamed", "WriteJournal(c.comment, \"SENDING\", NowMsFloor()", "WriteJournal(c.comment, \"SENT\", NowMsFloor()",
     "journal_before_ordersend"),
    ("no venue lookup before send", "   int seen = FindByComment(stem, ack);", "   int seen = 0;", "idempotency_before_send"),
    ("opening never expires", "   if(now_ceil > c.expires_ms)\n      return R_COMMAND_EXPIRED;\n   return \"\";", "   return \"\";",
     "expiry_checked"),
    ("command key renamed", "ExpectKey(s, pos, \"expires_ms\", false)", "ExpectKey(s, pos, \"expiry_ms\", false)",
     "command_keys_match_transport"),
    ("command schema bumped", "#define APEX_CMD_SCHEMA            \"apex.mt5.bridge.cmd.v1\"",
     "#define APEX_CMD_SCHEMA            \"apex.mt5.bridge.cmd.v2\"", "command_schema_matches_transport"),
    ("comment 31 long", "#define APEX_COMMENT_MAX           24", "#define APEX_COMMENT_MAX           31", "comment_rules_match_transport"),
    ("dot allowed in comment", "   return IsAlnum(c) || c == '_' || c == '-';", "   return IsAlnum(c) || c == '_' || c == '-' || c == '.';",
     "comment_rules_match_transport"),
    ("ack key renamed", "KV(\"volume_filled\", Q(DecText(a.volume_filled)))", "KV(\"filled\", Q(DecText(a.volume_filled)))",
     "ack_keys_match_transport"),
    ("ack volume as a float", "KV(\"volume_filled\", Q(DecText(a.volume_filled)))", "KV(\"volume_filled\", DecText(a.volume_filled))",
     "ack_keys_match_transport"),
    ("heartbeat margin mode dropped", "   j += \",\" + KV(\"margin_mode\", Q(MarginModeText()));\n", "", "heartbeat_keys"),
    ("spec lot step dropped", "   j += \",\" + KV(\"volume_step\", JDec(SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP)));\n", "", "heartbeat_keys"),
    ("inbox renamed", "#define APEX_INBOX                 \"inbox\"", "#define APEX_INBOX                 \"in\"", "bridge_paths_match_transport"),
    ("second order path", "void OnTick()\n  {\n", "void OnTick()\n  {\n   g_trade.Buy(0.01, \"XAUUSD\");\n", "single_ordersend_site"),
    ("placed read as filled", "   if(res.retcode == TRADE_RETCODE_PLACED)\n     {\n      ack.status = \"placed\";",
     "   if(res.retcode == TRADE_RETCODE_PLACED)\n     {\n      ack.status = \"filled\";", "retcodes_match_transport"),
    ("shared lock", "FILE_WRITE | FILE_BIN | FILE_COMMON);\n   if(g_lock_handle",
     "FILE_WRITE | FILE_BIN | FILE_COMMON | FILE_SHARE_WRITE);\n   if(g_lock_handle", "single_instance_lock"),
    ("heartbeat kept after stop", "      FileDelete(g_dir + \"\\\\\" + APEX_HEARTBEAT_FILE, FILE_COMMON);\n", "", "heartbeat_removed_on_stop"),
    ("unregistered reason", "#define R_ORDER_SEND_UNKNOWN              \"ORDER_SEND_UNKNOWN\"",
     "#define R_ORDER_SEND_UNKNOWN              \"ORDER_SEND_UNKNOWN\"\n#define R_SOMETHING_NEW \"SOMETHING_NEW\"", "reason_codes_registered"),
    ("literal reason", "      ack.reason = R_ORDER_SEND_UNKNOWN;", "      ack.reason = \"ORDER_SEND_UNKNOWN\";", "reason_codes_registered"),
    ("not ascii", "cancel this EA's pending orders", "cancel this EA\u2019s pending orders", "ascii_only"),
    ("strict dropped", "#property strict\n", "", "property_strict"),
    # ---- review P2-1: single-line mutations the e845ef1c verifier let through
    ("gate disabled by && false", "   if(!InpLiveArmed)\n      return R_EA_DISARMED;",
     "   if(!InpLiveArmed && false)\n      return R_EA_DISARMED;", "opening_gates_complete"),
    ("gate under if(false) on the line above", "   if(!InpLiveArmed)\n      return R_EA_DISARMED;",
     "   if(false)\n   if(!InpLiveArmed)\n      return R_EA_DISARMED;", "opening_gates_complete"),
    ("input shadowed by a define", "#define APEX_EA_NAME", "#define InpLiveArmed true\n#define APEX_EA_NAME",
     "no_shadowing_or_conditional_compilation"),
    ("gate compiled out", "   if(!InpLiveArmed)\n      return R_EA_DISARMED;\n",
     "#ifdef APEX_GATES\n   if(!InpLiveArmed)\n      return R_EA_DISARMED;\n#endif\n", "no_shadowing_or_conditional_compilation"),
    ("limit define loosened", "#define APEX_MAX_TTL_MS            300000", "#define APEX_MAX_TTL_MS            3000000",
     "no_shadowing_or_conditional_compilation"),
    ("arming read in the dispatch", "//--- (6) route\n   if(cmd.reduce_only)", "//--- (6) route\n   if(!InpLiveArmed)\n      return true;\n"
     "   if(cmd.reduce_only)", "reduce_bypasses_opening_gates"),
    ("trading-allowed on reductions", "   ENUM_ACCOUNT_MARGIN_MODE mm = (ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE);\n"
     "   ulong ticket = 0;", "   if(!TradingAllowed())\n      return;\n   ENUM_ACCOUNT_MARGIN_MODE mm = (ENUM_ACCOUNT_MARGIN_MODE)"
     "AccountInfoInteger(ACCOUNT_MARGIN_MODE);\n   ulong ticket = 0;", "reduce_bypasses_opening_gates"),
    ("broker minimum on reductions", "   double want = StringToDouble(c.volume_text);",
     "   double want = MathMax(StringToDouble(c.volume_text), SymbolInfoDouble(c.symbol, SYMBOL_VOLUME_MIN));",
     "reduce_bypasses_opening_gates"),
    ("second CTrade", "CTrade   g_trade;", "CTrade   g_trade;\nCTrade   g_other;", "single_ordersend_site"),
    ("notification out", "   ProcessInbox();\n   ReconcilePass();", "   SendNotification(\"apex\");\n   ProcessInbox();\n   ReconcilePass();",
     "no_webrequest_or_sockets"),
    ("spread gate loosened", "if(spread_points > InpMaxSpreadPoints + 1e-9)", "if(spread_points > InpMaxSpreadPoints + 1e9)",
     "opening_gates_complete"),
    ("lot cap loosened", "if(vol > InpMaxLotPerOrder + 1e-9)", "if(vol > InpMaxLotPerOrder * 100)", "opening_gates_complete"),
    ("halt needs both", "if(g_halt || HaltPresent())", "if(g_halt && HaltPresent())", "opening_gates_complete"),
    ("currency gate reversed", "if(AccountInfoString(ACCOUNT_CURRENCY) != \"USD\")", "if(AccountInfoString(ACCOUNT_CURRENCY) == \"XXX\")",
     "opening_gates_complete"),
    ("early return skips every gate", "   if(!g_inputs_ok)\n      return R_INPUTS_INVALID;",
     "   return \"\";\n   if(!g_inputs_ok)\n      return R_INPUTS_INVALID;", "opening_gates_complete"),
    # ---- review P0 / P1: the new invariants
    (".JSON not quarantined", "   if(ext != \".json\" || !ValidComment(stem))", "   if(ext_lower != \".json\" || !ValidComment(stem))",
     "inbox_reductions_first"),
    ("skipped file uses the budget", "      if(ProcessCommandFile(opens[i]))\n         done++;",
     "     {\n      ProcessCommandFile(opens[i]);\n      done++;\n     }", "inbox_reductions_first"),
    ("openings do not wait for reductions", "   if(reductions_left > 0 || g_inbox_unreadable > 0)\n      return;", "",
     "inbox_reductions_first"),
    ("listing capped at 1024", "while(count < APEX_MAX_INBOX_SCAN && FileFindNext(h, name));\n   FileFindClose(h);\n   g_inbox_pending",
     "while(count < 1024 && FileFindNext(h, name));\n   FileFindClose(h);\n   g_inbox_pending", "inbox_reductions_first"),
    ("quarantine name can collide", "StringFormat(\"q%I64d_%I64u_%I64u.bad\", NowMsFloor(), GetTickCount64(), g_quarantine_seq)",
     "StringFormat(\"q%I64d_%I64u.bad\", NowMsFloor(), g_quarantine_seq)", "inbox_reductions_first"),
    ("deals summed by comment", "      if(d == 0 || (ulong)HistoryDealGetInteger(d, DEAL_ORDER) != order)",
     "      if(d == 0 || !CommentMatches(HistoryDealGetString(d, DEAL_COMMENT), ack.comment))", "find_by_comment_order_exact"),
    ("traded order read as dead", "if(st == ORDER_STATE_FILLED || st == ORDER_STATE_PARTIAL)\n            ack.status = \"unknown\";",
     "if(false)\n            ack.status = \"unknown\";", "find_by_comment_order_exact"),
    ("no server clock fails open in lookup", "   if(now <= 0)\n      return -1;", "", "find_by_comment_order_exact"),
    ("no server clock fails open in day P&L", "   if(now <= 0)\n      return false;", "", "fail_closed_clocks_and_connection"),
    ("charges ignored", " && !IsChargeDeal(t))", ")", "fail_closed_clocks_and_connection"),
    ("disconnected terminal may trade", "return TerminalConnected() && TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)",
     "return TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)", "fail_closed_clocks_and_connection"),
    ("unknown trade mode allowed", "   if(tm != ACCOUNT_TRADE_MODE_REAL && tm != ACCOUNT_TRADE_MODE_DEMO)\n      return R_ACCOUNT_TRADE_MODE_UNKNOWN;",
     "", "real_account_enforced"),
    ("FOK first on reductions", "      if(ioc)\n         return ORDER_FILLING_IOC;\n      return ORDER_FILLING_FOK;",
     "      if(fok)\n         return ORDER_FILLING_FOK;\n      return ORDER_FILLING_IOC;", "reduce_fills_ioc_first"),
    ("RETURN on reductions", "      return ORDER_FILLING_FOK;                      // request", "      return ORDER_FILLING_RETURN;   // request",
     "reduce_fills_ioc_first"),
    ("loose floor epsilon", "MathFloor(v / step + 1e-12)", "MathFloor(v / step + 1e-9)", "reduce_volume_clamped_to_position"),
    ("no step guard on reductions", "   if(step <= 0.0 || !MathIsValidNumber(step))\n     {", "   if(false)\n     {",
     "reduce_volume_clamped_to_position"),
    ("reconcile scans the whole journal", "FileFindFirst(g_pending + \"\\\\*.json\"", "FileFindFirst(g_journal + \"\\\\*.json\"",
     "reconcile_round_robin_and_retire"),
    ("old markers never retired", "      WriteJournal(stem, \"ABANDONED\", ts, cloid, reduce_only);", "      return;",
     "reconcile_round_robin_and_retire"),
    ("cloid dropped from the journal", " + \",\" + KV(\"cloid\", cloid == \"\" ? \"null\" : Q(cloid))", "",
     "reconcile_round_robin_and_retire"),
    ("locked read as a refusal", "\n          || rc == TRADE_RETCODE_LOCKED;", ";", "send_result_completeness"),
    ("DONE without a deal trusted", "      if(res.deal == 0 || !MathIsValidNumber(res.price) || res.price <= 0.0)\n"
     "         ack.needs_reconcile = !FillFromOrderDeals(res.order, c, ack);", "", "send_result_completeness"),
    ("FileMove not retried", "      if(attempt > 0)\n         Sleep(5);", "", "atomic_writes"),
    ("tick size rounded", "JDec(SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE))", "JNum(SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE), digits)",
     "precision_nan_guards"),
    ("volume precision unchecked", "   if(DecimalPlaces(c.volume_text) > StepDigits(step))\n      return R_VOLUME_OFF_STEP;", "",
     "precision_nan_guards"),
]

P2_1_SINGLE_LINE = [m for m in MUTATIONS if m[0] in (
    "gate disabled by && false", "gate under if(false) on the line above", "input shadowed by a define", "gate compiled out",
    "arming read in the dispatch", "trading-allowed on reductions", "broker minimum on reductions", "second CTrade", "notification out",
    "spread gate loosened", "lot cap loosened", "halt needs both", "currency gate reversed", "early return skips every gate")]


@pytest.mark.parametrize("label,old,new,check", MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_verifier_fails_when_a_guard_is_mutated_away(label, old, new, check):
    src = EA.read_text(encoding="ascii")
    assert src.count(old) >= 1, f"mutation anchor missing for {label!r}"
    rep = V.verify_mql5_ea_source(src.replace(old, new, 1))
    assert rep["ok"] is False and check in rep["failed"], (label, rep["failed"])


def test_ea_file_hygiene_and_input_parity():
    raw = EA.read_bytes()
    assert raw.isascii() and b"\r\n" not in raw and b"\t" not in raw
    code = V.strip_mql5_comments(raw.decode("ascii"))
    inputs = V.parse_ea_inputs(code)
    assert inputs == V.EA_INPUT_DEFAULTS
    sim = V.EaInputs()
    for name, (_typ, val) in inputs.items():
        assert getattr(sim, V.INPUT_FIELD_FOR[name]) == val, name
    assert sim.live_armed is False and sim.max_lot_per_order == D("0.01") and sim.require_real_account is False
    defines = V.parse_defines(code)
    assert sorted(k[2:] for k in defines if k.startswith("R_")) == sorted(V.EA_REASON_CODES)
    sim_src = (ROOT / "apex" / "live" / "mt5_ea_verifier.py").read_text(encoding="utf-8")
    for code_name in V.EA_REASON_CODES:                                  # the simulator emits every reason the EA can write
        assert sim_src.count(f'"{code_name}"') >= 2, code_name
    assert re.search(r"\b(?:WebRequest|SocketCreate)\s*\(", code) is None and "#import" not in code


def test_ea_parser_accepts_every_transport_envelope_byte_for_byte():
    """Wire compatibility: whatever build_mt5_command writes, the EA's digest check and strict parser accept, field for field."""
    n = 0
    for sym, sl, tp in (("XAUUSD", "2640", "2700.55"), ("EURUSD", "1.07001", None), ("GBPUSD", "1.2", "1.3"), ("USDJPY", "150.123", None)):
        for side in ("BUY", "SELL"):
            for reduce_only, hedging in ((False, True), (True, True), (True, False)):
                cl = cloid(f"{sym}{side}{reduce_only}{hedging}")
                payload = {"venue": T.MT5_VENUE, "symbol": sym, "side": side, "volume": D("0.07"), "cloid": cl, "reduce_only": reduce_only,
                           "magic": 2 ** 31 - 1, "deviation_points": 1000}
                if reduce_only:
                    payload["position_ticket"] = 9_000_000_000_123 if hedging else None
                else:
                    payload.update(sl=D(sl), tp=D(tp) if tp else None)
                cmd = T.build_mt5_command(payload, now_ms=NOW, hedging_account=hedging)
                raw = T.dumps_exact(cmd).encode("utf-8")
                why, parsed = V.verify_and_parse(raw, cmd["comment"])
                assert why == "", (why, cmd)
                assert {k: parsed[k] for k in parsed} == {k: v for k, v in cmd.items() if k != "digest"}
                n += 1
    assert n == 24
    for cl in ("x", "a" * 64, "strategy:cycle.1", "strat:cycle.1-abcdefghij", cloid("q"), "A-b_c" * 4 + "abcd"):
        assert V.comment_for_cloid(cl) == T.mt5_comment(cl), cl


# ===================================================================================================== heartbeat

def test_heartbeat_roundtrip_through_the_real_transport(tmp_path):
    desk = Desk(tmp_path)
    hb = desk.t.heartbeat()
    assert hb is not None and set(V.HEARTBEAT_KEYS) <= set(hb)
    assert hb["schema"] == V.HEARTBEAT_SCHEMA and hb["trade_mode"] == "REAL" and hb["margin_mode"] == "HEDGING"
    assert hb["live_armed"] is False and hb["global_halt"] is False and hb["account_login_masked"] == "*****567"
    raw = (desk.bridge / "heartbeat.json").read_text(encoding="ascii")
    assert "51234567" not in raw and "password" not in raw.lower()
    xau = hb["symbol_specs"]["XAUUSD"]
    assert all(k in xau for k in V.SYMBOL_SPEC_KEYS)
    assert (xau["point"], xau["digits"], xau["volume_min"], xau["volume_step"], xau["spread_points"]) == (D("0.01"), 2, D("0.01"), D("0.01"), 20)
    assert D(xau["bid"]) == D("2650.00") and D(xau["ask"]) - D(xau["bid"]) == D("0.2") and D(hb["equity"]) == D("1000")
    assert not isinstance(xau["ask"], float) and not isinstance(hb["equity"], float)
    assert desk.t.heartbeat_age_ms() == 0
    desk.s.now_ms += 2_500                                             # the EA stalls: the age grows on the PC clock
    assert desk.t.heartbeat_age_ms() == 2_500
    desk.s.now_ms += 3_000
    assert desk.t.send(opening(cloid("stale")))["status"] == "BRIDGE_HEARTBEAT_STALE"


def test_python_side_still_needs_the_owners_real_account_switch(tmp_path):
    """The transport's own account policy stays in force in front of the EA: built demo-only, a REAL heartbeat refuses openings.
    Holds on both transport builds: before W53-1 (no require_real_account keyword, demo-only by default) and after it
    (require_real_account=True by default, so demo-only must turn it off explicitly)."""
    desk = Desk(tmp_path, armed=True)
    real_kw = {"require_real_account": False} if "require_real_account" in inspect.signature(T.Mt5BridgeTransport).parameters else {}
    demo_only = T.Mt5BridgeTransport(bridge_dir=desk.bridge, allow_network=True, env=dict(ARMED_ENV), clock_ms=lambda: desk.s.now_ms,
                                     require_demo_account=True, **real_kw)
    assert demo_only.send(opening(cloid("policy")))["status"] == "MT5_OWNER_POLICY_DEMO_ONLY"
    netting = Desk(tmp_path / "n", margin_mode="NETTING", armed=True)
    hedging_t = T.Mt5BridgeTransport(bridge_dir=netting.bridge, allow_network=True, env=dict(ARMED_ENV), clock_ms=lambda: netting.s.now_ms,
                                     require_demo_account=False)
    assert hedging_t.send(opening(cloid("mm")))["status"] == "MT5_MARGIN_MODE_MISMATCH"


# ===================================================================================================== openings

def test_real_money_micro_canary_opening_roundtrip(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("canary")
    rec = desk.run(opening(cl, tp=D("2700")))
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.01") and type(rec["filled_amount"]) is D
    assert rec["retcode"] == V.RC_DONE and rec["comment"] == cl and type(rec["position_ticket"]) is int
    assert len(desk.s.sent_requests) == 1
    req = desk.s.sent_requests[0]
    assert (req["symbol"], req["type"], req["volume"], req["sl"], req["tp"], req["comment"], req["magic"], req["position"]) == \
        ("XAUUSD", "BUY", D("0.01"), D("2640"), D("2700"), cl, 530001, 0)
    assert req["price"] == D("2650.20") and req["deviation"] == 20
    assert [p.comment for p in desk.s.positions] == [cl] and desk.s.positions[0].ticket == rec["position_ticket"]
    assert sorted(p.name for p in (desk.bridge / "inbox").iterdir()) == [f"{cl}.claim"]          # the transport's marker stays
    assert json.loads((desk.bridge / "journal" / f"{cl}.json").read_text())["phase"] == "FINAL"
    ack = desk.ack(cl)
    assert ack["schema"] == V.ACK_SCHEMA and ack["volume_filled"] == "0.01" and ack["reduce_only"] is False and ack["cloid"] == cl
    assert not list(desk.bridge.rglob("*" + V.TMP_SUFFIX))


def test_disarmed_default_refuses_openings_but_reductions_go(tmp_path):
    desk = Desk(tmp_path)                                              # shipped defaults: InpLiveArmed = false
    pos = desk.position(volume="0.05")
    refused(desk, opening(cloid("disarmed")), "EA_DISARMED")
    rec = desk.run(reduction(cloid("disarmed-close"), volume="0.02", ticket=pos.ticket))
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.02") and pos.volume == D("0.03")
    assert len(desk.s.sent_requests) == 1 and desk.s.sent_requests[0]["position"] == pos.ticket


def test_contest_always_refused_and_real_account_enforced(tmp_path):
    """The EA's own CONTEST refusal, reached by a signed command: it holds whether or not the transport also refuses CONTEST
    (W53-1 makes Mt5BridgeTransport._opening_gate refuse it first, so a transport send would never reach the EA)."""
    contest = Desk(tmp_path / "c", trade_mode="CONTEST", armed=True)
    refused(contest, contest.signed(cloid("contest")), "ACCOUNT_CONTEST_REFUSED", signed=True)
    pos = contest.position()
    assert contest.run(reduction(cloid("contest-close"), ticket=pos.ticket))["status"] == "filled"   # closing still goes
    demo = Desk(tmp_path / "d", trade_mode="DEMO", armed=True)
    demo.s.inputs.require_real_account = True
    refused(demo, demo.signed(cloid("demo")), "ACCOUNT_NOT_REAL", signed=True)   # the EA's own check, whatever the transport does
    real = Desk(tmp_path / "r", armed=True)
    real.s.inputs.require_real_account = True
    assert real.run(opening(cloid("real")))["status"] == "filled"


def test_mandatory_protective_stop_loss_and_take_profit_sides(tmp_path):
    desk = Desk(tmp_path, armed=True)                                  # XAUUSD bid 2650.00 / ask 2650.20
    refused(desk, desk.signed(cloid("no-sl"), sl=None), "STOP_LOSS_MISSING", signed=True)
    refused(desk, desk.signed(cloid("fine-sl"), sl="2649.995"), "STOP_LOSS_OFF_POINT", signed=True)
    refused(desk, opening(cloid("sl-above-bid"), sl=D("2650.10")), "STOP_LOSS_WRONG_SIDE")
    refused(desk, opening(cloid("sell-sl-below-ask"), side="SELL", sl=D("2650.10")), "STOP_LOSS_WRONG_SIDE")
    refused(desk, opening(cloid("tp-inside"), tp=D("2650.10")), "TAKE_PROFIT_WRONG_SIDE")
    refused(desk, opening(cloid("sell-tp-inside"), side="SELL", sl=D("2660"), tp=D("2650.10")), "TAKE_PROFIT_WRONG_SIDE")
    refused(desk, desk.signed(cloid("fine-tp"), tp="2700.001"), "TAKE_PROFIT_OFF_POINT", signed=True)
    desk.s.symbols["XAUUSD"].stops_level = 100                         # 1.00 away from the quote at least
    refused(desk, opening(cloid("sl-near"), sl=D("2649.50")), "STOP_LOSS_INSIDE_STOPS_LEVEL")
    refused(desk, opening(cloid("tp-near"), sl=D("2640"), tp=D("2650.50")), "TAKE_PROFIT_INSIDE_STOPS_LEVEL")
    rec = desk.run(opening(cloid("sl-ok"), sl=D("2649.00"), tp=D("2651.00")))
    assert rec["status"] == "filled" and desk.s.sent_requests[-1]["sl"] == D("2649.00")
    sell = desk.run(opening(cloid("sell-ok"), side="SELL", sl=D("2651.20"), tp=D("2649.00")))
    assert sell["status"] == "filled" and desk.s.sent_requests[-1]["price"] == D("2650.00")


def test_lot_cap_and_market_gates_fail_closed(tmp_path):
    desk = Desk(tmp_path, armed=True)
    refused(desk, opening(cloid("two-micro"), volume=D("0.02")), "ABOVE_MAX_LOT_PER_ORDER")
    refused(desk, desk.signed(cloid("off-step"), volume="0.015"), "VOLUME_OFF_STEP", signed=True)
    desk.s.inputs.max_lot_per_order = D("1")
    desk.s.symbols["XAUUSD"].volume_max = D("0.5")
    refused(desk, opening(cloid("broker-max"), volume=D("0.6")), "ABOVE_BROKER_MAX_LOT")
    desk.s.symbols["XAUUSD"].volume_min = D("0.10")
    refused(desk, opening(cloid("below-min")), "BELOW_MIN_LOT")
    desk.s.symbols["XAUUSD"].volume_min = D("0.01")
    desk.s.inputs.max_lot_per_order = D("0.01")
    desk.s.symbols["XAUUSD"].ask = D("2650.51")                        # 51 points
    refused(desk, opening(cloid("wide")), "SPREAD_TOO_WIDE")
    desk.s.symbols["XAUUSD"].ask = D("2650.50")                        # exactly 50 points: allowed
    assert desk.run(opening(cloid("fifty")))["status"] == "filled"
    desk.s.realized_today = D("-40")
    desk.s.positions[-1].profit = D("-60")                             # realized + floating = -100
    refused(desk, opening(cloid("day-loss")), "DAILY_LOSS_LIMIT")
    desk.s.positions[-1].profit = D("-59.99")
    assert desk.run(opening(cloid("day-ok")))["status"] == "filled"
    desk.s.inputs.allowed_symbols = "EURUSD"
    refused(desk, opening(cloid("not-allowed")), "SYMBOL_NOT_ALLOWED")
    desk.s.inputs.allowed_symbols = "XAUUSD,EURUSD,GBPUSD,USDJPY"
    for attr, val, reason in (("currency", "EUR", "ACCOUNT_CURRENCY_NOT_USD"), ("trade_allowed", False, "TRADING_NOT_ALLOWED"),
                              ("order_check_retcode", 10019, "ORDER_CHECK_FAILED")):
        old = getattr(desk.s, attr)
        setattr(desk.s, attr, val)
        rec = refused(desk, opening(cloid(f"gate-{attr}")), reason)
        setattr(desk.s, attr, old)
    assert rec["retcode"] == 10019
    desk.s.symbols["XAUUSD"].trade_mode = "CLOSEONLY"
    refused(desk, opening(cloid("close-only")), "SYMBOL_TRADE_DISABLED")
    pos = desk.position(ticket=777_001, volume="0.03")
    assert desk.run(reduction(cloid("close-only-close"), ticket=pos.ticket))["status"] == "filled"   # closing a close-only symbol
    desk.s.symbols["XAUUSD"].trade_mode = "FULL"
    desk.s.inputs.max_lot_per_order = D("0")
    refused(desk, opening(cloid("bad-inputs")), "INPUTS_INVALID")
    assert desk.run(reduction(cloid("bad-inputs-close"), ticket=pos.ticket))["status"] == "filled"
    desk.s.inputs.max_lot_per_order = D("0.01")
    desk.s.journal_writable = False
    refused(desk, opening(cloid("no-journal")), "JOURNAL_WRITE_FAILED")     # an opening never goes without its marker


def test_global_halt_blocks_openings_cancels_own_pending_and_lets_reductions_go(tmp_path):
    for marker in ("file", "folder", "txt"):
        desk = Desk(tmp_path / marker, armed=True)
        own = V.SimOrder(41, "XAUUSD", "pending-own", 530001)
        foreign = V.SimOrder(42, "XAUUSD", "pending-other", 99)
        desk.s.working_orders += [own, foreign]
        halt = desk.bridge / ("GLOBAL_HALT.txt" if marker == "txt" else "GLOBAL_HALT")
        halt.mkdir() if marker == "folder" else halt.write_text("", encoding="ascii")
        refused(desk, opening(cloid(f"halt-{marker}")), "GLOBAL_HALT")
        assert desk.s.cancelled_orders == [41] and desk.s.working_orders == [foreign]
        assert desk.t.heartbeat()["global_halt"] is True
        pos = desk.position()
        assert desk.run(reduction(cloid(f"halt-close-{marker}"), ticket=pos.ticket))["status"] == "filled"
        halt.rmdir() if marker == "folder" else halt.unlink()
        assert desk.run(opening(cloid(f"after-halt-{marker}")))["status"] == "filled"
        assert desk.t.heartbeat()["global_halt"] is False


# ===================================================================================================== reductions

def test_hedging_reduce_only_is_ticket_matched_and_clamped(tmp_path):
    desk = Desk(tmp_path)                                              # disarmed: reductions only
    long_x = desk.position(ticket=500_001, side="BUY", volume="0.05")
    eur = desk.position(ticket=500_002, side="SELL", volume="0.03", symbol="EURUSD")
    refused(desk, reduction(cloid("same-side"), side="BUY", ticket=long_x.ticket), "REDUCE_ONLY_WRONG_SIDE")
    refused(desk, reduction(cloid("no-such-ticket"), ticket=123_456), "REDUCE_ONLY_POSITION_NOT_FOUND")
    refused(desk, reduction(cloid("other-symbol"), side="BUY", ticket=eur.ticket), "REDUCE_ONLY_POSITION_NOT_FOUND")
    refused(desk, desk.signed(cloid("ticketless"), side="SELL", sl=None, reduce_only=True, expires_ms=None), "REDUCE_ONLY_POSITION_NOT_FOUND",
            signed=True)
    rec = desk.run(reduction(cloid("oversize"), volume="0.10", ticket=long_x.ticket))
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.05") and rec["position_ticket"] == long_x.ticket
    assert desk.s.sent_requests[-1]["volume"] == D("0.05") and desk.s.sent_requests[-1]["position"] == long_x.ticket
    assert [p.ticket for p in desk.s.positions] == [eur.ticket]       # closed, and no short opened
    rec = desk.run(reduction(cloid("eur-close"), side="BUY", volume="0.01", ticket=eur.ticket, symbol="EURUSD"))
    assert rec["status"] == "filled" and eur.volume == D("0.02") and eur.side == "SELL"


def test_netting_reduce_only_never_opens_and_never_flips(tmp_path):
    desk = Desk(tmp_path, margin_mode="NETTING", armed=True)
    refused(desk, reduction(cloid("flat")), "REDUCE_ONLY_WOULD_OPEN_OR_FLIP")
    assert desk.s.positions == []
    long_x = desk.position(ticket=600_001, side="BUY", volume="0.05")
    refused(desk, reduction(cloid("same-dir"), side="BUY"), "REDUCE_ONLY_WOULD_OPEN_OR_FLIP")
    refused(desk, reduction(cloid("wrong-ticket"), ticket=600_999), "REDUCE_ONLY_POSITION_NOT_FOUND")
    assert long_x.volume == D("0.05")
    rec = desk.run(reduction(cloid("partial"), volume="0.02"))
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.02") and long_x.volume == D("0.03") and long_x.side == "BUY"
    rec = desk.run(reduction(cloid("oversize"), volume="0.08", ticket=600_001))
    assert rec["filled_amount"] == D("0.03") and desk.s.sent_requests[-1]["volume"] == D("0.03")
    assert desk.s.positions == [] and desk.s.flips == 0                 # flat: never short
    desk.position(ticket=600_002, side="SELL", volume="0.04")
    rec = desk.run(reduction(cloid("short-cover"), side="BUY", volume="1.00"))
    assert rec["filled_amount"] == D("0.04") and desk.s.positions == [] and desk.s.flips == 0
    assert desk.s.sent_requests[-1]["volume"] == D("0.04")
    refused(desk, reduction(cloid("flat-again"), side="BUY"), "REDUCE_ONLY_WOULD_OPEN_OR_FLIP")


@pytest.mark.parametrize("margin_mode", ["NETTING", "HEDGING"])
def test_reduce_only_property_random_walk(tmp_path, margin_mode):
    """200 random reductions against random positions: no reduce_only deal ever opens, adds to or flips a position."""
    rng = random.Random(53_2)
    desk = Desk(tmp_path, margin_mode=margin_mode)
    tick = 700_000
    for step in range(200):
        if rng.random() < 0.35 or not desk.s.positions:
            sym = rng.choice(["XAUUSD", "EURUSD"])
            if margin_mode == "NETTING" and any(p.symbol == sym for p in desk.s.positions):
                continue
            tick += 1
            desk.position(ticket=tick, side=rng.choice(["BUY", "SELL"]), volume=str(D(rng.randint(1, 9)) / 100), symbol=sym)
        target = rng.choice(desk.s.positions) if desk.s.positions and rng.random() < 0.8 else None
        sym = target.symbol if target else rng.choice(["XAUUSD", "EURUSD"])
        side = rng.choice(["BUY", "SELL"])
        ticket = target.ticket if (target and margin_mode == "HEDGING") or (target and rng.random() < 0.3) else None
        if margin_mode == "HEDGING" and ticket is None:
            ticket = rng.choice([999_999, tick])
        before = {p.ticket: (p.side, p.volume, p.symbol) for p in desk.s.positions}
        n_sent = len(desk.s.sent_requests)
        desk.run(reduction(cloid(f"walk-{margin_mode}-{step}"), side=side, volume=str(D(rng.randint(1, 15)) / 100), ticket=ticket,
                           symbol=sym))
        after = {p.ticket: (p.side, p.volume, p.symbol) for p in desk.s.positions}
        assert set(after) <= set(before), "a reduction opened a position"
        for t_, (s_, v_, _sym) in after.items():
            assert s_ == before[t_][0] and v_ <= before[t_][1], "a reduction flipped or added"
        if len(desk.s.sent_requests) > n_sent:
            req = desk.s.sent_requests[-1]
            assert req["position"] in before and req["volume"] <= before[req["position"]][1]
            assert req["type"] != before[req["position"]][0]
    assert desk.s.flips == 0 and len(desk.s.sent_requests) > 40


# ===================================================================================================== integrity and time

def test_tampered_or_malformed_commands_are_refused_before_any_send(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = desk.send(opening(cloid("tamper")))
    p = desk.bridge / "inbox" / f"{cl}.json"
    p.write_bytes(p.read_bytes().replace(b'"volume":"0.01"', b'"volume":"0.05"'))
    refused(desk, cl, "SHA256_MISMATCH", signed=True)
    cl2 = desk.send(opening(cloid("upper")))
    p2 = desk.bridge / "inbox" / f"{cl2}.json"
    raw = p2.read_bytes()
    p2.write_bytes(raw[:-66] + raw[-66:-2].upper() + raw[-2:])        # digest in upper case: not the transport's form
    refused(desk, cl2, "BAD_COMMAND_JSON", signed=True)
    cl3 = cloid("reorder")
    body = {"cloid": cl3, "schema": T.MT5_BRIDGE_SCHEMA, "comment": cl3, "magic": 7, "action": "DEAL", "symbol": "XAUUSD", "side": "BUY",
            "volume": "0.01", "sl": "2640", "tp": None, "position_ticket": None, "reduce_only": False, "deviation_points": 20,
            "created_ms": desk.s.now_ms, "expires_ms": desk.s.now_ms + 10_000}
    V.write_signed_command(desk.bridge, body)                          # a valid digest over the wrong key order
    refused(desk, cl3, "BAD_COMMAND_JSON", signed=True)
    refused(desk, desk.signed(cloid("cloid-swap"), cloid="apx-some-other-cloid"), "COMMENT_CLOID_MISMATCH", signed=True)
    refused(desk, desk.signed(cloid("pending"), action="PENDING"), "ACTION_UNSUPPORTED", signed=True)
    refused(desk, desk.signed(cloid("schema2"), schema="apex.mt5.bridge.cmd.v2"), "BAD_COMMAND_SCHEMA", signed=True)
    refused(desk, desk.signed(cloid("neg-vol"), volume="-0.01"), "BAD_COMMAND_FIELD", signed=True)
    refused(desk, desk.signed(cloid("open-ticket"), position_ticket=5), "OPENING_TAKES_NO_TICKET", signed=True)
    refused(desk, desk.signed(cloid("reduce-sl"), reduce_only=True, position_ticket=5, expires_ms=None), "REDUCE_TAKES_NO_SL_TP", signed=True)
    other = cloid("renamed")
    good = desk.signed(cloid("renamed-src"))                           # a valid command under another valid comment's name
    (desk.bridge / "inbox" / f"{good}.json").rename(desk.bridge / "inbox" / f"{other}.json")
    refused(desk, other, "COMMENT_FILENAME_MISMATCH", signed=True)
    big = cloid("big")
    (desk.bridge / "inbox" / f"{big}.json").write_bytes(b"{" + b" " * 5000 + b"}")
    refused(desk, big, "BAD_COMMAND_SIZE", signed=True)
    bad = cloid("nonascii")
    (desk.bridge / "inbox" / f"{bad}.json").write_bytes('{"schema":"caf\u00e9"}'.encode("utf-8") + b" " * 80)
    refused(desk, bad, "BAD_COMMAND_JSON", signed=True)
    assert desk.s.sent_requests == []


def test_expired_openings_refused_and_reductions_never_expire(tmp_path):
    desk = Desk(tmp_path, armed=True)
    late = desk.send(opening(cloid("late")))                           # created NOW, expires NOW + 10 s
    desk.cycle(10_000)                                                 # the end of second NOW + 10 s is past expires_ms
    assert desk.ack(late)["reason"] == "COMMAND_EXPIRED" and desk.s.sent_requests == []
    desk.cycle(10_000)                                                 # a fresh heartbeat at NOW + 20 s
    ok = desk.send(opening(cloid("in-time")))
    desk.cycle(9_000)
    assert desk.t.lookup(ok)["status"] == "filled"
    pos = desk.position()
    slow = desk.send(reduction(cloid("slow-close"), ticket=pos.ticket))
    desk.cycle(86_400_000)                                             # a day later: a reduction carries no expiry
    assert desk.t.lookup(slow)["status"] == "filled"
    refused(desk, desk.signed(cloid("no-expiry"), expires_ms=None), "COMMAND_EXPIRY_MISSING", signed=True)
    refused(desk, desk.signed(cloid("long-ttl"), expires_ms=desk.s.now_ms + 600_000), "COMMAND_TTL_INVALID", signed=True)
    refused(desk, desk.signed(cloid("future"), created_ms=desk.s.now_ms + 7_000, expires_ms=desk.s.now_ms + 17_000),
            "COMMAND_CLOCK_SKEW", signed=True)
    refused(desk, desk.signed(cloid("reduce-expired"), sl=None, reduce_only=True, position_ticket=pos.ticket, expires_ms=desk.s.now_ms - 1),
            "COMMAND_EXPIRED", signed=True)                            # a reduction that set its own expiry keeps it


# ===================================================================================================== idempotency

def test_duplicate_comment_is_never_sent_twice(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("dup")
    desk.send(opening(cl))
    raw = (desk.bridge / "inbox" / f"{cl}.json").read_bytes()
    desk.cycle()
    assert desk.t.lookup(cl)["status"] == "filled" and len(desk.s.sent_requests) == 1
    assert desk.t.send(opening(cl))["status"] == "ALREADY_QUEUED"     # the transport's own claim
    (desk.bridge / "inbox" / f"{cl}.json").write_bytes(raw)            # re-delivered anyway
    assert desk.cycle()["acks"] == [] and not (desk.bridge / "inbox" / f"{cl}.json").exists()
    (desk.bridge / "outbox" / f"{cl}.json").unlink()                   # ack and journal lost: the venue still knows
    (desk.bridge / "journal" / f"{cl}.json").unlink()
    (desk.bridge / "inbox" / f"{cl}.json").write_bytes(raw)
    desk.cycle()
    ack = desk.ack(cl)
    assert ack["status"] == "filled" and ack["reason"] == "ALREADY_EXECUTED" and ack["idempotent"] is True
    assert len(desk.s.sent_requests) == 1 and len(desk.s.positions) == 1


def test_crash_between_order_send_and_ack_is_reconciled_not_resent(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = desk.send(opening(cloid("crash")))
    desk.s.crash_after_send = True
    with pytest.raises(V.SimulatedCrash):
        desk.cycle()
    assert (desk.bridge / "inbox" / f"{cl}.json").exists() and not (desk.bridge / "outbox" / f"{cl}.json").exists()
    assert json.loads((desk.bridge / "journal" / f"{cl}.json").read_text())["phase"] == "SENDING"
    assert desk.t.lookup(cl)["status"] == "queued"                    # never "not there": no blind resend
    desk.cycle()                                                       # restart
    rec = desk.t.lookup(cl)
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.01") and desk.ack(cl)["idempotent"] is True
    assert len(desk.s.sent_requests) == 1 and len(desk.s.positions) == 1


def test_server_rewritten_comment_tail_still_counts_as_sent(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("rewritten")
    desk.s.deals.append(V.SimDeal(1, 2, 3, "XAUUSD", "BUY", D("0.01"), D("2650.20"), cl + "[sl 2640]", 530001))
    desk.send(opening(cl))
    desk.cycle()
    assert desk.ack(cl)["reason"] == "ALREADY_EXECUTED" and desk.s.sent_requests == []
    short = "abc"                                                      # a short stored comment never matches by prefix
    assert not V._comment_matches("abcdef", short) and V._comment_matches(cl + "xyz", cl)


def test_ambiguous_send_answers_are_reconciled_never_called_rejected(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = desk.send(opening(cloid("timeout")))
    desk.s.send_retcode = V.RC_TIMEOUT
    desk.cycle()
    rec = desk.t.lookup(cl)
    assert rec["status"] == "unknown" and desk.ack(cl)["reason"] == "ORDER_SEND_UNKNOWN" and not venue_record_dead(rec)
    assert json.loads((desk.bridge / "journal" / f"{cl}.json").read_text())["phase"] == "RECONCILE"
    desk.s.deals.append(V.SimDeal(77, 78, 79, "XAUUSD", "BUY", D("0.01"), D("2650.20"), cl, 530001))   # the fill shows up late
    desk.cycle(5_000)
    rec = desk.t.lookup(cl)
    assert rec["status"] == "filled" and rec["deal"] == 77 and len(desk.s.sent_requests) == 1
    assert json.loads((desk.bridge / "journal" / f"{cl}.json").read_text())["phase"] == "FINAL"
    lost = desk.send(opening(cloid("lost-answer")))
    desk.s.send_retcode, desk.s.fill_on_ambiguous = V.RC_CONNECTION, True
    desk.cycle()
    assert desk.t.lookup(lost)["status"] == "filled" and desk.ack(lost)["reason"] == "ALREADY_EXECUTED"
    desk.s.fill_on_ambiguous = False
    placed = desk.send(opening(cloid("placed")))
    desk.s.send_retcode = V.RC_PLACED
    desk.cycle()
    assert desk.t.lookup(placed)["status"] == "placed"
    no_money = desk.send(opening(cloid("no-money")))
    desk.s.send_retcode = 10019
    desk.cycle()
    rec = desk.t.lookup(no_money)
    assert rec["status"] == "rejected" and rec["retcode"] == 10019 and desk.ack(no_money)["reason"] == "ORDER_SEND_REJECTED"
    assert json.loads((desk.bridge / "journal" / f"{no_money}.json").read_text())["phase"] == "FINAL"


def test_history_unreadable_fails_openings_closed_but_reductions_go(tmp_path):
    desk = Desk(tmp_path, armed=True)
    desk.s.history_available = False
    refused(desk, opening(cloid("blind")), "HISTORY_UNAVAILABLE")
    pos = desk.position()
    assert desk.run(reduction(cloid("blind-close"), ticket=pos.ticket))["status"] == "filled"
    assert desk.t.heartbeat()["daily_pnl"] is None


def test_invalid_inbox_names_are_quarantined_never_parsed(tmp_path):
    desk = Desk(tmp_path, armed=True)
    inbox = desk.bridge / "inbox"
    names = ("bad.name.json", "x" * 25 + ".json", "has space.json")
    for n in names:
        (inbox / n).write_bytes(b"{}")
    (inbox / "apxkeep.claim").write_bytes(b"")
    (inbox / "apxkeep.json.123.abcd.tmp").write_bytes(b"{}")
    desk.cycle()
    assert sorted(p.name for p in inbox.iterdir()) == ["apxkeep.claim", "apxkeep.json.123.abcd.tmp"]
    assert len(list((desk.bridge / "quarantine").iterdir())) == 3 and list((desk.bridge / "outbox").iterdir()) == []
    assert desk.s.sent_requests == []


def test_every_ack_reads_through_normalize_and_nothing_is_left_half_written(tmp_path):
    desk = Desk(tmp_path, armed=True)
    pos = desk.position()
    desk.run(opening(cloid("n1")))
    desk.run(reduction(cloid("n2"), ticket=pos.ticket))
    refused(desk, opening(cloid("n3"), volume=D("0.05")), "ABOVE_MAX_LOT_PER_ORDER")
    for f in (desk.bridge / "outbox").iterdir():
        rec = T.normalize_mt5_result(T.parse_json_exact(f.read_bytes()), f.stem)
        assert rec["status"] in ("filled", "rejected") and type(rec["filled_amount"]) is D
    assert not list(desk.bridge.rglob("*" + V.TMP_SUFFIX))


# ===================================================================================================== module boundary and docs

def _docstring_nodes(tree: ast.AST) -> set:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                out.add(id(first.value))
    return out


def _executable_refs(src: str, needle: str) -> list:
    """Every import of `needle` and every non-docstring string literal naming it (importlib / __import__ / runpy targets).
    Prose in comments and docstrings is not a reference: Wave 60 PR-B4's mt5_live_bridge_server.py names the verifier as the EA
    contract's pin in its module docstring and never imports it."""
    tree = ast.parse(src)
    docs = _docstring_nodes(tree)
    refs = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            refs += [a.name for a in node.names if needle in a.name]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if needle in mod or any(needle in a.name for a in node.names):
                refs.append(f"from {mod} import {', '.join(a.name for a in node.names)}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and needle in node.value and id(node) not in docs:
            refs.append(node.value[:80])
    return refs


# Offline tools that may import the verifier: the latency bench times it and is itself never live-reachable (LIVE_ORDER_CAPABLE
# False, asserted below; tests/test_live_reachability.py keeps it out of every live entry point).
OFFLINE_VERIFIER_IMPORTERS = frozenset({"apex/latency_bench.py", "apex/readiness_doctor_w62.py"})   # the doctor only names its path


def test_verifier_is_offline_and_never_imported_by_live_code():
    for rel in OFFLINE_VERIFIER_IMPORTERS:
        assert re.search(r"^LIVE_ORDER_CAPABLE(?::\s*bool)?\s*=\s*False", (ROOT / rel).read_text(encoding="utf-8"), re.M), rel
    assert V.LIVE_ORDER_CAPABLE is False and T.LIVE_ORDER_CAPABLE is False
    for base in ("apex", "scripts"):
        for p in (ROOT / base).rglob("*.py"):
            if p.name == "mt5_ea_verifier.py" or p.relative_to(ROOT).as_posix() in OFFLINE_VERIFIER_IMPORTERS:
                continue
            src = p.read_text(encoding="utf-8", errors="replace")
            if "mt5_ea_verifier" not in src:
                continue
            assert _executable_refs(src, "mt5_ea_verifier") == [], p
    # the scan itself still catches every executable form
    for bad in ("import apex.live.mt5_ea_verifier", "from apex.live import mt5_ea_verifier",
                "from apex.live.mt5_ea_verifier import main", "importlib.import_module('apex.live.mt5_ea_verifier')",
                "def f():\n    '''doc'''\n    return __import__('apex.live.mt5_ea_verifier')"):
        assert _executable_refs(bad, "mt5_ea_verifier"), bad
    assert _executable_refs('"""names apex/live/mt5_ea_verifier.py"""\n# mt5_ea_verifier\nx = 1\n', "mt5_ea_verifier") == []


def test_owner_readme_covers_install_canary_and_halt():
    text = README.read_text(encoding="utf-8")
    for needle in ("MQL5\\Experts", "MetaEditor", "0 errors, 0 warnings", "Algo Trading", "XAUUSD", "heartbeat.json", "InpLiveArmed",
                   "InpRequireRealAccount", "0.01", "GLOBAL_HALT", "require_demo_account=False", "APEX_MT5_BRIDGE_ARMED",
                   "python -m apex.live.mt5_ea_verifier", "Common\\Files\\apex_mt5_bridge",
                   # review P1-1, P0-4, P1-4
                   "require_real_account=True", "HEDGING", "icacls", "trade_allowed", "journal\\pending", "IOC"):
        assert needle in text, needle
    assert "testnet" not in text.lower()
    # review P1-4: switching Algo Trading off does not delete the heartbeat (only removing the EA does)
    assert "switching **Algo Trading** off, stops everything; the heartbeat file is deleted" not in text
    assert re.search(r"Algo Trading\*\* off[^*]*`trade_allowed` `false`", text)


# ===================================================================================================== review fixes (REQUEST_CHANGES on e845ef1c)
# One test per finding. Each fails on e845ef1c (the EA, simulator and verifier of that commit) and passes now.

def c24(prefix: str, i: int = 0) -> str:
    """A 24-character comment-safe cloid: its own MT5 comment, so the test chooses its inbox file name and sort order."""
    s = f"{prefix}{i:0{24 - len(prefix)}d}"
    assert len(s) == 24 and T.mt5_comment(s) == s
    return s


def phase(desk: Desk, cl: str) -> str:
    return json.loads((desk.bridge / "journal" / f"{T.mt5_comment(cl)}.json").read_text(encoding="ascii"))["phase"]


def test_p0_1_upper_case_json_is_quarantined_and_never_wedges_the_inbox(tmp_path):
    desk = Desk(tmp_path, armed=True)
    inbox = desk.bridge / "inbox"
    for i in range(20):                                                # Windows lists "*.json" case-insensitively
        (inbox / f"{c24('apxA', i)}.JSON").write_bytes(b"{}")
    cl = desk.send(opening(cloid("after-upper")))
    desk.cycle()
    assert desk.t.lookup(cl)["status"] == "filled"
    assert len(list((desk.bridge / "quarantine").iterdir())) == 20
    assert sorted(p.name for p in inbox.iterdir()) == [f"{cl}.claim"]


def test_p0_1_every_reduction_runs_before_any_opening(tmp_path):
    desk = Desk(tmp_path, armed=True)
    pos = desk.position(volume="0.05")
    opens = [desk.send(opening(c24("apxB", i))) for i in range(20)]
    red = desk.send(reduction(c24("zzzR"), ticket=pos.ticket))        # sorts after every opening
    desk.cycle()
    assert desk.ack(red)["status"] == "filled" and desk.s.sent_requests[0]["position"] == pos.ticket
    assert sum((desk.bridge / "outbox" / f"{o}.json").exists() for o in opens) == V.MAX_CMDS_PER_TICK


def test_p0_1_skipped_files_do_not_use_the_opening_budget(tmp_path):
    desk = Desk(tmp_path, armed=True)
    locked = [desk.send(opening(c24("apxC", i))) for i in range(V.MAX_CMDS_PER_TICK)]
    last = desk.send(opening(c24("apxD")))
    desk.s.unreadable_on_run = {f"{c}.json" for c in locked}           # read fine when classified, locked when run
    desk.cycle()
    assert desk.t.lookup(last)["status"] == "filled"
    assert all(desk.t.lookup(c)["status"] == "queued" for c in locked)
    desk.s.unreadable_on_run = set()
    desk.cycle()
    assert all(desk.t.lookup(c)["status"] == "filled" for c in locked)


def test_p0_1_an_unreadable_command_holds_openings_but_never_reductions(tmp_path):
    desk = Desk(tmp_path, armed=True)
    pos = desk.position()
    locked = desk.send(opening(c24("apxE")))
    op = desk.send(opening(c24("apxF")))
    red = desk.send(reduction(c24("apxG"), ticket=pos.ticket))
    desk.s.unreadable = {f"{locked}.json"}                             # could be a reduction: no opening goes this tick
    out = desk.cycle()
    assert desk.ack(red)["status"] == "filled" and desk.t.lookup(op)["status"] == "queued"
    assert out["heartbeat"]["inbox_unreadable"] == 1 and desk.t.heartbeat()["inbox_unreadable"] == 1
    desk.s.unreadable = set()
    desk.cycle()
    assert desk.t.lookup(op)["status"] == "filled" and desk.t.lookup(locked)["status"] == "filled"


def test_p0_1_a_reduction_behind_1030_files_is_still_run_first(tmp_path):
    desk = Desk(tmp_path)                                              # disarmed: openings are refused 16 per tick
    pos = desk.position()
    for i in range(1030):
        desk.signed(c24("apxH", i))
    red = desk.send(reduction(c24("zzzS"), ticket=pos.ticket))
    out = desk.cycle()
    assert desk.ack(red)["status"] == "filled" and out["heartbeat"]["inbox_pending"] == 1031


def test_p0_2_stop_loss_close_with_a_rewritten_comment_is_never_counted(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("sl-rewrite")
    desk.send(opening(cl))
    raw = (desk.bridge / "inbox" / f"{cl}.json").read_bytes()
    desk.cycle()
    first = desk.ack(cl)
    # the stop fires: the server books the close under a LATER order whose comment starts with ours
    desk.s.history_orders.append(V.SimOrder(990_001, "XAUUSD", cl + "[sl 2640.00]", 530001, "FILLED", "SELL", D("0.01"), D("0")))
    desk.s.deals.append(V.SimDeal(990_002, 990_001, first["position_ticket"], "XAUUSD", "SELL", D("0.01"), D("2640.00"),
                                  cl + "[sl 2640.00]", 530001))
    desk.s.positions.clear()
    (desk.bridge / "outbox" / f"{cl}.json").unlink()                   # ack and journal lost: the venue is asked
    (desk.bridge / "journal" / f"{cl}.json").unlink()
    (desk.bridge / "inbox" / f"{cl}.json").write_bytes(raw)
    desk.cycle()
    ack = desk.ack(cl)
    assert (ack["status"], ack["volume_filled"], ack["side"], ack["order"], ack["deal"]) == \
        ("filled", "0.01", "BUY", first["order"], first["deal"])
    assert ack["reason"] == "ALREADY_EXECUTED" and len(desk.s.sent_requests) == 1


def test_p0_2_without_a_history_order_only_the_earliest_deal_order_counts(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("deal-fallback")
    desk.s.deals += [V.SimDeal(10, 100, 7, "XAUUSD", "BUY", D("0.01"), D("2650.20"), cl, 530001),
                     V.SimDeal(11, 101, 7, "XAUUSD", "SELL", D("0.01"), D("2640.00"), cl + "[sl 2640.00]", 530001)]
    desk.signed(cl)
    desk.cycle()
    ack = desk.ack(cl)
    assert (ack["status"], ack["volume_filled"], ack["side"], ack["order"], ack["deal"]) == ("filled", "0.01", "BUY", 100, 10)
    assert desk.s.sent_requests == []


def test_p0_2_ioc_partial_fill_then_cancel_is_a_fill_never_dead(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("ioc-partial")
    desk.s.history_orders.append(V.SimOrder(700_001, "XAUUSD", cl, 530001, "CANCELED", "BUY", D("0.05"), D("0.03")))
    desk.signed(cl)
    desk.cycle()
    rec = desk.t.lookup(cl)
    assert rec["status"] == "partially_filled" and rec["filled_amount"] == D("0.02") and not venue_record_dead(rec)
    assert desk.s.sent_requests == [] and phase(desk, cl) == "RECONCILE"       # no deal ticket yet: keep looking


def test_p0_2_traded_order_without_synced_deals_is_unknown_until_they_land(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("no-deals-yet")
    desk.s.history_orders.append(V.SimOrder(700_002, "XAUUSD", cl, 530001, "FILLED", "BUY", D("0.01"), D("0.01")))
    desk.signed(cl)
    desk.cycle()
    rec = desk.t.lookup(cl)
    assert rec["status"] == "unknown" and not venue_record_dead(rec) and desk.s.sent_requests == []
    desk.s.deals.append(V.SimDeal(700_003, 700_002, 700_002, "XAUUSD", "BUY", D("0.01"), D("2650.20"), cl, 530001))
    desk.cycle(5_000)
    rec = desk.t.lookup(cl)
    assert rec["status"] == "filled" and rec["deal"] == 700_003 and rec["filled_amount"] == D("0.01") and phase(desk, cl) == "FINAL"


def test_p0_3_disconnected_terminal_refuses_openings(tmp_path):
    desk = Desk(tmp_path, armed=True)
    desk.s.connected = False
    refused(desk, desk.signed(cloid("offline")), "TRADING_NOT_ALLOWED", signed=True)
    hb = desk.t.heartbeat()
    assert hb["connected"] is False and hb["trade_allowed"] is False


def test_p0_3_no_server_clock_fails_closed_for_openings_only(tmp_path):
    desk = Desk(tmp_path, armed=True)
    desk.s.server_clock_ok = False                                     # TimeTradeServer() and TimeCurrent() read 0
    refused(desk, desk.signed(cloid("no-clock")), "HISTORY_UNAVAILABLE", signed=True)
    pos = desk.position()
    assert desk.run(reduction(cloid("no-clock-close"), ticket=pos.ticket))["status"] == "filled"
    assert desk.t.heartbeat()["daily_pnl"] is None


def test_p0_3_unknown_account_trade_mode_is_refused(tmp_path):
    desk = Desk(tmp_path, trade_mode="UNKNOWN", armed=True)
    refused(desk, desk.signed(cloid("odd-mode")), "ACCOUNT_TRADE_MODE_UNKNOWN", signed=True)


def test_p0_4_reductions_fill_ioc_first_and_never_rest(tmp_path):
    desk = Desk(tmp_path, armed=True)
    pos = desk.position(volume="0.05")
    spec = desk.s.symbols["XAUUSD"]
    desk.run(reduction(cloid("ioc-close"), ticket=pos.ticket))
    assert desk.s.sent_requests[-1]["filling"] == "IOC"
    desk.run(opening(cloid("fok-open")))
    assert desk.s.sent_requests[-1]["filling"] == "FOK"
    spec.filling_ioc = False
    desk.run(reduction(cloid("fok-close"), ticket=pos.ticket))
    assert desk.s.sent_requests[-1]["filling"] == "FOK"
    spec.filling_fok, spec.exec_mode = False, "EXCHANGE"
    desk.run(reduction(cloid("never-return"), ticket=pos.ticket))
    assert desk.s.sent_requests[-1]["filling"] == "FOK"                # a reduction never rests
    desk.run(opening(cloid("exchange-open")))
    assert desk.s.sent_requests[-1]["filling"] == "RETURN"
    spec.exec_mode = "MARKET"
    desk.run(opening(cloid("market-open")))
    assert desk.s.sent_requests[-1]["filling"] == "FOK"                # never RETURN under Market Execution


@pytest.mark.parametrize("margin_mode", ["HEDGING", "NETTING"])
def test_p0_4_a_stop_firing_between_the_check_and_the_send(tmp_path, margin_mode):
    """The race a reduction cannot close by itself: the position goes after the EA's last check. A hedging server refuses the named
    ticket (10036); a netting server may ignore it and OPEN the other way, which is why the README requires a HEDGING account."""
    desk = Desk(tmp_path, margin_mode=margin_mode)
    pos = desk.position(ticket=650_001, volume="0.02")
    desk.s.before_order_send = lambda s, req: s.positions.remove(pos)
    cl = cloid(f"race-{margin_mode}")
    desk.send(reduction(cl, volume="0.02", ticket=pos.ticket if margin_mode == "HEDGING" else None))
    desk.cycle()
    ack = desk.ack(cl)
    if margin_mode == "HEDGING":
        assert ack["status"] == "rejected" and ack["retcode"] == V.RC_POSITION_CLOSED and desk.s.positions == []
    else:
        assert ack["status"] == "filled" and [(p.side, p.volume, p.comment) for p in desk.s.positions] == [("SELL", D("0.02"), cl)]


def test_p0_4_reduction_without_a_lot_step_is_refused(tmp_path):
    desk = Desk(tmp_path)
    pos = desk.position()
    desk.s.symbols["XAUUSD"].volume_step = D("0")
    refused(desk, reduction(cloid("no-step"), ticket=pos.ticket), "SYMBOL_UNAVAILABLE")


def test_p1_2_reconcile_is_round_robin_so_no_marker_starves(tmp_path):
    desk = Desk(tmp_path, armed=True)
    stuck = []
    for i in range(10):                                                # 10 sends the venue never shows, sorted first
        stuck.append(desk.send(opening(c24("apxK", i))))
        desk.s.send_retcode = V.RC_TIMEOUT
        desk.cycle()
    late = desk.send(opening(c24("zzzL")))
    desk.s.send_retcode = V.RC_TIMEOUT
    desk.cycle()
    assert desk.t.lookup(late)["status"] == "unknown"
    desk.s.deals.append(V.SimDeal(660_001, 660_002, 660_003, "XAUUSD", "BUY", D("0.01"), D("2650.20"), late, 530001))
    for _ in range(3):
        desk.cycle(5_000)
    assert desk.t.lookup(late)["status"] == "filled" and phase(desk, late) == "FINAL"
    assert all(desk.t.lookup(c)["status"] == "unknown" for c in stuck)
    assert sorted(p.name for p in (desk.bridge / "journal" / "pending").iterdir()) == sorted(f"{c}.json" for c in stuck)


def test_p1_2_markers_older_than_seven_days_are_retired(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = desk.send(opening(cloid("ancient")))
    desk.s.send_retcode = V.RC_TIMEOUT
    desk.cycle()
    assert (desk.bridge / "journal" / "pending" / f"{cl}.json").exists()
    desk.cycle(V.RECONCILE_MAX_AGE_MS + 10_000)
    assert phase(desk, cl) == "ABANDONED" and not (desk.bridge / "journal" / "pending" / f"{cl}.json").exists()
    assert desk.t.lookup(cl)["status"] == "unknown"                    # its last ack stands: never turned into a refusal


def test_p1_2_reconciled_ack_keeps_cloid_and_reduce_only(tmp_path):
    desk = Desk(tmp_path)
    pos = desk.position()
    cl = desk.send(reduction(cloid("recon-close"), ticket=pos.ticket))
    desk.s.send_retcode = V.RC_TIMEOUT
    desk.cycle()
    desk.s.deals.append(V.SimDeal(661_001, 661_002, pos.ticket, "XAUUSD", "SELL", D("0.01"), D("2650.00"), cl, 530001))
    desk.cycle(5_000)
    ack = desk.ack(cl)
    assert (ack["status"], ack["cloid"], ack["reduce_only"], ack["idempotent"]) == ("filled", cl, True, True)
    doc = json.loads((desk.bridge / "journal" / f"{cl}.json").read_text(encoding="ascii"))
    assert (doc["phase"], doc["cloid"], doc["reduce_only"]) == ("FINAL", cl, True)


def test_p1_2_step4_resting_order_is_reconciled_to_its_fill(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("resting")
    desk.s.working_orders.append(V.SimOrder(662_001, "XAUUSD", cl, 530001, "PLACED", "BUY", D("0.01"), D("0.01")))
    desk.signed(cl)
    desk.cycle()
    assert desk.t.lookup(cl)["status"] == "placed" and phase(desk, cl) == "RECONCILE"
    desk.s.working_orders.clear()                                      # it fills
    desk.s.history_orders.append(V.SimOrder(662_001, "XAUUSD", cl, 530001, "FILLED", "BUY", D("0.01"), D("0")))
    desk.s.deals.append(V.SimDeal(662_002, 662_001, 662_001, "XAUUSD", "BUY", D("0.01"), D("2650.20"), cl, 530001))
    desk.cycle(5_000)
    assert desk.t.lookup(cl)["status"] == "filled" and phase(desk, cl) == "FINAL" and desk.s.sent_requests == []


def test_p1_2_sending_marker_is_retired_when_a_final_ack_already_landed(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("landed")
    V._write_journal(desk.bridge, desk.s, cl, "SENDING", desk.s.now_ms, cl, False)   # the ack landed, then a crash
    ack = V._new_ack(cl)
    ack.update(status="rejected", reason="ORDER_SEND_REJECTED", retcode=10019, cloid=cl, reduce_only=False)
    (desk.bridge / "outbox" / f"{cl}.json").write_text(json.dumps(V.ack_document(ack, desk.s)), encoding="ascii")
    desk.cycle(5_000)
    assert phase(desk, cl) == "FINAL" and not (desk.bridge / "journal" / "pending" / f"{cl}.json").exists()
    assert desk.t.lookup(cl)["status"] == "rejected"


def test_p1_3_done_without_a_deal_ticket_is_completed_from_the_order(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = desk.send(opening(cloid("ecn-done")))
    desk.s.done_without_deal = True                                    # DONE, deal 0, price 0
    desk.cycle()
    ack = desk.ack(cl)
    assert ack["status"] == "filled" and ack["deal"] is not None and ack["price"] == "2650.20" and phase(desk, cl) == "FINAL"
    late = desk.send(opening(cloid("ecn-late")))
    desk.s.done_without_deal = desk.s.deal_sync_lag = True             # ... and the deal is not in history yet
    desk.cycle()
    ack = desk.ack(late)
    assert ack["status"] == "filled" and ack["deal"] is None and ack["price"] is None and phase(desk, late) == "RECONCILE"
    desk.s.deal_sync_lag = False
    desk.s.sync_deals()
    desk.cycle(5_000)
    ack = desk.ack(late)
    assert ack["deal"] is not None and ack["price"] == "2650.20" and ack["volume_filled"] == "0.01" and phase(desk, late) == "FINAL"


def test_p1_3_locked_answer_is_ambiguous_never_a_refusal(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = desk.send(opening(cloid("locked")))
    desk.s.send_retcode = V.RC_LOCKED
    desk.cycle()
    rec = desk.t.lookup(cl)
    assert rec["status"] == "unknown" and rec["retcode"] == V.RC_LOCKED and not venue_record_dead(rec)


def test_p1_3_price_of_an_unselectable_symbol_is_not_rounded_away(tmp_path):
    desk = Desk(tmp_path, armed=True)
    cl = cloid("xag-price")
    desk.s.history_orders.append(V.SimOrder(663_001, "XAGUSD", cl, 530001, "FILLED", "BUY", D("0.01"), D("0")))
    desk.s.deals.append(V.SimDeal(663_002, 663_001, 663_001, "XAGUSD", "BUY", D("0.01"), D("30.125"), cl, 530001))
    desk.signed(cl)
    desk.cycle()
    ack = desk.ack(cl)
    assert (ack["price"], ack["symbol"], ack["reason"]) == ("30.125", "XAGUSD", "ALREADY_EXECUTED")


def test_p1_4_commission_and_charge_deals_count_toward_the_day_loss(tmp_path):
    desk = Desk(tmp_path, armed=True)
    desk.s.charges_today = D("-100")
    refused(desk, desk.signed(cloid("charges")), "DAILY_LOSS_LIMIT", signed=True)
    desk.s.charges_today, desk.s.realized_today = D("-60"), D("-39.99")
    assert desk.run(opening(cloid("charges-ok")))["status"] == "filled"


def test_p2_1_every_reviewed_single_line_mutation_is_in_the_suite():
    assert len(P2_1_SINGLE_LINE) >= 11
    src = EA.read_text(encoding="ascii")
    for label, old, new, check in P2_1_SINGLE_LINE:
        rep = V.verify_mql5_ea_source(src.replace(old, new, 1))
        assert check in rep["failed"], label


def test_p2_2_volume_with_hidden_decimals_is_off_step_and_tick_size_is_exact(tmp_path):
    desk = Desk(tmp_path, armed=True)
    refused(desk, desk.signed(cloid("hidden-dec"), volume="0.0100000001"), "VOLUME_OFF_STEP", signed=True)
    assert (V._step_digits(D("0.01")), V._step_digits(D("1")), V._step_digits(D("0.001"))) == (2, 0, 3)
    assert desk.t.heartbeat()["symbol_specs"]["XAUUSD"]["tick_size"] == D("0.01")
