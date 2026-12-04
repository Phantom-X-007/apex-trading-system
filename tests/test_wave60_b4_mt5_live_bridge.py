"""Wave 60 PR-B4: the MT5 live bridge server (apex/live/mt5_live_bridge_server.py) between the REAL Mt5BridgeTransport and the EA.

Offline only. The terminal is the EA simulator (apex/live/mt5_ea_verifier.simulate_ea_cycle, the shipped EA's state machine step for
step), the bridge a tmp_path folder, and the transport the real one, plugged in through Mt5BridgeHttpAdapter.transport_kwargs(). The
HTTP tests bind 127.0.0.1 only. The HMAC secret is a throwaway value derived below; no secret file is read."""
from __future__ import annotations

import hashlib
import json
import os
import pickle
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from apex.live import deribit_mt5_pred_transports as T
from apex.live import mt5_ea_verifier as V
from apex.live import mt5_live_bridge_server as B

NOW = 1_800_000_000_000
HMAC_VALUE = hashlib.sha256(b"wave60-b4-throwaway-bridge-hmac").hexdigest()     # 64 chars, test only
OTHER_VALUE = hashlib.sha256(b"wave60-b4-some-other-hmac").hexdigest()
ARMED = {B.HMAC_SECRET_ENV: HMAC_VALUE, B.ARMED_ENV: "1", "APEX_MT5_BRIDGE_ARMED": "1"}
DISARMED = {B.HMAC_SECRET_ENV: HMAC_VALUE}


def cloid(tag: str) -> str:
    return "apx" + hashlib.sha256(tag.encode("utf-8")).hexdigest()[:21]


def opening(cl: str, **kw: Any) -> Dict[str, Any]:
    p = {"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": "BUY", "volume": D("0.01"), "sl": D("2640"), "tp": None, "cloid": cl,
         "reduce_only": False, "magic": 7}
    p.update(kw)
    return p


def reduction(cl: str, ticket: int, *, side: str = "SELL", volume: str = "0.01") -> Dict[str, Any]:
    return {"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": side, "volume": D(volume), "cloid": cl, "reduce_only": True,
            "position_ticket": ticket, "magic": 7}


class Desk:
    """EA folder + simulated terminal + bridge server + adapter + the real transport, all on one PC clock (s.now_ms)."""

    def __init__(self, tmp_path: Path, *, env: Optional[Dict[str, str]] = None, trade_mode: str = "REAL", ea_armed: bool = True,
                 allow_io: bool = True, server_kw: Optional[Dict[str, Any]] = None, transport_kw: Optional[Dict[str, Any]] = None):
        self.bridge = tmp_path / "bridge"
        self.env = dict(ARMED if env is None else env)
        self.s = V.Mt5SimState(now_ms=NOW, trade_mode=trade_mode)
        self.s.inputs.live_armed = ea_armed
        V.simulate_ea_cycle(self.bridge, self.s)                       # OnInit: the first heartbeat
        self.server = B.Mt5LiveBridgeServer(self.bridge, allow_io=allow_io, env=self.env, clock_ms=self.clock, **(server_kw or {}))
        self.adapter = B.Mt5BridgeHttpAdapter(server=self.server, env=self.env, clock_ms=self.clock)
        kw = {"require_real_account": trade_mode == "REAL", "require_demo_account": trade_mode == "DEMO"}
        kw.update(transport_kw or {})
        self.t = T.Mt5BridgeTransport(bridge_dir=self.bridge, allow_network=True, env=self.env, clock_ms=self.clock,
                                      **self.adapter.transport_kwargs(), **kw)

    def clock(self) -> int:
        return self.s.now_ms

    def cycle(self, dt_ms: int = 500) -> Dict[str, Any]:
        self.s.now_ms += dt_ms
        return V.simulate_ea_cycle(self.bridge, self.s)

    def cmd(self, payload: Dict[str, Any]) -> bytes:
        """The exact bytes the transport hands ipc_send."""
        c = T.build_mt5_command(payload, now_ms=self.s.now_ms)
        return T.dumps_exact(c).encode("utf-8")

    def position(self, ticket: int = 900_500, side: str = "BUY", volume: str = "0.05") -> V.SimPosition:
        p = V.SimPosition(ticket, "XAUUSD", side, D(volume), D("2650.00"), "manual", 1)
        self.s.positions.append(p)
        return p


def _reason(exc_info: Any) -> str:
    return exc_info.value.reason


def edit_heartbeat(desk: "Desk", **fields: Any) -> None:
    """Rewrite the EA heartbeat with extra fields, stamped "now" on the PC clock like the EA does."""
    hb = desk.bridge / "heartbeat.json"
    doc = json.loads(hb.read_text())
    doc.update(fields)
    hb.write_text(json.dumps(doc))
    os.utime(hb, ns=(desk.s.now_ms * 1_000_000, desk.s.now_ms * 1_000_000))


