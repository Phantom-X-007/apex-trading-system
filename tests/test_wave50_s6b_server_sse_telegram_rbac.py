"""Wave 50 Squad S6-B (Pure Lane B): /api/stream topic RBAC, Last-Event-ID wiring, bounded per-client backpressure, X-Apex-Latency-Ms
with a P95 ring on /api/health, and the owner-only, fail-closed Telegram emergency halt seam (POST /api/controls/telegram-halt).

Offline: no network beyond the test's own 127.0.0.1 server, no keys, no orders. The Telegram secrets below are fakes made for this file.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from apex import security_audit as SA
from apex.app import controls as C
from apex.app import data as D
from apex.app import server as S
from apex.app import stream as ST
from scripts import check_lane_guard as LG
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_stream import Clock, Fake, _poller

REPO = Path(__file__).resolve().parents[1]
LAT_RE = re.compile(r"^\d+\.\d{3}$")
NOW = 1_800_000_000
CHAT = 424242
FAKE_BOT_TOKEN = "123456789:AAfakefakefakefakefakefakefakefake1"
FAKE_SECRET = "relay-secret-for-tests-only-0001"
OWNER_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json"}
OWNER_ONLY_GETS = ("/api/audit", "/api/log", "/api/logs", "/api/latency", "/api/services", "/api/admin/control-plane")


def _env(**over):
    env = {"APEX_TELEGRAM_HALT_ENABLED": "1", "TELEGRAM_BOT_TOKEN": FAKE_BOT_TOKEN, "TELEGRAM_OWNER_CHAT_ID": str(CHAT),
           "TELEGRAM_WEBHOOK_SECRET": FAKE_SECRET}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def _upd(uid: int, text: str, *, chat=CHAT, date: int = NOW) -> dict:
    return {"update_id": uid, "message": {"message_id": uid, "date": date, "chat": {"id": chat, "type": "private"}, "text": text}}


def _tg(root_dir: Path, update, secret=FAKE_SECRET, **kw):
    kw.setdefault("env", _env())
    kw.setdefault("now_s", NOW)
    return C.telegram_halt(update, secret, root=root_dir, **kw)


def _paper(root_dir: Path) -> Path:
    return root_dir / "state" / "paper"


def _audit_lines() -> list:
    p = Path(C.AUDIT)
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


# ===================================================================================== 1. ?topics= allowlist (pure)
def test_stream_topics_allowlist_aliases_and_default_deny_per_role():
    asked = "alerts,fleet,waterfall,live"
    assert S.stream_topics(asked, "owner") == ("alerts", "fleet", "pnl")
    assert S.stream_topics(asked, "viewer") == ("alerts", "fleet", "pnl")
    assert S.stream_topics(asked, "licensed") == ()
    assert S.stream_topics("carry,pnl,alerts", "licensed") == ("carry",)
    assert S.stream_topics("carry,pnl", "unknown-role") == ("carry",)                       # an unknown role fails closed to licensed
    hostile = " ALERTS , Fleet,,fleet,<script>,../risk,live_launch_hub,bot_token,webhook_secret,signer_key," + "x" * 400
    for role in ("owner", "viewer"):
        assert S.stream_topics(hostile, role) == ("alerts", "fleet")
    assert S.stream_topics(["pnl", "risk,alerts"], "viewer") == ("pnl", "risk", "alerts")    # ?topics=a&topics=b,c
    assert S.stream_topics(None, "owner") == () and S.stream_topics([1, None, {}], "owner") == ()
    assert len(S.stream_topics(",".join(ST.TOPICS * 3), "owner")) <= S.SSE_TOPIC_MAX
    # default deny: the owner may have every stream.py topic; a team link a fixed list; a licensed link public funding only
    assert S.SSE_TOPICS_FOR["owner"] == frozenset(ST.TOPICS)
    assert S.SSE_TOPICS_FOR["licensed"] <= S.SSE_TOPICS_FOR["viewer"] <= S.SSE_TOPICS_FOR["owner"]
    for role in ("viewer", "licensed"):
        assert S.SSE_TOPICS_FOR[role].isdisjoint(S.SSE_OWNER_ONLY_TOPICS)
    assert {"live", "live_launch_hub", "bot_token", "webhook_secret"} <= S.SSE_OWNER_ONLY_TOPICS


# ===================================================================================== 2. bounded per-client queue (pure)
class _Sink:
    def __init__(self, fail: bool = False):
        self.buf, self.fail, self.flushes = bytearray(), fail, 0

    def write(self, b):
        if self.fail:
            raise ConnectionResetError("gone")
        self.buf += b
        return len(b)

    def flush(self):
        self.flushes += 1


def test_bounded_frames_drop_oldest_keep_newest_retry_and_replay_gap():
    before = S.sse_backpressure()["dropped_frames"]
    sink = _Sink()
    bf = S.BoundedFrames(sink, max_frames=4, max_bytes=1 << 20)
    bf.write(b"retry: 3000\n\n")
    bf.write(ST.sse("replay_gap", {"v": 1, "requested_after": 1, "oldest_available": 3}, 3))
    for i in range(1, 11):
        bf.write(ST.sse("tick", {"seq": i}, i))
    assert len(bf.q) == 4 and bf.dropped == 8                                # retry + gap + the 2 newest ticks
    assert S.sse_backpressure()["dropped_frames"] - before == 8
    bf.flush()
    out = sink.buf.decode()
    assert out.startswith("retry: 3000\n\nid: 3\nevent: replay_gap\n")
    assert out.index(": backpressure: 8 older frame(s) dropped\n\n") < out.index("id: 9\n")
    assert [int(x) for x in re.findall(r"^id: (\d+)\nevent: tick", out, re.M)] == [9, 10]
    assert bf.size == 0 and not bf.q and sink.flushes == 1

    # the byte bound: frames of ~100 bytes under a 250-byte bound keep the newest two, in order
    sink2 = _Sink()
    bf2 = S.BoundedFrames(sink2, max_frames=100, max_bytes=250)
    frames = [ST.sse("tick", {"pad": "p" * 60, "seq": i}, i) for i in range(1, 8)]
    for f in frames:
        bf2.write(f)
        assert bf2.size <= 250 + len(f)
    bf2.flush()
    assert re.findall(r"^id: (\d+)", sink2.buf.decode(), re.M) == ["6", "7"]

    # a single frame past the bound is still delivered: the newest frame is never dropped
    big = ST.sse("tick", {"pad": "z" * 5000}, 99)
    bf3 = S.BoundedFrames(_Sink(), max_frames=2, max_bytes=64)
    bf3.write(ST.sse("tick", {"seq": 98}, 98))
    bf3.write(big)
    assert [b for b, _ in bf3.q] == [big]


def test_bounded_frames_memory_stays_bounded_for_a_stalled_reader():
    bf = S.BoundedFrames(_Sink(fail=True), max_frames=16, max_bytes=4096)
    biggest = 0
    for i in range(5000):                                                    # a reader that never drains: nothing is ever flushed
        f = ST.sse("tick", {"seq": i, "pad": "q" * (i % 50)}, i)
        bf.write(f)
        biggest = max(biggest, len(f))
        assert len(bf.q) <= 16 and bf.size <= 4096 + biggest
    bf.close()                                                               # the vanished client: no exception, queue released
    assert not bf.q


# ===================================================================================== 3. latency ring (pure + HTTP)
def test_latency_ring_nearest_rank_percentiles_and_bounded_window():
    ring = S.LatencyRing(size=100)
    assert ring.summary() == {"window": 100, "samples": 0, "total": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    for v in range(1, 201):
        ring.record(float(v))
    for bad in (float("nan"), float("inf"), -1.0, True, "5", None):
        ring.record(bad)
    s = ring.summary()
    assert s == {"window": 100, "samples": 100, "total": 200, "p50_ms": 150.0, "p95_ms": 195.0, "max_ms": 200.0}


def test_every_answer_carries_exact_latency_ms_and_health_exposes_p95_without_secrets(server, phones):
    R, v, vtok = phones
    for path, hdrs, want in (("/api/ping", {}, 200), ("/api/testnet", {}, 401), ("/api/testnet", {"X-APEX-Token": TOKEN}, 200),
                             ("/api/audit", {"X-APEX-Token": vtok}, 403)):
        code, _, h = _req(server, path, headers=hdrs)
        assert code == want and LAT_RE.fullmatch(h.get("X-Apex-Latency-Ms") or ""), (path, h.get("X-Apex-Latency-Ms"))
    for tok in (TOKEN, vtok):
        code, out, _ = _req(server, "/api/health", headers={"X-APEX-Token": tok})
        assert code == 200
        body = json.loads(out)
        lat, bp = body["server_latency"], body["sse_backpressure"]
        assert set(lat) == {"window", "samples", "total", "p50_ms", "p95_ms", "max_ms"}
        assert lat["samples"] >= 4 and lat["p95_ms"] >= lat["p50_ms"] >= 0 and lat["window"] == S.LATENCY_RING_SIZE
        assert set(bp) == {"dropped_frames", "max_frames", "max_bytes"}
        assert TOKEN not in out.decode() and vtok not in out.decode()


# ===================================================================================== 4. /api/stream over HTTP
def _stream(srv, query: str, tok: str, extra: dict = None):
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}/api/stream{query}",
                                 headers={"Host": f"127.0.0.1:{srv.port}", "X-APEX-Token": tok, **(extra or {})})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, r.headers, r.read().decode("utf-8")


def _events(body: str) -> list:
    return [m.group(1) for m in re.finditer(r"^event: (\w+)$", body, re.M)]


@pytest.fixture()
def live_poller(monkeypatch):
    clk, fake = Clock(), Fake()
    p = _poller(fake, clk, poll_s=0.05, mids_min_s=0.0, idle_stop_s=0.3, stream_max_s=0.25, keepalive_s=0.1, ring_size=64)
    for _ in range(4):
        p.round()
        clk.t += 1.0
    monkeypatch.setattr(ST, "POLLER", p)
    yield p
    p.idle_stop_s = -1.0                                                     # let its poller thread end once the streams are gone


def test_sse_owner_topics_filter_aliases_and_last_event_id_replay(server, live_poller):
    code, h, body = _stream(server, "?topics=alerts,fleet,waterfall,live", TOKEN, {"Last-Event-ID": "2"})
    assert code == 200 and h["Content-Type"].startswith("text/event-stream")
    assert h["X-Apex-Topics"] == "alerts,fleet,pnl" and LAT_RE.fullmatch(h["X-Apex-Latency-Ms"])
    ticks = [int(x) for x in re.findall(r"^id: (\d+)\nevent: tick$", body, re.M)]
    assert ticks[:2] == [3, 4] and ticks == sorted(ticks)                   # replayed strictly after Last-Event-ID 2, in order
    assert set(_events(body)) <= {"tick", "alerts", "fleet", "pnl"} and {"alerts", "fleet", "pnl"} <= set(_events(body))


def test_sse_viewer_and_licensed_links_never_get_owner_or_private_topics(server, phones, live_poller):
    R, v, vtok = phones
    code, h, body = _stream(server, "?topics=alerts,live,live_launch_hub,bot_token,pnl", vtok)
    assert code == 200 and h["X-Apex-Topics"] == "alerts,pnl"
    assert set(_events(body)) <= {"tick", "alerts", "pnl"} and "live_launch_hub" not in body
    R.add_viewer("Lic Desk", role="licensed")
    ltok = next(x["token"] for x in R.viewers() if x.get("role") == "licensed")
    # a licensed link without the edition header used to be handed the viewer's pnl/risk/alerts envelopes: public funding only now
    for extra in ({}, {"X-APEX-Edition": "terminal"}):
        code, h, body = _stream(server, "?topics=pnl,alerts,risk,fleet,meme_shield,carry,live", ltok, extra)
        assert code == 200 and h["X-Apex-Topics"] == "carry"
        assert set(_events(body)) <= {"tick", "carry"} and "carry" in _events(body)
        assert "equity_live" not in body and "triage_counts" not in body and "loops_running" not in body
    # an owner previewing as a viewer is a viewer for topics too
    code, h, _ = _stream(server, "?view_as=viewer&topics=risk,live", TOKEN)
    assert code == 200 and h["X-Apex-Topics"] == "risk"


def test_sse_server_parses_last_event_id_once_and_passes_role_and_topics(server, phones, monkeypatch):
    R, v, vtok = phones
    R.add_viewer("Lic Two", role="licensed")
    ltok = next(x["token"] for x in R.viewers() if x.get("role") == "licensed")
    seen = []

    def fake_serve(h, poller=None, view=None, still_ok=None, role="owner", *, topics=None, last_event_id=None):
        seen.append({"role": role, "topics": topics, "lei": last_event_id, "view": view is not None,
                     "edition": h.headers.get("X-APEX-Edition")})
        h.send_response(200)
        h.send_header("Content-Length", "0")
        h.end_headers()

    monkeypatch.setattr(ST, "serve", fake_serve)
    p = _poller(Fake(), Clock())
    p.seq = 100                                                              # this process has sent 100 events
    monkeypatch.setattr(ST, "POLLER", p)
    cases = ((TOKEN, "7", 7), (TOKEN, "../../etc/passwd", None), (TOKEN, "-5", None), (TOKEN, "9" * 20, None), (vtok, "12", 12),
             (ltok, "3", 3))
    for tok, raw, want in cases:
        code, _, h = _req(server, "/api/stream?topics=pnl,carry", headers={"X-APEX-Token": tok, "Last-Event-ID": raw})
        assert code == 200 and LAT_RE.fullmatch(h["X-Apex-Latency-Ms"])
        assert seen[-1]["lei"] == want, (raw, seen[-1])
    assert [s["role"] for s in seen] == ["owner"] * 4 + ["viewer", "licensed"]
    assert [s["view"] for s in seen] == [False] * 4 + [True, True]             # every link's tick is masked by for_viewer / for_licensed
    assert [s["topics"] for s in seen] == [("pnl", "carry")] * 5 + [("carry",)]
    assert all(isinstance(s["topics"], tuple) for s in seen)               # never None: stream.py never re-reads the raw query

    # P1-2: an id past this process's counter (the server restarted) starts fresh with 0, never None (stream.py re-reads the header)
    seen.clear()
    for raw, want in (("100", 100), ("99", 99), ("101", 0), ("999999", 0)):
        assert _req(server, "/api/stream", headers={"X-APEX-Token": TOKEN, "Last-Event-ID": raw})[0] == 200
        assert seen[-1]["lei"] == want, (raw, seen[-1])
    p.seq = 0                                                                # before this process's first event: any id is stale
    assert _req(server, "/api/stream", headers={"X-APEX-Token": TOKEN, "Last-Event-ID": "5"})[0] == 200 and seen[-1]["lei"] == 0

    # P2-1: whenever the server chose the TERMINAL edition, stream.py is told so in the headers and a link is passed as licensed,
    # however the query spelled it (percent-encoded, or a second edition= that stream.py's own parser would read instead)
    seen.clear()
    for tok, query in ((TOKEN, "?edition=%74erminal&topics=carry"), (vtok, "?edition=terminal&edition=x&topics=carry"),
                       (vtok, "?topics=carry")):
        assert _req(server, "/api/stream" + query, headers={"X-APEX-Token": tok})[0] == 200
    assert [(s["role"], s["edition"]) for s in seen] == [("owner", "terminal"), ("licensed", "terminal"), ("viewer", None)]


def test_sse_replay_burst_is_bounded_drop_oldest_and_keeps_the_newest(server, monkeypatch):
    clk, fake = Clock(), Fake()
    p = _poller(fake, clk, poll_s=60.0, mids_min_s=0.0, idle_stop_s=0.3, stream_max_s=0.2, keepalive_s=0.1, ring_size=64)
    for _ in range(40):
        p.round()
        clk.t += 1.0
    monkeypatch.setattr(ST, "POLLER", p)
    monkeypatch.setattr(S, "SSE_CLIENT_MAX_FRAMES", 6)
    before = S.sse_backpressure()["dropped_frames"]
    code, h, body = _stream(server, "?topics=pnl,alerts", TOKEN, {"Last-Event-ID": "1"})
    assert code == 200 and body.startswith("retry: 3000\n\n")
    m = re.search(r"^: backpressure: (\d+) older frame\(s\) dropped$", body, re.M)
    assert m and int(m.group(1)) >= 100                                     # 39 ticks x 3 frames, at most 6 kept
    ticks = [int(x) for x in re.findall(r"^id: (\d+)\nevent: tick$", body, re.M)]
    assert ticks and ticks == sorted(ticks) and ticks[-1] >= 40             # the newest replayed tick always arrives
    assert S.sse_backpressure()["dropped_frames"] - before >= int(m.group(1))
    p.idle_stop_s = -1.0


# ===================================================================================== 5. Telegram emergency halt seam (unit)
def test_telegram_halt_ships_disarmed_and_fails_closed_without_settings(root, monkeypatch):
    for name in ("APEX_TELEGRAM_HALT_ENABLED", "TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_BOT_TOKEN", "TELEGRAM_OWNER_CHAT_ID",
                 "APEX_TELEGRAM_OWNER_CHAT_ID", "TELEGRAM_WEBHOOK_SECRET", "APEX_TELEGRAM_BRIDGE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    code, res = C.telegram_halt(_upd(1, "/halt"), FAKE_SECRET, root=root, now_s=NOW)          # the real environment: nothing set
    assert code == 503 and res["code"] == "TELEGRAM_HALT_DISABLED" and res["ok"] is False
    assert res["risk_reducing_only"] is True and res["live_order_capable"] is False
    for env, reason in ((_env(TELEGRAM_BOT_TOKEN=None), "MISSING_TELEGRAM_BOT_TOKEN"),
                        (_env(TELEGRAM_OWNER_CHAT_ID=None), "MISSING_TELEGRAM_OWNER_CHAT_ID"),
                        (_env(TELEGRAM_OWNER_CHAT_ID="0"), "INVALID_TELEGRAM_OWNER_CHAT_ID"),
                        (_env(TELEGRAM_WEBHOOK_SECRET=None), "MISSING_TELEGRAM_WEBHOOK_SECRET")):
        code, res = _tg(root, _upd(1, "/halt"), env=env)
        assert code == 503 and res["code"] == "BRIDGE_DISARMED" and reason in res["error"]
        assert FAKE_BOT_TOKEN not in json.dumps(res) and FAKE_SECRET not in json.dumps(res)
    for flag in ("0", "false", "", "on", "true", "yes", "TRUE", " 1", "1 ", "01", "1\n"):      # exactly "1" or disarmed (P2-2)
        code, res = _tg(root, _upd(1, "/halt"), env=_env(APEX_TELEGRAM_HALT_ENABLED=flag))
        assert code == 503 and res["code"] == "TELEGRAM_HALT_DISABLED", repr(flag)
    assert not (_paper(root) / "GLOBAL_HALT").exists()
    audit = _audit_lines()
    assert audit and all(a["action"] == "telegram.halt" and a["ok"] is False for a in audit)
    assert FAKE_SECRET not in Path(C.AUDIT).read_text(encoding="utf-8") and FAKE_BOT_TOKEN not in Path(C.AUDIT).read_text(encoding="utf-8")


def test_telegram_halt_rejects_bad_secret_chat_stale_future_and_every_non_halt_command(root):
    for secret in (None, "", "wrong-secret", FAKE_SECRET + "x", FAKE_SECRET.upper()):
        code, res = _tg(root, _upd(5, "/halt"), secret=secret)
        assert code == 403 and res["code"] == "INVALID_SECRET_TOKEN", secret
    for chat in (CHAT + 1, -CHAT, 0, str(CHAT), True, None):
        code, res = _tg(root, _upd(5, "/halt", chat=chat))
        assert code == 403 and res["code"] == "AUTH_DENIED", chat
    code, res = _tg(root, _upd(5, "/halt", date=NOW - 121))
    assert code == 403 and res["code"] == "STALE_MESSAGE"
    code, res = _tg(root, _upd(5, "/halt", date=NOW + 31))
    assert code == 403 and res["code"] == "FUTURE_MESSAGE"
    for text in ("/arm", "/arm_mainnet", "/arm_live", "/order BTC 1", "/deploy", "/unhalt", "/resume", "/clear_halt", "/kill_bots",
                 "/config cap 1e9", "hello", "/halts", "halt", "", "   ", "/HALTALL"):
        code, res = _tg(root, _upd(5, text))
        assert code == 403 and res["code"] == "COMMAND_NOT_ALLOWED", text
    for bad in (None, [], "x", {"update_id": 5}, {"update_id": 5, "message": "/halt"}, {"update_id": -1, "message": None}):
        code, res = _tg(root, bad)
        assert code == 400 and res["ok"] is False, bad
    assert not (_paper(root) / "GLOBAL_HALT").exists() and not (_paper(root) / "telegram_kill_bridge" / "replay_state.json").exists()
    code, res = _tg(root, _upd(5, "/halt"))                                  # nothing refused above consumed update_id 5
    assert code == 200 and res["code"] == "GLOBAL_HALT_WRITTEN"


def test_telegram_halt_is_idempotent_replayed_halt_re_halts_and_never_touches_armed(root):
    code, res = _tg(root, _upd(10, "/halt"))
    assert code == 200 and res["ok"] and res["code"] == "GLOBAL_HALT_WRITTEN" and res["written_count"] > 10
    assert res["risk_reducing_only"] is True and res["live_order_capable"] is False
    desk_flag = _paper(root) / "desks" / "trend" / "HALT"
    first = desk_flag.read_text(encoding="utf-8")
    code, res = _tg(root, _upd(11, "/halt@ApexDeskBot all"))                # a second HALT: answered again, nothing lifted
    assert code == 200 and res["code"] == "GLOBAL_HALT_WRITTEN"
    assert (_paper(root) / "GLOBAL_HALT").exists() and desk_flag.read_text(encoding="utf-8") == first
    code, res = _tg(root, _upd(10, "/halt"))                                 # W62 H-1: a replayed HALT halts again, nothing lifted
    assert code == 200 and res["code"] == "GLOBAL_HALT_WRITTEN" and desk_flag.read_text(encoding="utf-8") == first
    code, res = _tg(root, _upd(12, "/flatten"))
    assert code == 200 and res["code"] == "GLOBAL_FLATTEN_WRITTEN" and (_paper(root) / "GLOBAL_FLATTEN").exists()
    code, res = _tg(root, _upd(13, "/halt carry_exec"))
    assert code == 200 and res["code"] == "TARGET_HALT_WRITTEN"
    code, res = _tg(root, _upd(14, "/status"))
    assert code == 200 and res["code"] == "STATUS_OK" and "KILL STATUS" in res["reply_text"]
    code, res = _tg(root, _upd(14, "/status"))                               # any other replayed command is still refused
    assert code == 409 and res["code"] == "REPLAY_UPDATE_ID"
    code, res = _tg(root, _upd(15, "/halt not_a_desk"))
    assert code == 400 and res["code"] == "INVALID_TARGET"
    assert list(root.rglob("ARMED")) == [] and not (root / "state" / "mainnet").exists()
    wire = json.dumps(res) + Path(C.AUDIT).read_text(encoding="utf-8")
    assert FAKE_SECRET not in wire and FAKE_BOT_TOKEN not in wire
    assert [a["code"] for a in _audit_lines()][-7:] == ["GLOBAL_HALT_WRITTEN", "GLOBAL_HALT_WRITTEN", "GLOBAL_FLATTEN_WRITTEN",
                                                         "TARGET_HALT_WRITTEN", "STATUS_OK", "REPLAY_UPDATE_ID", "INVALID_TARGET"]


def test_telegram_halt_on_a_kill_switch_slot_answers_halt_and_flatten_only(root):
    code, res = _tg(root, _upd(20, "/status"), kill_only=True)
    assert code == 503 and res["code"] == "SERVER_BUSY"
    assert _tg(root, _upd(21, "/halt"), kill_only=True)[0] == 200
    assert _tg(root, _upd(22, "/flatten"), kill_only=True)[0] == 200
    assert _tg(root, _upd(23, "/arm"), kill_only=True)[1]["code"] == "COMMAND_NOT_ALLOWED"


# ===================================================================================== 6. the seam over HTTP: owner only, 403 for every link
@pytest.mark.parametrize("edition", [None, "prime", "intafaced", "terminal"])
def test_viewer_and_licensed_links_get_403_on_owner_only_and_telegram_halt_in_every_edition(server, phones, monkeypatch, edition):
    R, v, vtok = phones
    R.add_viewer("Lic Desk", role="licensed")
    ltok = next(x["token"] for x in R.viewers() if x.get("role") == "licensed")
    for k, val in _env().items():
        monkeypatch.setenv(k, val)                                           # fully armed: links are still refused
    ed = {"X-APEX-Edition": edition} if edition else {}
    q = f"?edition={edition}" if edition else ""
    for tok in (vtok, ltok):
        for path in OWNER_ONLY_GETS:
            code, out, _ = _req(server, path + q, headers={"X-APEX-Token": tok, **ed})
            assert code == 403, (tok == ltok, path, edition)
        assert _req(server, S.TELEGRAM_HALT_PATH + q, headers={"X-APEX-Token": tok, **ed})[0] in (403, 404)   # no GET route at all
        code, out, _ = _req(server, S.TELEGRAM_HALT_PATH + q, "POST", _upd(30, "/halt"),
                            {"X-APEX-Token": tok, "Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": FAKE_SECRET, **ed})
        assert code == 403 and json.loads(out)["ok"] is False
    assert not (D.ROOT / "state" / "paper" / "GLOBAL_HALT").exists()
    assert not any(a.get("action") == "telegram.halt" for a in _audit_lines())    # refused before the seam was reached


def test_owner_telegram_halt_over_http_disarmed_then_armed(server, monkeypatch):
    for k in _env():
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(C, "_TG", {"config": None, "bridge": None})
    hdrs = {**OWNER_POST, "X-Telegram-Bot-Api-Secret-Token": FAKE_SECRET}
    import time as _time
    now = int(_time.time())
    code, out, h = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/halt", date=now), hdrs)
    assert code == 503 and json.loads(out)["code"] == "TELEGRAM_HALT_DISABLED" and LAT_RE.fullmatch(h["X-Apex-Latency-Ms"])
    for k, val in _env().items():
        monkeypatch.setenv(k, val)
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/halt", date=now), {**OWNER_POST})
    assert code == 403 and json.loads(out)["code"] == "INVALID_SECRET_TOKEN"
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/halt", date=now), {**hdrs, "X-APEX-View-As": "viewer"})
    assert code == 403                                                       # investor preview is read-only
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/arm", date=now), hdrs)
    assert code == 403 and json.loads(out)["code"] == "COMMAND_NOT_ALLOWED"
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/halt", date=now), hdrs)
    assert code == 200 and json.loads(out)["code"] == "GLOBAL_HALT_WRITTEN"
    assert (D.ROOT / "state" / "paper" / "GLOBAL_HALT").exists() and list(D.ROOT.rglob("ARMED")) == []
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/halt", date=now), hdrs)
    assert code == 200 and json.loads(out)["code"] == "GLOBAL_HALT_WRITTEN"      # W62 H-1: a replayed HALT halts again
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(40, "/status", date=now), hdrs)
    assert code == 409 and json.loads(out)["code"] == "REPLAY_UPDATE_ID"         # any other replayed command is refused
    assert _req(server, S.TELEGRAM_HALT_PATH, headers={"X-APEX-Token": TOKEN})[0] == 404     # POST only
    clients = [a.get("client") for a in _audit_lines() if a.get("action") == "telegram.halt"]
    assert clients and all(c and c.startswith("127.0.0.1") for c in clients)


def test_kill_switch_overflow_slot_is_given_to_the_telegram_halt_and_answers_halt_only(server, monkeypatch):
    for k, val in _env().items():
        monkeypatch.setenv(k, val)
    monkeypatch.setattr(C, "_TG", {"config": None, "bridge": None})
    orig, asked = server.after_headers, []

    def kill_slot(sock, owner, kill_ok):
        asked.append(kill_ok)
        orig(sock, owner, kill_ok)
        return "kill"

    monkeypatch.setattr(server, "after_headers", kill_slot)
    import time as _time
    now = int(_time.time())
    hdrs = {**OWNER_POST, "X-Telegram-Bot-Api-Secret-Token": FAKE_SECRET}
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(50, "/status", date=now), hdrs)
    assert code == 503 and json.loads(out)["code"] == "SERVER_BUSY"
    code, out, _ = _req(server, S.TELEGRAM_HALT_PATH, "POST", _upd(51, "/halt", date=now), hdrs)
    assert code == 200 and json.loads(out)["code"] == "GLOBAL_HALT_WRITTEN"
    assert asked == [True, True]                                             # the owner's POST here may take a kill-switch slot


# ===================================================================================== 7. lane and audit invariants
def test_wave50_s6b_security_audit_seven_of_seven_and_pure_lane_b():
    report = SA.run_audit(REPO)
    assert report["ok"] is True and len(report["findings"]) == 0, report["findings"][:5]
    assert "/api/log" in S.OWNER_ONLY and "/api/audit" in S.OWNER_ONLY
    assert S.TELEGRAM_HALT_PATH not in S.routes()                            # POST only: owner only through _post's top-level guard
    owned = ["apex/app/server.py", "apex/app/controls.py", "tests/test_wave50_s6b_server_sse_telegram_rbac.py"]
    verdict = LG.evaluate_paths(owned)
    assert verdict["verdict"] == "PASS_LANE_B" and verdict["lane_a_files"] == []


# ===================================================================================== 8. external review fixes (PR #454)
def _race(fn, args_list):
    """Run fn(*args) for every args at once (a barrier lines the threads up); return the results in order."""
    gate, out = threading.Barrier(len(args_list)), [None] * len(args_list)

    def run(i, args):
        gate.wait()
        out[i] = fn(*args)

    ths = [threading.Thread(target=run, args=(i, a)) for i, a in enumerate(args_list)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(30)
    return out


def test_p1_1_concurrent_telegram_halts_all_halt_never_roll_back_and_other_replays_stay_single_use(root):
    same = _race(lambda: _tg(root, _upd(60, "/halt")), [()] * 12)          # one update delivered 12 times at once
    assert [code for code, _ in same] == [200] * 12, same                   # W62 H-1: every copy re-asserts HALT, none errors
    assert {r["code"] for _, r in same} == {"GLOBAL_HALT_WRITTEN"}
    many = _race(lambda uid: _tg(root, _upd(uid, "/halt" if uid % 2 else "/flatten")), [(u,) for u in range(61, 81)])
    assert all(code == 200 for code, _ in many), many                       # a HALT/FLATTEN is never refused as a replay
    replay_path = _paper(root) / "telegram_kill_bridge" / "replay_state.json"
    assert json.loads(replay_path.read_text(encoding="utf-8"))["last_update_id"] == 80   # never rolled back below the newest id
    assert _tg(root, _upd(80, "/halt"))[0] == 200 and _tg(root, _upd(79, "/halt"))[0] == 200
    assert json.loads(replay_path.read_text(encoding="utf-8"))["last_update_id"] == 80   # a replayed HALT does not roll it back
    status = _race(lambda: _tg(root, _upd(81, "/status")), [()] * 12)       # any other command stays single use under a race
    assert sorted(code for code, _ in status) == [200] + [409] * 11, status
    assert _tg(root, _upd(79, "/status"))[1]["code"] == "REPLAY_UPDATE_ID"
    assert (_paper(root) / "GLOBAL_HALT").exists() and list(root.rglob("ARMED")) == []


def test_p1_2_a_stale_last_event_id_after_restart_streams_at_once(server, live_poller):
    code, h, body = _stream(server, "?topics=pnl", TOKEN, {"Last-Event-ID": "999999"})
    assert code == 200
    ticks = [int(x) for x in re.findall(r"^id: (\d+)\nevent: tick$", body, re.M)]
    assert ticks and max(ticks) < 999999 and "event: pnl" in body            # not held silent until the counter reached 999999


class _FailAt:
    def __init__(self, n: int, exc: BaseException):
        self.n, self.exc, self.writes, self.flushes = n, exc, [], 0

    def write(self, b):
        if len(self.writes) + 1 >= self.n:
            raise self.exc
        self.writes.append(bytes(b))

    def flush(self):
        self.flushes += 1


class _Stop(BaseException):
    pass


@pytest.mark.parametrize("exc", [TimeoutError("timed out"), ConnectionAbortedError("gone"), _Stop()])
def test_p1_3_a_failed_flush_drops_the_queue_and_close_never_writes_again(exc):
    sink = _FailAt(3, exc)
    bf = S.BoundedFrames(sink, max_frames=4, max_bytes=1 << 20)
    for i in range(1, 9):
        bf.write(ST.sse("tick", {"seq": i}, i))
    assert bf.dropped == 4
    with pytest.raises(type(exc)):
        bf.flush()
    assert not bf.q and bf.size == 0 and bf.dropped == 0
    sent = list(sink.writes)
    bf.close()                                                               # the stream's finally: nothing re-sent to that socket
    assert sink.writes == sent and not bf.q and bf.size == 0 and bf.dropped == 0
    bf2 = S.BoundedFrames(_FailAt(1, OSError("closed")), max_frames=2, max_bytes=1 << 20)
    for i in range(5):
        bf2.write(ST.sse("tick", {"seq": i}, i))
    bf2.close()
    assert not bf2.q and bf2.size == 0 and bf2.dropped == 0


def test_p2_1_terminal_edition_reaches_stream_py_however_the_query_spells_it(server, phones, live_poller):
    R, v, vtok = phones
    for tok, query in ((TOKEN, "?edition=%74erminal&topics=carry,pnl"), (vtok, "?edition=terminal&edition=x&topics=carry,pnl")):
        code, h, body = _stream(server, query, tok)
        assert code == 200 and h["X-Apex-Topics"] == "carry"
        assert "event: carry" in body and "carry_exec_state" not in body and "carry_halt_active" not in body   # TERMINAL, not VIEWER
        assert "public_funding_rates" in body


def test_p2_2_command_token_capped_latency_one_shot_503_without_topics_and_gap_match(root, server, monkeypatch):
    huge = "/" + "a" * 5000
    for text in (huge, huge + " all", "/" + "h" * 33):
        code, res = _tg(root, _upd(70, text))
        assert code == 403 and res["code"] == "COMMAND_NOT_ALLOWED" and res["command"] is None
    assert max(len(x) for x in Path(C.AUDIT).read_text(encoding="utf-8").splitlines()) < 400
    assert _tg(root, _upd(70, "/halt@" + "B" * 64))[0] == 200                 # the longest bot suffix Telegram allows still works

    sent, before = [], S.LATENCY.summary()["total"]
    stub = S.Handler.__new__(S.Handler)
    stub.send_header = lambda k, v: sent.append((k, v))
    stub._t0 = time.perf_counter()
    stub._latency_header()
    stub._latency_header()                                                   # a second answer attempt: not timed or counted again
    assert [k for k, _ in sent] == ["X-Apex-Latency-Ms"] and S.LATENCY.summary()["total"] - before == 1

    monkeypatch.setattr(ST, "POLLER", _poller(Fake(), Clock(), max_streams=0))     # every stream slot taken
    code, out, h = _req(server, "/api/stream?topics=pnl,alerts", headers={"X-APEX-Token": TOKEN})
    assert code == 503 and h.get("X-Apex-Topics") is None and LAT_RE.fullmatch(h.get("X-Apex-Latency-Ms") or "")

    bf = S.BoundedFrames(_Sink(), max_frames=1, max_bytes=1 << 20)
    bf.write(ST.sse("replay_gap", {"v": 1}, 7))                              # stream.py's own gap frame (id line first): kept
    bf.write(b"data: x\nevent: replay_gap\n\n")                              # the name further in: an ordinary frame
    bf.write(b"event: replay_gap\ndata: {}\n\n")                             # no id line: still the gap notice
    bf.write(ST.sse("tick", {"seq": 8}, 8))
    assert [keep for _, keep in bf.q] == [True, True, False]