# ===================================================================================================== module flags and secret
def test_module_flags_and_schema():
    assert B.LIVE_ORDER_CAPABLE is False and B.STRICT_MAINNET_ONLY is True
    assert B.MT5_BRIDGE_SCHEMA == "apex.mt5_live_bridge.v1" and B.EA_COMMAND_SCHEMA == T.MT5_BRIDGE_SCHEMA
    assert B.MAX_HEARTBEAT_AGE_MS == 5_000 and B.MAX_REQUEST_AGE_MS == 5_000 and B.LOOPBACK_HOST == "127.0.0.1"


@pytest.mark.parametrize("env,reason", [({}, "HMAC_SECRET_MISSING"), ({B.HMAC_SECRET_ENV: ""}, "HMAC_SECRET_MISSING"),
                                        ({B.HMAC_SECRET_ENV: "x" * 31}, "HMAC_SECRET_TOO_SHORT"),
                                        ({B.HMAC_SECRET_ENV: "x" * 40 + "\n"}, "HMAC_SECRET_INVALID")])
def test_secret_refused_when_missing_short_or_dirty(tmp_path, env, reason):
    with pytest.raises(B.BridgeConfigError) as e:
        B.Mt5LiveBridgeServer(tmp_path, env=env)
    assert _reason(e) == reason and HMAC_VALUE not in str(e.value)
    with pytest.raises(B.BridgeConfigError):
        B.Mt5BridgeHttpAdapter(http_post=lambda raw: (200, b""), env=env)


def test_secret_never_in_repr_pickle_or_files(tmp_path):
    desk = Desk(tmp_path)
    for obj in (desk.server, desk.adapter, B.load_hmac_secret(DISARMED)):
        assert HMAC_VALUE not in repr(obj) and HMAC_VALUE not in str(obj)
        with pytest.raises(TypeError):
            pickle.dumps(obj)
    desk.t.send(opening(cloid("secret-scan")))
    desk.cycle()
    desk.adapter.heartbeat()
    written = b"".join(f.read_bytes() for f in desk.bridge.rglob("*") if f.is_file())
    assert written and HMAC_VALUE.encode() not in written


def test_policy_and_timing_conflicts_refused(tmp_path):
    with pytest.raises(B.BridgeConfigError) as e:
        B.Mt5LiveBridgeServer(tmp_path, env=DISARMED, require_real_account=True, shadow_demo_verification=True)
    assert _reason(e) == "ACCOUNT_POLICY_CONFLICT"
    with pytest.raises(B.BridgeConfigError):
        B.Mt5LiveBridgeServer(tmp_path, env=DISARMED, require_real_account=False)
    with pytest.raises(B.BridgeConfigError):
        B.Mt5LiveBridgeServer(tmp_path, env=DISARMED, max_heartbeat_age_ms=0)
    with pytest.raises(T.TransportInputError):
        B.Mt5LiveBridgeServer(tmp_path, env=DISARMED, allow_io=1)               # a non-bool is refused
    with pytest.raises(B.BridgeConfigError) as e:
        B.Mt5BridgeHttpAdapter(env=DISARMED)
    assert _reason(e) == "ONE_CHANNEL_REQUIRED"


# ===================================================================================================== HMAC request authentication
def _signed(desk: Desk, command: str = "heartbeat", body: Optional[Dict[str, Any]] = None, **kw: Any) -> bytes:
    return desk.adapter.sign_request(command, body or {}, **kw)[1]


def _err(out: Tuple[int, bytes]) -> Tuple[int, str]:
    return out[0], json.loads(out[1])["error"]


def test_hmac_round_trip_and_tampered_signature_rejected(tmp_path):
    desk = Desk(tmp_path)
    status, body = desk.server.handle(_signed(desk))
    assert status == 200 and json.loads(json.loads(body)["payload"])["ok"] is True
    env = json.loads(_signed(desk))
    env["payload"] = env["payload"].replace('"heartbeat"', '"halt"', 1)            # change what was signed, keep the signature
    assert _err(desk.server.handle(json.dumps(env).encode())) == (401, "AUTH_SIGNATURE_INVALID")
    env = json.loads(_signed(desk))
    env["sig"] = ("0" if env["sig"][0] != "0" else "1") + env["sig"][1:]
    assert _err(desk.server.handle(json.dumps(env).encode())) == (401, "AUTH_SIGNATURE_INVALID")
    stranger = B.Mt5BridgeHttpAdapter(server=desk.server, env={B.HMAC_SECRET_ENV: OTHER_VALUE}, clock_ms=desk.clock)
    with pytest.raises(B.BridgeAuthError) as e:
        stranger.halt("not-mine")
    assert _reason(e) == "AUTH_SIGNATURE_INVALID" and not (desk.bridge / "GLOBAL_HALT").exists()
    for junk in (b"", b"{}", b"not json", b'{"schema":"apex.mt5_live_bridge.v1","payload":"{}","sig":"zz"}', b"x" * 70_000):
        assert desk.server.handle(junk)[0] == 401


def test_replayed_nonce_rejected(tmp_path):
    desk = Desk(tmp_path)
    raw = _signed(desk, "halt", {"reason": "first"})
    assert desk.server.handle(raw)[0] == 200
    (desk.bridge / "GLOBAL_HALT").unlink()
    assert _err(desk.server.handle(raw)) == (401, "AUTH_NONCE_REPLAY")
    assert not (desk.bridge / "GLOBAL_HALT").exists()                              # the replay changed nothing


@pytest.mark.parametrize("skew", [-5_001, 5_001, -60_000])
def test_stale_or_future_timestamp_rejected(tmp_path, skew):
    desk = Desk(tmp_path)
    raw = _signed(desk, ts_ms=NOW + skew)
    assert _err(desk.server.handle(raw)) == (401, "AUTH_REQUEST_STALE")
    assert desk.server.handle(_signed(desk, ts_ms=NOW - 5_000))[0] == 200         # the window edge is inside


def test_response_authentication_checked_by_adapter(tmp_path):
    desk = Desk(tmp_path)

    def tamper(raw: bytes) -> Tuple[int, bytes]:
        status, body = desk.server.handle(raw)
        env = json.loads(body)
        env["payload"] = env["payload"].replace('"ok":true', '"ok":false', 1)
        return status, json.dumps(env).encode()

    def wrong_nonce(raw: bytes) -> Tuple[int, bytes]:
        other = desk.adapter.sign_request("heartbeat", {})[1]
        return desk.server.handle(other)

    def stale(raw: bytes) -> Tuple[int, bytes]:
        out = desk.server.handle(raw)
        desk.s.now_ms += 6_000
        return out

    for post, reason in ((tamper, "AUTH_SIGNATURE_INVALID"), (wrong_nonce, "AUTH_RESPONSE_NOT_FOR_REQUEST"),
                         (stale, "AUTH_RESPONSE_STALE")):
        a = B.Mt5BridgeHttpAdapter(http_post=post, env=DISARMED, clock_ms=desk.clock)
        with pytest.raises(B.BridgeAuthError) as e:
            a.heartbeat()
        assert _reason(e) == reason
    boom = B.Mt5BridgeHttpAdapter(http_post=lambda raw: (_ for _ in ()).throw(ConnectionError("C:/secret/path")), env=DISARMED)
    with pytest.raises(B.BridgeUnavailable) as e:
        boom.heartbeat()
    assert _reason(e) == "BRIDGE_POST_RAISED_ConnectionError"


def test_malformed_body_keys_refused(tmp_path):
    desk = Desk(tmp_path)
    assert _err(desk.server.handle(_signed(desk, "halt", {"reason": "x", "extra": 1}))) == (400, "BODY_KEYS_INVALID")
    with pytest.raises(B.BridgeRequestError):
        desk.adapter.sign_request("rm_rf", {})


# ===================================================================================================== end to end through the transport
def test_end_to_end_transport_adapter_server_ea(tmp_path):
    desk = Desk(tmp_path)
    cl = cloid("e2e-open")
    ack = desk.t.send(opening(cl))
    assert ack == {"accepted": True, "status": "queued", "cloid": cl, "comment": T.mt5_comment(cl)}
    queued = desk.t.lookup(cl)
    assert queued["status"] == "queued" and queued["filled_amount"] == 0
    inbox = desk.bridge / "inbox" / f"{T.mt5_comment(cl)}.json"
    assert inbox.read_bytes() == desk.cmd(opening(cl))
    wal = json.loads((desk.bridge / "bridge_wal" / f"{T.mt5_comment(cl)}.json").read_text())
    assert wal["phase"] == "QUEUED" and wal["cloid"] == cl
    desk.cycle()
    rec = desk.t.lookup(cl)
    assert rec["status"] == "filled" and rec["filled_amount"] == D("0.01") and rec["retcode"] == 10009
    assert len(desk.s.sent_requests) == 1 and desk.s.positions[0].comment == T.mt5_comment(cl)


def test_inbox_bytes_identical_to_transport_file_mode(tmp_path):
    """The server writes exactly what Mt5BridgeTransport's own file mode would: same name, same bytes, same digest."""
    desk = Desk(tmp_path / "a")
    cl = cloid("bytes")
    desk.t.send(opening(cl))
    via_bridge = (desk.bridge / "inbox" / f"{T.mt5_comment(cl)}.json").read_bytes()
    plain_dir = tmp_path / "b" / "bridge"
    s2 = V.Mt5SimState(now_ms=NOW)
    V.simulate_ea_cycle(plain_dir, s2)
    direct = T.Mt5BridgeTransport(bridge_dir=plain_dir, allow_network=True, env=dict(ARMED), clock_ms=lambda: NOW)
    assert direct.send(opening(cl))["accepted"] is True
    assert via_bridge == (plain_dir / "inbox" / f"{T.mt5_comment(cl)}.json").read_bytes()
    assert V.verify_and_parse(via_bridge, T.mt5_comment(cl))[0] == ""             # the EA's own integrity check passes


def test_tampered_or_handmade_command_refused(tmp_path):
    desk = Desk(tmp_path)
    good = json.loads(desk.cmd(opening(cloid("tamper"))))
    bad = dict(good, volume="0.02")                                                # digest no longer matches
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter("send", {"command": bad})
    assert _reason(e) == "COMMAND_DIGEST_MISMATCH"
    reordered = {k: good[k] for k in reversed(list(good))}
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter("send", {"command": reordered})
    assert _reason(e) == "COMMAND_SHAPE_INVALID"
    no_sl = dict(good, sl=None)
    body = {k: v for k, v in no_sl.items() if k != "digest"}
    no_sl["digest"] = hashlib.sha256(T.dumps_exact(body).encode()).hexdigest()    # correctly digested, still no stop loss
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter("send", {"command": no_sl})
    assert _reason(e) == "OPENING_NEEDS_STOP_LOSS"
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("pretty"))).replace(b",", b", "))
    assert _reason(e) == "COMMAND_NOT_CANONICAL"
    assert not list((desk.bridge / "inbox").glob("*.json"))


# ===================================================================================================== deadman heartbeat
def test_stale_heartbeat_blocks_openings_but_never_reductions_flatten_cancel_lookup(tmp_path):
    desk = Desk(tmp_path)
    pos = desk.position(900_500, "BUY", "0.05")
    queued_open = cloid("queued-before-stale")
    desk.t.send(opening(queued_open))
    desk.s.now_ms += 6_000                                                         # the EA stopped writing heartbeats
    with pytest.raises(B.BridgeHeartbeatStale) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("stale-open"))))
    assert _reason(e) == "BRIDGE_HEARTBEAT_STALE"
    assert desk.t.send(opening(cloid("stale-open-2")))["status"] == "BRIDGE_HEARTBEAT_STALE"      # the transport's own deadman agrees
    red = cloid("stale-reduce")
    assert desk.t.send(reduction(red, pos.ticket, volume="0.02"))["accepted"] is True               # REDUCE still goes
    assert desk.adapter.cancel(T.mt5_comment(queued_open))["status"] == "cancel_requested"         # cancel still goes
    assert desk.t.lookup(queued_open)["status"] == "cancel_requested"                              # lookup still goes (non-terminal)
    flat = desk.adapter.close_all_flatten("stale1", [{"position_ticket": pos.ticket, "symbol": "XAUUSD", "side": "BUY",
                                                       "volume": "0.03"}])                           # FLATTEN still goes
    assert flat["halt"] is True and [r["status"] for r in flat["results"]] == ["queued"]
    assert (desk.bridge / "GLOBAL_HALT").exists() and (desk.bridge / "FLATTEN").exists()
    desk.cycle()                                                                   # the EA comes back: reductions first, no opening
    assert desk.t.lookup(red)["status"] == "filled" and desk.t.lookup(flat["results"][0]["cloid"])["status"] == "filled"
    assert desk.s.positions == [] and desk.t.lookup(queued_open)["status"] == "cancel_requested"
    assert all(r["position"] == pos.ticket for r in desk.s.sent_requests)          # nothing but the two closes reached OrderSend


def test_missing_and_future_heartbeat_fail_closed(tmp_path):
    desk = Desk(tmp_path)
    (desk.bridge / "heartbeat.json").unlink()
    with pytest.raises(B.BridgeHeartbeatStale) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("no-hb"))))
    assert _reason(e) == "BRIDGE_HEARTBEAT_MISSING"
    desk.cycle(0)
    future = (NOW + 5_000) * 1_000_000
    os.utime(desk.bridge / "heartbeat.json", ns=(future, future))
    with pytest.raises(B.BridgeHeartbeatStale) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("future-hb"))))
    assert _reason(e) == "BRIDGE_HEARTBEAT_CLOCK"
    hb = desk.adapter.heartbeat()
    assert hb["gate"] == "BRIDGE_HEARTBEAT_CLOCK" and hb["heartbeat"]["trade_mode"] == "REAL"


# ===================================================================================================== account mode
def test_contest_account_refused_unconditionally(tmp_path):
    for i, kw in enumerate(({}, {"require_real_account": False, "shadow_demo_verification": True})):
        desk = Desk(tmp_path / str(i), trade_mode="CONTEST", server_kw=kw, transport_kw={"require_real_account": False})
        with pytest.raises(B.BridgeRefused) as e:
            desk.adapter.ipc_send(desk.cmd(opening(cloid(f"contest{i}"))))
        assert _reason(e) == "MT5_CONTEST_ACCOUNT_REFUSED"
        assert not list((desk.bridge / "inbox").glob("*.json"))
    desk.position(900_700)
    assert desk.t.send(reduction(cloid("contest-close"), 900_700))["accepted"] is True               # closing risk still goes


def test_account_mode_alias_conflict_refused(tmp_path):
    desk = Desk(tmp_path)
    edit_heartbeat(desk, account_mode="DEMO")
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("alias"))))
    assert _reason(e) == "MT5_ACCOUNT_MODE_CONFLICT"


def test_demo_vs_real_enforcement(tmp_path):
    real_only = Desk(tmp_path / "r", trade_mode="DEMO", transport_kw={"require_demo_account": False, "require_real_account": False})
    with pytest.raises(B.BridgeRefused) as e:
        real_only.adapter.ipc_send(real_only.cmd(opening(cloid("demo-under-real"))))
    assert _reason(e) == "MT5_REAL_ACCOUNT_REQUIRED"
    shadow = Desk(tmp_path / "s", trade_mode="DEMO", server_kw={"require_real_account": False, "shadow_demo_verification": True})
    cl = cloid("shadow-demo")
    assert shadow.t.send(opening(cl))["accepted"] is True
    shadow.cycle()
    assert shadow.t.lookup(cl)["status"] == "filled"
    shadow_on_real = Desk(tmp_path / "x", trade_mode="REAL", server_kw={"require_real_account": False,
                                                                       "shadow_demo_verification": True})
    with pytest.raises(B.BridgeRefused) as e:
        shadow_on_real.adapter.ipc_send(shadow_on_real.cmd(opening(cloid("real-under-shadow"))))
    assert _reason(e) == "MT5_SHADOW_DEMO_ONLY"


# ===================================================================================================== SL / TP sanity
@pytest.mark.parametrize("kw,reason", [
    ({"side": "BUY", "sl": D("2650.00")}, "STOP_LOSS_WRONG_SIDE"),               # BUY sl must be < bid 2650.00
    ({"side": "BUY", "sl": D("2655.00")}, "STOP_LOSS_WRONG_SIDE"),
    ({"side": "SELL", "sl": D("2650.20")}, "STOP_LOSS_WRONG_SIDE"),              # SELL sl must be > ask 2650.20
    ({"side": "SELL", "sl": D("2649.00")}, "STOP_LOSS_WRONG_SIDE"),
    ({"side": "BUY", "sl": D("2640"), "tp": D("2650.20")}, "TAKE_PROFIT_WRONG_SIDE"),
    ({"side": "SELL", "sl": D("2660"), "tp": D("2650.00")}, "TAKE_PROFIT_WRONG_SIDE"),
])
def test_server_side_sl_tp_reverification(tmp_path, kw, reason):
    desk = Desk(tmp_path)
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid(f"sl-{reason}-{kw}"), **kw)))
    assert _reason(e) == reason
    assert not list((desk.bridge / "inbox").glob("*.json"))


def test_protective_sl_accepted_both_sides(tmp_path):
    desk = Desk(tmp_path)
    assert desk.adapter.ipc_send(desk.cmd(opening(cloid("ok-buy"), side="BUY", sl=D("2649.99"), tp=D("2650.21"))))["accepted"]
    assert desk.adapter.ipc_send(desk.cmd(opening(cloid("ok-sell"), side="SELL", sl=D("2650.21"), tp=D("2649.99"))))["accepted"]


# ===================================================================================================== idempotency
def test_duplicate_cloid_lookup_first(tmp_path):
    desk = Desk(tmp_path)
    cl = cloid("dup")
    assert desk.t.send(opening(cl))["accepted"] is True
    with pytest.raises(T.TransportError) as e:
        desk.t.send(opening(cl))                                                   # the transport reports it unknown: lookup first
    assert _reason(e) == "IPC_SEND_RAISED_BridgeDuplicateCloid"
    desk.cycle()
    desk.s.now_ms += 1_000
    with pytest.raises(B.BridgeDuplicateCloid):
        desk.adapter.ipc_send(desk.cmd(opening(cl)))                               # already acked in outbox: never again
    assert len(desk.s.sent_requests) == 1
    assert len(list((desk.bridge / "inbox").glob("*.json"))) == 0


def test_duplicate_by_open_position_comment_and_wal(tmp_path):
    desk = Desk(tmp_path)
    cl = cloid("in-positions")
    edit_heartbeat(desk, positions=[{"ticket": 1, "comment": T.mt5_comment(cl)}])
    with pytest.raises(B.BridgeDuplicateCloid):
        desk.adapter.ipc_send(desk.cmd(opening(cl)))
    cl2 = cloid("wal-only")
    wal = desk.bridge / "bridge_wal" / f"{T.mt5_comment(cl2)}.json"
    wal.parent.mkdir(parents=True, exist_ok=True)
    wal.write_text(json.dumps({"phase": "INTENT"}))                                # a write that died after the WAL entry
    assert desk.t.lookup(cl2)["status"] == "in_flight"
    with pytest.raises(B.BridgeDuplicateCloid):
        desk.adapter.ipc_send(desk.cmd(opening(cl2)))
    wal.write_text(json.dumps({"phase": "WRITE_FAILED"}))                          # definitely never visible to the EA
    assert desk.t.lookup(cl2) is None
    assert desk.adapter.ipc_send(desk.cmd(opening(cl2)))["accepted"] is True


def test_repeated_flatten_never_doubles_a_close(tmp_path):
    desk = Desk(tmp_path)
    pos = desk.position(900_800, "SELL", "0.04")
    leg = [{"position_ticket": pos.ticket, "symbol": "XAUUSD", "side": "SELL", "volume": "0.04"}]
    first = desk.adapter.close_all_flatten("f1", leg)
    second = desk.adapter.close_all_flatten("f1", leg)
    assert first["results"][0]["status"] == "queued" and second["results"][0]["status"] == "duplicate"
    assert second["already_halted"] is True
    desk.cycle()
    assert desk.s.positions == [] and len(desk.s.sent_requests) == 1 and desk.s.sent_requests[0]["type"] == "BUY"
    bad = desk.adapter.close_all_flatten("f2", [{"position_ticket": 1, "symbol": "XAUUSD", "side": "LONG", "volume": "1"}])
    assert bad["results"][0]["status"] == "refused" and bad["results"][0]["reason"] == "FLATTEN_POSITION_SIDE_INVALID"


# ===================================================================================================== arming, I/O gate, HALT
def test_disarmed_by_default_reductions_still_go(tmp_path):
    desk = Desk(tmp_path, env=dict(DISARMED, APEX_MT5_BRIDGE_ARMED="1"))
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("disarmed"))))
    assert _reason(e) == "BRIDGE_DISARMED"
    desk.position(900_900)
    assert desk.t.send(reduction(cloid("disarmed-close"), 900_900))["accepted"] is True
    assert desk.adapter.halt("drill")["halt"] is True


def test_io_not_allowed_blocks_everything(tmp_path):
    desk = Desk(tmp_path, allow_io=False)
    for call in (lambda: desk.adapter.heartbeat(), lambda: desk.adapter.halt("x"),
                 lambda: desk.adapter.ipc_send(desk.cmd(opening(cloid("io"))))):
        with pytest.raises(B.BridgeRefused) as e:
            call()
        assert _reason(e) == "BRIDGE_IO_NOT_ALLOWED"
    assert not (desk.bridge / "GLOBAL_HALT").exists()


@pytest.mark.parametrize("name", ["GLOBAL_HALT", "GLOBAL_HALT.txt", "FLATTEN"])
def test_halt_files_block_openings_only(tmp_path, name):
    desk = Desk(tmp_path)
    (desk.bridge / name).write_text("halt")
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("halted"))))
    assert _reason(e) == "BRIDGE_HALTED"
    desk.position(901_000)
    assert desk.t.send(reduction(cloid("halted-close"), 901_000))["accepted"] is True


def test_reduction_is_never_cancellable(tmp_path):
    desk = Desk(tmp_path)
    desk.position(901_100)
    red = cloid("no-cancel")
    desk.t.send(reduction(red, 901_100))
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.cancel(T.mt5_comment(red))
    assert _reason(e) == "REDUCTION_NOT_CANCELLABLE"
    assert desk.adapter.cancel(T.mt5_comment(cloid("never-sent")))["status"] == "not_queued"


def test_expired_opening_refused(tmp_path):
    desk = Desk(tmp_path)
    raw = desk.cmd(opening(cloid("late")))
    desk.s.now_ms += 10_000
    desk.cycle(0)                                                                  # heartbeat fresh, command TTL gone
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(raw)
    assert _reason(e) == "COMMAND_EXPIRED"


# ===================================================================================================== symlinks / junctions
def _make_dir_link(target: Path, link: Path) -> bool:
    try:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, ImportError, AttributeError):
        return False


@pytest.mark.parametrize("sub", ["inbox", "bridge_wal", "outbox"])
def test_symlink_attack_refused(tmp_path, sub):
    desk = Desk(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    link = desk.bridge / sub
    if link.exists():
        for f in link.iterdir():
            f.unlink()
        link.rmdir()
    if not _make_dir_link(elsewhere, link):
        pytest.skip("this host cannot create a junction or symlink")
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid(f"link-{sub}"))))
    assert _reason(e) == "SYMLINK_REFUSED"
    with pytest.raises(B.BridgeRefused):
        desk.adapter.ipc_lookup(T.mt5_comment(cloid("anything")))
    assert list(elsewhere.iterdir()) == []                                          # nothing written through the link


def test_symlinked_heartbeat_file_refused(tmp_path, monkeypatch):
    desk = Desk(tmp_path)
    real = T._is_link
    monkeypatch.setattr(T, "_is_link", lambda p: p.name == "heartbeat.json" or real(p))
    with pytest.raises(B.BridgeRefused) as e:
        desk.adapter.ipc_send(desk.cmd(opening(cloid("hb-link"))))
    assert _reason(e) == "SYMLINK_REFUSED"


# ===================================================================================================== loopback HTTP
@pytest.mark.parametrize("host", ["0.0.0.0", "::", "localhost", "192.168.1.5", "127.0.0.2", ""])
def test_non_loopback_bind_refused(tmp_path, host):
    server = B.Mt5LiveBridgeServer(tmp_path, env=DISARMED)
    with pytest.raises(B.BridgeConfigError) as e:
        B.Mt5LocalHttpBridgeServer(server, host=host)
    assert _reason(e) == "NON_LOOPBACK_BIND_REFUSED"
    with pytest.raises(B.BridgeConfigError):
        B.Mt5LocalHttpBridgeServer(server, port=70_000)


def test_http_bridge_end_to_end_with_heartbeat_mirror(tmp_path):
    """Two "processes": the EA host runs the server over 127.0.0.1; the APEX side has only a local folder for the mirrored heartbeat
    and talks HTTP through the adapter, which is plugged into the real transport."""
    desk = Desk(tmp_path)
    with B.Mt5LocalHttpBridgeServer(desk.server) as http_bridge:
        assert http_bridge._httpd.server_address[0] == "127.0.0.1"
        adapter = B.Mt5BridgeHttpAdapter(port=http_bridge.port, env=desk.env, clock_ms=desk.clock)
        local = tmp_path / "apex_side"
        local.mkdir()
        t = T.Mt5BridgeTransport(bridge_dir=local, allow_network=True, env=desk.env, clock_ms=desk.clock,
                                 **adapter.transport_kwargs())
        assert t.send(opening(cloid("http-no-mirror")))["status"] == "BRIDGE_HEARTBEAT_MISSING"
        desk.s.now_ms += 1_200
        assert adapter.mirror_heartbeat(local) == 1_200
        assert t.heartbeat_age_ms() == 1_200                                       # the transport's deadman sees the server's age
        cl = cloid("http-open")
        assert t.send(opening(cl))["accepted"] is True
        desk.cycle()
        rec = t.lookup(cl)
        assert rec["status"] == "filled" and rec["filled_amount"] == D("0.01")
        desk.s.now_ms += 6_000
        assert adapter.mirror_heartbeat(local) is None and not (local / "heartbeat.json").exists()
        assert t.send(opening(cloid("http-stale")))["status"] == "BRIDGE_HEARTBEAT_MISSING"
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", http_bridge.port, timeout=5)
        try:
            conn.request("GET", B.HTTP_PATH)
            assert conn.getresponse().status == 405
        finally:
            conn.close()
        for path, body, status in ((B.HTTP_PATH, b"garbage", 401), ("/other", b"x", 404)):
            conn = http.client.HTTPConnection("127.0.0.1", http_bridge.port, timeout=5)
            try:
                conn.request("POST", path, body=body)
                assert conn.getresponse().status == status
            finally:
                conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", http_bridge.port, timeout=5)
        try:
            conn.request("POST", B.HTTP_PATH, body=adapter.sign_request("heartbeat", {})[1], headers={"Origin": "http://evil"})
            assert conn.getresponse().status == 403
        finally:
            conn.close()


def test_lookup_states_match_transport_file_mode(tmp_path):
    """queued / in_flight / None read the same through the bridge as through the transport's own file mode."""
    desk = Desk(tmp_path)
    file_mode = T.Mt5BridgeTransport(bridge_dir=desk.bridge, allow_network=True, env=desk.env, clock_ms=desk.clock)
    cl = cloid("states")
    assert desk.t.lookup(cl) is None and file_mode.lookup(cl) is None
    desk.t.send(opening(cl))
    assert desk.t.lookup(cl)["status"] == file_mode.lookup(cl)["status"] == "queued"
    (desk.bridge / "inbox" / f"{T.mt5_comment(cl)}.json").unlink()                 # the EA took it, no ack yet
    assert desk.t.lookup(cl)["status"] == file_mode.lookup(cl)["status"] == "in_flight"
    results: List[str] = [desk.t.lookup(cl)["status"] for _ in range(3)]
    assert results == ["in_flight"] * 3


# ================================================================================================ Carbon P1 regressions

def test_p1_cancel_and_lookup_respect_ea_journal_and_keep_cancel_non_terminal(tmp_path):
    desk = Desk(tmp_path)
    cl = cloid("in-flight-ea")
    comment = T.mt5_comment(cl)
    desk.t.send(opening(cl))
    jdir = desk.bridge / "journal"
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / f"{comment}.json").write_text('{"phase":"SENDING"}', encoding="utf-8")
    assert desk.adapter.cancel(comment)["status"] == "in_flight"
    assert (desk.bridge / "inbox" / f"{comment}.json").exists()
    assert desk.t.lookup(cl)["status"] == "in_flight"
    cdir = desk.bridge / "cancelled"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / f"{comment}.json").write_text("{}", encoding="utf-8")
    assert desk.t.lookup(cl)["status"] == "in_flight"


def test_p1_netting_flatten_handles_suffix_and_long_symbols_without_cloid_invalid(tmp_path):
    from dataclasses import replace
    sym = "XAUUSD+LONG_SUFFIX_32_CHARS_1234"
    specs = {sym: replace(T.MT5_SYMBOL_SPECS["XAUUSD"], symbol=sym)}
    desk = Desk(tmp_path, server_kw={"hedging_account": False, "specs": specs})
    flat = desk.adapter.close_all_flatten("net1", [{"symbol": sym, "side": "BUY", "volume": "0.05"}])
    assert flat["results"][0]["accepted"] is True
    assert flat["results"][0]["status"] == "queued"
    flat2 = desk.adapter.close_all_flatten("net1", [{"symbol": sym, "side": "BUY", "volume": "0.05"}])
    assert flat2["results"][0]["status"] == "duplicate"


def test_p1_http_non_ascii_content_length_and_incomplete_body_rejected_cleanly(tmp_path):
    import socket
    desk = Desk(tmp_path)
    srv = B.Mt5LocalHttpBridgeServer(desk.server, port=0).start()
    try:
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as s:
            s.sendall(f"POST {B.HTTP_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: \xb2\r\n\r\n".encode("latin-1"))
            chunks = []
            while True:
                part = s.recv(4096)
                if not part:
                    break
                chunks.append(part)
            resp = b"".join(chunks)
        assert b"411" in resp and b"LENGTH_REQUIRED" in resp
    finally:
        srv.stop()


def test_p1_enqueue_oserror_before_target_cleans_wal_and_claim(tmp_path, monkeypatch):
    desk = Desk(tmp_path)
    cl = cloid("enospc-retry")
    comment = T.mt5_comment(cl)
    real_write = B.fsutil.write_durable
    calls = {"n": 0}

    def fail_target(path, data, **kw):
        if Path(path).parent.name == "inbox":
            calls["n"] += 1
            raise OSError("simulated ENOSPC")
        if calls["n"] >= 1 and Path(path).parent.name == "bridge_wal":
            raise OSError("simulated ENOSPC on WAL too")
        return real_write(path, data, **kw)

    monkeypatch.setattr(B.fsutil, "write_durable", fail_target)
    with pytest.raises(B.BridgeRefused) as exc:
        desk.adapter("send", {"command": T.build_mt5_command(opening(cl), now_ms=desk.clock(), specs=desk.server.specs)})
    assert exc.value.reason == "BRIDGE_WRITE_FAILED"
    assert not (desk.bridge / "inbox" / f"{comment}.claim").exists()
    assert not (desk.bridge / "bridge_wal" / f"{comment}.json").exists()
    monkeypatch.setattr(B.fsutil, "write_durable", real_write)
    desk.t.send(opening(cl))
    assert desk.t.lookup(cl)["status"] == "queued"
