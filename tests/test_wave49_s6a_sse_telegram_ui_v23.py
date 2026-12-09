"""Wave 49 Squad S6-A (Pure Lane A): Real-Time SSE Delta Streaming, Phone/Telegram Kill-Switch Bridge
& Control Center v23.0.0 Non-Hub UI Truthfulness / Responsive Panels.

Strictly offline: zero live network calls, zero keys, zero orders, zero Lane B files touched.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple

import pandas as pd
import pytest

from apex import security_audit as SA
from apex.app import kill_status as KS
from apex.app import phone_diag as PD
from apex.app import stream as ST
from apex.ops import telegram_kill_bridge as TKB
from scripts import check_lane_guard as LG
from tests.test_app import TOKEN, phones, root, server  # noqa: F401
from tests.test_stream import Clock, Fake, _poller

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "apex" / "app" / "static" / "v2"
NODE = shutil.which("node")

HOSTILE_XSS = '<script>alert("xss")</script><img src=x onerror=alert(1)>" onclick="evil()'
RAW_ADDR40 = "0x" + "ab12" * 10
RAW_HEX64 = "0x" + "de34" * 16
FAKE_TG_TOKEN = "123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPPQQR"


class _StrictHtmlAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.attrs: List[Tuple[str, str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for k, v in attrs:
            self.attrs.append((t, k.lower(), v))


def _assert_xss_clean(html_str: str) -> _StrictHtmlAudit:
    p = _StrictHtmlAudit()
    p.feed(html_str)
    p.close()
    bad_tags = {"script", "img", "iframe", "object", "embed", "style"}
    assert not bad_tags.intersection(p.tags), f"Forbidden HTML tags: {bad_tags.intersection(p.tags)}"
    for tag, attr, val in p.attrs:
        assert not attr.startswith("on"), f"Inline event handler {attr} on <{tag}>"
        assert attr != "data-act", f"Unexpected live control attribute on <{tag}>"
        if val is not None:
            low = val.strip().lower()
            assert "javascript:" not in low, f"javascript: URI on {tag}.{attr}"
            assert "http://" not in low and "https://" not in low, f"External URL on {tag}.{attr}"
    return p


# ===========================================================================
# 1. Real-Time SSE Delta Streaming (stream.py + live.js)
# ===========================================================================
class _DeltaFake(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.eth_px = 101.0

    def tn(self, dex: str = "") -> Dict[str, float]:
        self._hit("tn")
        self.eth_px += 1.0
        return {"ETH": self.eth_px, "BTC": 100_500.0}

    def overview(self) -> dict:
        o = super().overview()
        o["health"]["bad"] = [f"wallet {RAW_ADDR40} key {RAW_HEX64} at C:\\Users\\ops\\secret.txt"]
        return o


def test_sse_monotonic_ids_topic_envelopes_and_ring_buffer_replay():
    clk = Clock()
    fake = _DeltaFake()
    p = _poller(fake, clk, ring_size=4, mids_min_s=0.0)
    for _ in range(6):
        p.round()
        clk.t += 1.0

    assert p.seq == 6
    assert set(p.envelopes.keys()) == set(ST.TOPICS)
    for topic, env in p.envelopes.items():
        assert env["seq"] == 6 and env["topic"] == topic and "payload" in env and "delta" in env

    # Replay after seq=4 -> returns strictly monotonic seq 5 and 6 with zero gap
    rep = p.replay_since(4, role="OWNER", topics=("pnl", "fleet", "risk", "alerts", "carry", "meme_shield"))
    assert rep["gap"] is False
    assert [item["seq"] for item in rep["replayed"]] == [5, 6]
    assert set(rep["replayed"][0]["topics"].keys()) == set(ST.TOPICS)

    # Replay after seq=1 (evicted from ring_size=4 which holds 3..6) -> flags gap & replays 3..6
    rep_gap = p.replay_since(1, role="VIEWER", topics=("pnl", "alerts"))
    assert rep_gap["gap"] is True
    assert rep_gap["oldest_seq"] == 3
    assert [item["seq"] for item in rep_gap["replayed"]] == [3, 4, 5, 6]

    # replay_frames emits replay_gap frame + monotonic id: <seq> frames
    last_seq, frames, gap = p.replay_frames(1, role="VIEWER", topics=("pnl",))
    assert gap is True and last_seq == 6
    decoded = [f.decode("utf-8") for f in frames]
    assert decoded[0].startswith("id: 3\nevent: replay_gap\n")
    tick_seqs = [int(re.search(r"^id: (\d+)", f).group(1)) for f in decoded if "\nevent: tick\n" in f]
    assert tick_seqs == [3, 4, 5, 6]


def test_sse_strict_per_role_redaction_owner_viewer_terminal():
    secret_snap = {
        "v": 1,
        "ok": True,
        "at": 1_800_000_000_000,
        "seq": 9,
        "poll_s": 3.0,
        "app_version": "26.10.0",
        "top": ["BTC", "ETH"],
        "movers24": {"up": [{"coin": "BTC", "ch": 0.03, "px": 103000.0, "vol": 9e9}], "down": [], "of": 1},
        "mids": {"testnet": {"ETH": 101.0}, "mainnet": {"BTC": 103000.0, "ETH": 3100.0, "PRIVATE_COIN": 9.9}},
        "mids_at": {"testnet": 1_800_000_000_000, "mainnet": 1_800_000_000_000},
        "ctx": {"testnet": {}, "mainnet": {"BTC": {"fr": 0.0001}, "ETH": {"fr": -0.0002}}},
        "ctx_at": {"testnet": 1_800_000_000_000, "mainnet": 1_800_000_000_000},
        "clock": {"funding_next_ms": 1_800_003_600_000, "passes": [{"name": "fund", "next_ms": 1_800_001_000_000}]},
        "accounts": {"testnet": {"ok": True, "equity_live": 10000.0, "raw": {"secret": 1}, "closed_all": []}},
        "alerts": [{"id": "a1", "text": f"wallet {RAW_ADDR40} secret {RAW_HEX64} path C:\\Users\\ops\\apex\\state"}],
        "grand_main": {
            "status": "OK",
            "nav_usd": 120000.0,
            "live_launch_hub": {"executor": RAW_ADDR40, "tomorrow_launch_manifest": {"secret": "hidden"}},
        },
    }
    short_addr = RAW_ADDR40[:6] + "…" + RAW_ADDR40[-4:]

    # OWNER: keeps owner view, still masks raw 40-hex 0x address and 64-hex key
    own = ST.redact_for_role(secret_snap, "OWNER")
    own_wire = json.dumps(own, ensure_ascii=False)
    assert RAW_ADDR40 not in own_wire and RAW_HEX64 not in own_wire
    assert short_addr in own_wire and "[REDACTED_HEX64]" in own_wire
    assert "live_launch_hub" in own["grand_main"]

    # VIEWER: drops live_launch_hub, tomorrow_launch_manifest, raw, closed_all, absolute paths, and raw 0x
    vw = ST.redact_for_role(secret_snap, "VIEWER")
    vw_wire = json.dumps(vw, ensure_ascii=False)
    assert RAW_ADDR40 not in vw_wire and RAW_HEX64 not in vw_wire
    assert "live_launch_hub" not in vw_wire and "tomorrow_launch_manifest" not in vw_wire
    assert "closed_all" not in vw_wire and "C:\\Users\\ops" not in vw_wire
    assert "raw" not in vw["accounts"]["testnet"]

    # TERMINAL & unknown role: fail closed to public market projection only
    for role in ("TERMINAL", "licensed", "unknown_role", ""):
        tm = ST.redact_for_role(secret_snap, role)
        tm_wire = json.dumps(tm)
        assert RAW_ADDR40 not in tm_wire and RAW_HEX64 not in tm_wire
        assert "live_launch_hub" not in tm_wire and "accounts" not in tm and "alerts" not in tm
        assert "grand_main" not in tm and "PRIVATE_COIN" not in tm_wire
        assert tm["edition"] == "terminal" and set(tm["mids"]["mainnet"].keys()) == {"BTC", "ETH"}

    # Topic envelope redaction for TERMINAL restricts internal topics and keeps public carry funding only
    envs = ST.build_topic_envelopes(secret_snap)
    for restricted_topic in ("pnl", "fleet", "risk", "alerts", "meme_shield"):
        red_env = ST.redact_for_role(envs[restricted_topic], "TERMINAL", is_topic_envelope=True)
        assert red_env["restricted"] is True and red_env["payload"] == {}
    carry_env = ST.redact_for_role(envs["carry"], "TERMINAL", is_topic_envelope=True)
    assert carry_env["restricted"] is False and "public_funding_rates" in carry_env["payload"]


def test_sse_http_last_event_id_replay_and_topic_envelopes(server, monkeypatch):
    clk = Clock()
    fake = _DeltaFake()
    p = _poller(fake, clk, poll_s=0.05, mids_min_s=0.0, idle_stop_s=0.3, stream_max_s=0.25, keepalive_s=0.1)
    for _ in range(4):
        p.round()
        clk.t += 1.0
    monkeypatch.setattr(ST, "POLLER", p)

    req = urllib.request.Request(
        f"http://127.0.0.1:{server.port}/api/stream?topics=pnl,fleet,risk",
        headers={
            "Host": f"127.0.0.1:{server.port}",
            "X-APEX-Token": TOKEN,
            "Last-Event-ID": "2",
        },
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200
        body = r.read().decode("utf-8")

    assert body.startswith("retry: 3000\n\n")
    blocks = [b for b in body.split("\n\n") if b.strip() and not b.startswith(":") and not b.startswith("retry:")]
    tick_ids = [int(re.search(r"^id: (\d+)", b).group(1)) for b in blocks if "\nevent: tick\n" in b]
    assert tick_ids[:2] == [3, 4], tick_ids
    assert tick_ids == sorted(tick_ids)
    assert any("\nevent: pnl\n" in b for b in blocks)
    assert any("\nevent: fleet\n" in b for b in blocks)
    assert any("\nevent: risk\n" in b for b in blocks)
    assert RAW_ADDR40 not in body and RAW_HEX64 not in body


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_live_js_exponential_backoff_last_event_id_and_topic_deltas(tmp_path: Path):
    script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");

const events = [];
const stateEl = { id: "lv-state", className: "", textContent: "", attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k] || null; } };
const statusEl = { id: "lv-status", className: "", attrs: {}, children: [], appendChild(c) { this.children.push(c); }, setAttribute(k, v) { this.attrs[k] = v; } };
const mkEl = (tag) => ({
  tagName: tag.toUpperCase(), id: "", className: "", innerHTML: "", textContent: "", style: {}, attrs: {}, children: [],
  setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k] || null; }, removeAttribute(k) { delete this.attrs[k]; },
  appendChild(c) { this.children.push(c); if (c.id === "lv-state") Object.assign(stateEl, c); }, insertBefore(c) { this.children.unshift(c); },
  querySelector() { return null; }, querySelectorAll() { return []; },
});
const doc = {
  hidden: true,
  body: { dataset: { edition: "prime" }, appendChild() {}, insertBefore() {} },
  querySelector: (sel) => (sel.includes("apex-token") ? { content: "tok-123" } : null),
  querySelectorAll: () => [],
  getElementById: (id) => (id === "lv-state" ? stateEl : id === "lv-status" ? statusEl : null),
  createElement: mkEl,
  addEventListener() {},
  dispatchEvent(ev) { events.push({ type: ev.type, detail: ev.detail }); },
};
function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; }
const ctx = {
  window: { document: doc, location: { hash: "#/home" }, CustomEvent },
  document: doc,
  location: { hash: "#/home" },
  CustomEvent,
  console,
  Date, Math, JSON, Object, Array, String, Number, Set, Map, RegExp, isFinite,
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  fetch: async () => ({ ok: false, status: 503 }),
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const L = ctx.window.ApexLive;

const backoffs = [1, 2, 3, 4, 5, 6, 7].map((n) => L.nextBackoffMs(n));
const hdrBefore = L.streamHeaders({ Accept: "text/event-stream" });

L.onBlock('id: 42\nevent: tick\ndata: {"v":1,"ok":true,"seq":42,"at":1800000000000,"mids":{"mainnet":{"BTC":100000}},"mids_at":{"mainnet":1800000000000},"top":["BTC"]}');
const hdrAfter = L.streamHeaders({ Accept: "text/event-stream" });
const hdrPoll = L.streamHeaders();

L.onBlock('id: 43\nevent: fleet\ndata: {"v":1,"seq":43,"at":1800000001000,"topic":"fleet","changed":true,"payload":{"bots_total":11,"bots_halted":2},"delta":{"bots_halted":2}}');
L.onBlock('id: 44\nevent: replay_gap\ndata: {"v":1,"requested_after":1,"oldest_available":40}');

process.stdout.write(JSON.stringify({
  backoffs,
  topics: L.TOPICS,
  hdrBefore,
  hdrAfter,
  hdrPoll,
  lastEventId: L.state.lastEventId,
  fleetTopic: L.state.topics.fleet,
  replayGapCount: L.state.replayGapCount,
  events,
}));
"""
    js = tmp_path / "test_live.js"
    js.write_text(script, encoding="utf-8")
    res = subprocess.run([NODE, str(js), str(V2 / "live.js")], capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
    out = json.loads(res.stdout)
    assert out["backoffs"] == [1000, 2000, 4000, 8000, 16000, 30000, 30000]
    assert out["topics"] == ["pnl", "fleet", "risk", "alerts", "carry", "meme_shield"]
    assert "Last-Event-ID" not in out["hdrBefore"]
    assert out["hdrAfter"]["Last-Event-ID"] == "42"
    assert "Last-Event-ID" not in out["hdrPoll"]
    assert out["lastEventId"] == 44
    assert out["fleetTopic"]["payload"]["bots_total"] == 11
    assert out["replayGapCount"] == 1
    assert any(e["type"] == "apex:stream-delta" and e["detail"]["topic"] == "fleet" for e in out["events"])
    assert any(e["type"] == "apex:stream-gap" for e in out["events"])


# ===========================================================================
# 2. Unified Kill-Switch Status, Phone Diagnostics & Telegram Kill Bridge
# ===========================================================================
def test_kill_status_unified_mainnet_carry_exec_11_bots_and_fail_closed_unknown(tmp_path: Path):
    now = pd.Timestamp("2026-12-01 12:00:00")
    # Clean baseline: 11/11 zero-cap bots, carry_exec disarmed, mainnet disarmed
    snap = KS.snapshot(tmp_path, now=now)
    assert snap["as_of_utc"] == "2026-12-01T12:00:00Z"
    assert snap["zero_cap_bots"]["total"] == 11
    assert set(snap["zero_cap_bots"]["bots"].keys()) == set(KS.ZERO_CAP_BOT_IDS)
    assert snap["zero_cap_bots"]["bots"]["mev_bot"]["family"] == "mev_v2_5_v3"
    assert snap["carry_exec"]["state"] == "disarmed"
    assert snap["unified"]["fail_closed_unknown"] is False
    assert snap["unified"]["overall_severity"] == "ok"

    # Seed corrupt bot JSON + future-dated carry_exec status -> MUST fail closed to unknown
    corrupt_p = tmp_path / "state" / "paper" / "sol_jito_bot" / "keeper_status.json"
    corrupt_p.parent.mkdir(parents=True, exist_ok=True)
    corrupt_p.write_text("{corrupt json", encoding="utf-8")

    ce_dir = tmp_path / "state" / "bn_hl_pair" / "production"
    ce_dir.mkdir(parents=True, exist_ok=True)
    (ce_dir / "status.json").write_text(json.dumps({"as_of_utc": "2026-12-01T15:00:00Z"}), encoding="utf-8")

    bad_snap = KS.snapshot(tmp_path, now=now)
    assert bad_snap["zero_cap_bots"]["bots"]["sol_jito_bot"]["state"] == "unknown"
    assert bad_snap["zero_cap_bots"]["bots"]["sol_jito_bot"]["fail_closed_unknown"] is True
    assert bad_snap["carry_exec"]["production"]["state"] == "unknown"
    assert bad_snap["unified"]["fail_closed_unknown"] is True
    assert "bot:sol_jito_bot" in bad_snap["unified"]["unknown_targets"]
    assert "carry_exec:production" in bad_snap["unified"]["unknown_targets"]
    lines, problems = KS.status_lines(tmp_path, now=now)
    assert problems, "Fail-closed unknown kill status must surface in status_lines"


def test_telegram_kill_bridge_ships_disarmed_when_env_absent(tmp_path: Path):
    cfg = TKB.BridgeConfig.from_env(tmp_path, env={})
    assert cfg.armed is False
    assert "MISSING_TELEGRAM_BOT_TOKEN" in (cfg.disarmed_reason or "")
    assert "MISSING_TELEGRAM_OWNER_CHAT_ID" in (cfg.disarmed_reason or "")

    calls: List[str] = []

    def tripwire(method: str, payload: Mapping[str, Any], timeout: float) -> Mapping[str, Any]:
        calls.append(method)
        raise AssertionError("Disarmed bridge must NEVER invoke transport")

    bridge = TKB.TelegramKillBridge(cfg, transport=tripwire)
    a_res = bridge.dispatch_alert("CRITICAL", "risk", "Alarm", "Test", now_s=1_800_000_000)
    assert a_res.ok is False and a_res.code == "BRIDGE_DISARMED" and a_res.sent is False
    u_res = bridge.handle_update(
        {"update_id": 1, "message": {"chat": {"id": 999}, "date": 1_800_000_000, "text": "/status"}},
        now_s=1_800_000_000,
    )
    assert u_res.ok is False and u_res.code == "BRIDGE_DISARMED"
    with pytest.raises(TKB.BridgeError, match="BRIDGE_DISARMED"):
        bridge.poll_once(now_s=1_800_000_000)
    assert calls == []


def test_telegram_kill_bridge_auth_rate_limit_commands_and_mock_transport(tmp_path: Path):
    now_s = 1_800_000_000
    owner_chat = 900_555_123
    secret_tok = "bridge-secret-token-xyz-987"
    sent: List[Dict[str, Any]] = []
    updates: List[Dict[str, Any]] = []

    def mock_transport(method: str, payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
        if method == "getUpdates":
            return {"ok": True, "result": list(updates)}
        if method == "sendMessage":
            sent.append(dict(payload))
            return {"ok": True, "result": {"message_id": len(sent)}}
        raise AssertionError(f"Unexpected Telegram method: {method}")

    cfg = TKB.BridgeConfig(
        root=tmp_path,
        owner_chat_id=owner_chat,
        bot_token=FAKE_TG_TOKEN,
        webhook_secret=secret_tok,
        max_alerts_per_window=2,
        max_commands_per_window=2,
        rate_window_s=60.0,
        alert_dedupe_s=30.0,
    )
    assert cfg.armed is True
    assert FAKE_TG_TOKEN not in json.dumps(cfg.sanitized_summary())
    assert secret_tok not in json.dumps(cfg.sanitized_summary())

    bridge = TKB.TelegramKillBridge(cfg, transport=mock_transport, clock=lambda: float(now_s))

    # 1. Secret token mismatch fails closed
    r_bad_tok = bridge.handle_update(
        {"update_id": 10, "message": {"chat": {"id": owner_chat}, "date": now_s, "text": "/status"}},
        secret_token="wrong-secret",
        now_s=now_s,
    )
    assert r_bad_tok.ok is False and r_bad_tok.code == "INVALID_SECRET_TOKEN" and r_bad_tok.authorized is False

    # 2. Wrong chat ID rejected with AUTH_DENIED and zero reply
    r_bad_chat = bridge.handle_update(
        {"update_id": 11, "message": {"chat": {"id": 666_666}, "date": now_s, "text": "/halt all"}},
        secret_token=secret_tok,
        now_s=now_s,
    )
    assert r_bad_chat.ok is False and r_bad_chat.code == "AUTH_DENIED" and r_bad_chat.reply_text is None
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()

    # 3. Alert dispatcher scrubs secrets, deduplicates, rate-limits INFO/WARN, but NEVER drops CRITICAL
    d1 = bridge.dispatch_alert(
        "WARN",
        "risk",
        "Check",
        f"addr {RAW_ADDR40} token {FAKE_TG_TOKEN} rpc https://demo.quiknode.pro/supersecretkey12345/",
        alert_key="k1",
        now_s=now_s,
    )
    assert d1.ok and d1.sent and d1.message_id == 1
    assert RAW_ADDR40 not in sent[-1]["text"] and FAKE_TG_TOKEN not in sent[-1]["text"] and "supersecretkey12345" not in sent[-1]["text"]

    d_dup = bridge.dispatch_alert("WARN", "risk", "Check", "again", alert_key="k1", now_s=now_s + 5)
    assert d_dup.deduped is True and d_dup.sent is False

    d2 = bridge.dispatch_alert("INFO", "fleet", "Info2", "msg2", alert_key="k2", now_s=now_s + 6)
    assert d2.sent is True
    d_rl = bridge.dispatch_alert("INFO", "fleet", "Info3", "msg3", alert_key="k3", now_s=now_s + 7)
    assert d_rl.rate_limited is True and d_rl.sent is False

    # CRITICAL bypasses rate limit & dedupe
    d_crit = bridge.dispatch_alert("CRITICAL", "risk", "UNACK_HALT", "Mainnet alarm", alert_key="k1", now_s=now_s + 8)
    assert d_crit.ok is True and d_crit.sent is True

    # 4. Pre-existing breaker HALT on mev_bot must be preserved on /kill_bots all
    mev_halt = tmp_path / "state" / "paper" / "mev_bot" / "HALT"
    mev_halt.parent.mkdir(parents=True, exist_ok=True)
    mev_halt.write_text('{"marker":"EXISTING_BREAKER"}\n', encoding="utf-8")

    # 5. End-to-end poll_once with /status, /kill_bots, /flatten, /halt, and forbidden /arm + traversal
    updates[:] = [
        {"update_id": 20, "message": {"chat": {"id": owner_chat}, "date": now_s - 2, "text": "/status"}},
        {"update_id": 21, "message": {"chat": {"id": owner_chat}, "date": now_s - 1, "text": "/arm mainnet"}},
        # 3rd non-emergency command hits max_commands_per_window=2 -> RATE_LIMITED
        {"update_id": 22, "message": {"chat": {"id": owner_chat}, "date": now_s - 1, "text": "/status"}},
        # Emergency risk-reduction commands are NEVER blocked by rate limits!
        {"update_id": 23, "message": {"chat": {"id": owner_chat}, "date": now_s - 1, "text": "/kill_bots all"}},
        {"update_id": 24, "message": {"chat": {"id": owner_chat}, "date": now_s - 1, "text": "/flatten all"}},
        {"update_id": 25, "message": {"chat": {"id": owner_chat}, "date": now_s - 1, "text": "/halt ../mainnet"}},
        {"update_id": 26, "message": {"chat": {"id": owner_chat}, "date": now_s, "text": "/halt all"}},
    ]
    results = bridge.poll_once(now_s=now_s)
    codes = [r.code for r in results]
    assert codes == [
        "STATUS_OK",
        "COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET",
        "RATE_LIMITED",
        "BOTS_KILLED",
        "GLOBAL_FLATTEN_WRITTEN",
        "INVALID_TARGET",
        "GLOBAL_HALT_WRITTEN",
    ]
    assert "EXISTING_BREAKER" in mev_halt.read_text(encoding="utf-8")
    assert (tmp_path / "state" / "paper" / "mev_bot" / "v3" / "HALT").is_file()
    assert (tmp_path / "state" / "paper" / "GLOBAL_FLATTEN").is_file()
    assert (tmp_path / "state" / "paper" / "carry_exec" / "FLATTEN").is_file()
    assert not (tmp_path / "state" / "mainnet" / "ARMED").exists()

    # Unified kill_status sees all 11/11 zero-cap bots halted
    ks_after = KS.snapshot(tmp_path, now=pd.Timestamp(now_s, unit="s"))
    assert ks_after["zero_cap_bots"]["halted_count"] == 11
    assert ks_after["zero_cap_bots"]["all_halted"] is True
    assert ks_after["carry_exec"]["paper_flatten_active"] is True


def test_phone_diag_redacts_telegram_tokens_and_reports_kill_bridge(tmp_path: Path):
    raw = f"https://api.telegram.org/bot{FAKE_TG_TOKEN}/sendMessage Bearer SuperSecretBearerToken12345 {RAW_ADDR40}"
    cleaned = PD.redact(raw)
    assert FAKE_TG_TOKEN not in cleaned and "SuperSecretBearerToken12345" not in cleaned and RAW_ADDR40 not in cleaned
    kb = PD.check_kill_switch_bridge(root=tmp_path, env={})
    assert kb["ok"] is True
    assert kb["zero_cap_bots_total"] == 11
    assert kb["telegram_bridge"]["armed"] is False


# ===========================================================================
# 3. Control Center v23.0.0 Non-Hub UI Truthfulness, Provenance & New Panels
# ===========================================================================
def test_zero_residual_stale_strings_and_preserved_v21_hooks_in_intel_workbench():
    iw = (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    for stale in ("v21.15.0", "v21.16.0", "22-stage", "all 167+"):
        assert stale not in iw, f"Residual stale string {stale!r} in intel_workbench.js"
    # VERSION lockstep stays untouched (Capstone bumps it)
    assert 'const VERSION = "26.10.0";' in iw
    # All Wave 33-47 Playwright data-v21-* hooks stay intact
    for hook in (
        'data-v21-13-home-deck="1"',
        'data-v21-13-home-command="1"',
        'data-v21-14-paper-health="1"',
        'data-v21-15-zero-cap-rollout="1"',
        'data-v21-15-pillars-gap="1"',
        'data-v21-16-pre-account-banner="1"',
        'data-v21-16-multi-venue-connector="1"',
    ):
        assert hook in iw, f"Missing preserved hook {hook}"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_v23_panels_provenance_badges_xss_and_deterministic_exports(tmp_path: Path):
    script = r"""
const fs = require("fs");
const vm = require("vm");
const files = JSON.parse(process.argv[2]);
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

const doc = {
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => ({ innerHTML: "", style: {}, dataset: {} }),
};
const ctx = {
  window: { document: doc, location: { hash: "#/home" } },
  document: doc, location: { hash: "#/home" }, console,
  Date, Math, JSON, Object, Array, String, Number, Set, Map, WeakMap, RegExp, isFinite,
  encodeURIComponent, decodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const p of files) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

const IW = ctx.window.ApexIntelWorkbench;
const WR = ctx.window.ApexWarRoom;
const FV = ctx.window.ApexFrontier;
const ES = ctx.window.ApexEditionStudio;
const AT = ctx.window.ApexAlertTriage;
const AC = ctx.window.ApexAdminConsole;

const fleetLive = IW.renderZeroCapFleetRustPanelHtml(fx.payload, { edition: "prime" });
const fleetEmpty = IW.renderZeroCapFleetRustPanelHtml({}, { edition: "prime" });
const fleetTerm = IW.renderZeroCapFleetRustPanelHtml(fx.payload, { edition: "terminal" });
const fleetXss = IW.renderZeroCapFleetRustPanelHtml(fx.hostile, { edition: "prime" });

const f01Live = IW.renderFrontiersCertificationTruthTableHtml(fx.payload, { edition: "prime" });
const f01Empty = IW.renderFrontiersCertificationTruthTableHtml({}, { edition: "prime" });
const f01Term = IW.renderFrontiersCertificationTruthTableHtml(fx.payload, { edition: "terminal" });
const f01Xss = IW.renderFrontiersCertificationTruthTableHtml(fx.hostile, { edition: "prime" });

const wfGasLive = WR.renderProfitWaterfallGasWatchdogHtml(fx.warroom, { theme: "apex-ember" });
const wfGasEmpty = WR.renderProfitWaterfallGasWatchdogHtml({}, { theme: "bloomberg-amber" });
const wfGasTerm = WR.renderProfitWaterfallGasWatchdogHtml(fx.warroom, { edition: "terminal" });
const wfGasXss = WR.renderProfitWaterfallGasWatchdogHtml(fx.hostileWarroom, { theme: "obsidian-acid" });

const onboardPrime = IW.renderZeroAccountOnboardingHtml({ edition: "prime" });
const onboardTerm = IW.renderZeroAccountOnboardingHtml({ edition: "terminal" });
const rateBoard = IW.renderMasterDesksBoardHtml(fx.payload, { mdTab: "all" });
const fvExplainer = FV.renderProvenanceExplainerHtml("twelve_pillar", {});
const esTerm = ES.renderLicensedTerminalHtml({ usd_rate_map: { feed_backed: true, rows: [{ venue: "cboe", instrument: "SPX", tenor: "3m", borrow_apr_pct: 4.5 }] } }, {});
const atDrawer = AT.renderAlertTriageDrawerHtml(
  AT.buildTriageFromPayload({ alert_triage: { actionable_live: [{ id: "l1", severity: "warn", scope: "live", text: "Live alert" }], stale_feeds: [{ id: "s1", scope: "system", text: "Stale feed", age_s: 900, ttl_s: 300 }], simulated_fixtures: [{ id: "f1", text: "Sim stress" }] } }, {}, "live"),
  { activeTab: "live" }
);

process.stdout.write(JSON.stringify({
  fleetLive, fleetEmpty, fleetTerm, fleetXss,
  f01Live, f01Empty, f01Term, f01Xss,
  wfGasLive, wfGasEmpty, wfGasTerm, wfGasXss,
  onboardPrime, onboardTerm, rateBoard, fvExplainer, esTerm, atDrawer,
  exports: {
    fleetJson1: IW.exportPanelData("fleet", fx.payload, "json").content,
    fleetJson2: IW.exportPanelData("fleet", fx.payload, "json").content,
    fleetCsv: IW.exportPanelData("fleet", fx.hostile, "csv").content,
    frontiersCsv: IW.exportPanelData("frontiers", fx.hostile, "csv").content,
    wfJson: WR.exportProfitWaterfallJson(fx.warroom),
    wfCsv: WR.exportProfitWaterfallCsv(fx.hostileWarroom),
    pubRatesCsv: ES.exportPublicRates({ usd_rate_map: { feed_backed: true, rows: [{ venue: "=SUM(A1:A2)", instrument: "SPX", tenor: "3m", borrow_apr_pct: 4.5 }] } }, "csv").content,
    adminDenied: AC.exportTenantsJson({ owner_only: false, tenants: [{ tenant_id: "t1", firm_name: "Acme" }] }),
    adminCsv: AC.exportTenantsCsv({ owner_only: true, tenants: [{ tenant_id: "t1", firm_name: "=CMD()", tier: "HEDGE_FUND", status: "ACTIVE", active_mrr_usd: 15000 }] }),
  },
}));
"""
    payload = {
        "fleet_live_audit": {
            "available": True,
            "data_origin": "real_pc_data",
            "paper_shadow_only": True,
            "live_order_capable": False,
            "rust_hot_path": {"active_rust_kernels_count": 13, "total_kernels_count": 13, "p50_us": 18.4, "p95_us": 42.1, "p99_us": 115.0, "parity_verified": True},
            "standalone_fleet": {"total_bots_expected": 11, "disarmed_bots_verified": 11, "bots": [{"bot_id": "mev_bot", "present": True, "armed_default_safe": True, "rust_p50_us": 14.2}]},
        },
        "kill_status": {"zero_cap_bots": {"total": 11, "halted_count": 1, "global_halt_active": False, "bots": {"mev_bot": {"halt_active": True, "state": "halted"}}}},
        "missed_frontiers_f01_f08": {
            "available": True,
            "paper_shadow_only": True,
            "live_order_capable": False,
            "frontiers": [
                {"id": "F01", "built": True, "causal_proof_passed": True, "real_data_backtested": True, "oos_net_sharpe": 1.42, "edge_status": "PRE_HOLDOUT_SHADOW"},
                {"id": "F02", "built": True, "causal_proof_passed": True, "real_data_backtested": False, "edge_status": "SYNTHETIC_ONLY"},
            ],
        },
    }
    hostile = copy.deepcopy(payload)
    hostile["missed_frontiers_f01_f08"]["frontiers"][0]["title"] = HOSTILE_XSS
    hostile["missed_frontiers_f01_f08"]["frontiers"][0]["blocker"] = f"=HYPERLINK({RAW_ADDR40})"
    hostile["kill_status"]["zero_cap_bots"]["bots"]["mev_bot"]["host_profile"] = f"=CMD() {RAW_ADDR40}"

    warroom = {
        "pnl_waterfall": {
            "start_equity": 100000, "price_alpha": 1200, "funding_carry": 450, "spread_capture": 150,
            "maker_rebates": 80, "taker_fees": -120, "slippage_impact": -60, "financing_borrow": -40,
            "end_equity": 101660, "paper_shadow_only": True, "live_order_capable": False,
        },
        "gas_watchdog": {
            "chains": [
                {"id": "hyperevm", "balance_native": 0.45, "min_gas_floor_native": 0.15},
                {"id": "sui", "balance_native": 0.40, "min_gas_floor_native": 1.00},
                {"id": "solana", "balance_native": 0.30, "min_gas_floor_native": 0.25},
            ],
        },
    }
    hostile_wr = copy.deepcopy(warroom)
    hostile_wr["gas_watchdog"]["chains"][0]["name"] = HOSTILE_XSS
    hostile_wr["gas_watchdog"]["chains"][0]["symbol"] = "+EVIL()"

    fx_path = tmp_path / "fx.json"
    fx_path.write_text(json.dumps({"payload": payload, "hostile": hostile, "warroom": warroom, "hostileWarroom": hostile_wr}), encoding="utf-8")
    js_path = tmp_path / "run_v23.js"
    js_path.write_text(script, encoding="utf-8")
    files = [str(V2 / name) for name in ("intel_workbench.js", "war_room_viz.js", "frontier_viz.js", "edition_studio.js", "alert_triage.js", "admin_console.js")]
    proc = subprocess.run([NODE, str(js_path), json.dumps(files), str(fx_path)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    res = json.loads(proc.stdout)

    # 1. 11/11 Zero-Cap Bot Fleet & Rust µs panel
    assert res["fleetLive"].count('data-v23-bot="') == 11
    assert 'data-provenance-badge="PAPER"' in res["fleetLive"]
    assert "18.4 µs" in res["fleetLive"] and "42.1 µs" in res["fleetLive"] and "115 µs" in res["fleetLive"]
    assert 'data-v23-empty-state="fleet"' in res["fleetEmpty"]
    assert 'data-v23-fleet-rust-panel="firewalled"' in res["fleetTerm"]
    _assert_xss_clean(res["fleetXss"])

    # 2. F01-F08 Real-Lake Certification truth table
    assert res["f01Live"].count('data-v23-frontier="F0') == 8
    assert "REAL-LAKE OOS" in res["f01Live"] and "SYNTHETIC ONLY" in res["f01Live"]
    assert 'data-provenance-badge="PAPER"' in res["f01Live"]
    assert 'data-provenance-badge="SIMULATED"' in res["f01Live"]
    assert 'data-provenance-badge="OFFLINE"' in res["f01Live"]
    assert 'data-v23-empty-state="frontiers"' in res["f01Empty"]
    assert 'data-v23-frontiers-truth="firewalled"' in res["f01Term"]
    _assert_xss_clean(res["f01Xss"])

    # 3. Unified Profit Waterfall & Gas-Floor Watchdog card
    assert 'data-v23-profit-gas-card="1"' in res["wfGasLive"]
    assert "Residual $0.00 Verified" in res["wfGasLive"]
    assert "1 BELOW GAS FLOOR" in res["wfGasLive"]
    assert 'data-v23-empty-state="waterfall"' in res["wfGasEmpty"]
    assert 'data-v23-profit-gas-card="firewalled"' in res["wfGasTerm"]
    _assert_xss_clean(res["wfGasXss"])

    # 4. Onboarding + Provenance badges across Rate Map, Frontier, Edition Studio, Alert Triage
    assert 'data-v23-onboarding="1"' in res["onboardPrime"] and 'data-v23-onboarding="1"' in res["onboardTerm"]
    assert 'data-provenance-badge="' in res["rateBoard"]
    assert 'data-provenance-badge="SIMULATED"' in res["fvExplainer"]
    assert 'data-provenance-badge="LIVE"' in res["esTerm"]
    assert 'data-provenance-badge="LIVE"' in res["atDrawer"]

    # 5. Deterministic, formula-safe, secret-scrubbed JSON/CSV exports
    exp = res["exports"]
    assert exp["fleetJson1"] == exp["fleetJson2"]
    assert RAW_ADDR40 not in exp["fleetCsv"] and "'=CMD()" in exp["fleetCsv"]
    assert RAW_ADDR40 not in exp["frontiersCsv"] and "'=HYPERLINK(" in exp["frontiersCsv"]
    assert json.loads(exp["wfJson"])["waterfall"]["reconciled"] is True
    assert "'+EVIL()" in exp["wfCsv"]
    assert "'=SUM(A1:A2)" in exp["pubRatesCsv"]
    assert json.loads(exp["adminDenied"])["ok"] is False
    assert "'=CMD()" in exp["adminCsv"]


def test_playwright_v23_panels_zero_overflow_across_3_viewports_and_3_themes(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")

    app_css = (V2 / "app.css").read_text(encoding="utf-8")
    wow_css = (V2 / "wow_skin.css").read_text(encoding="utf-8")
    fos_css = (V2 / "frontier_os.css").read_text(encoding="utf-8")
    iw_js = (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    wr_js = (V2 / "war_room_viz.js").read_text(encoding="utf-8")

    # Serve locally via ephemeral HTTP server with strict CSP 'self'
    import http.server
    import threading

    page_html = (
        '<!doctype html><html lang="en" data-theme="apex-ember"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<link rel="icon" href="data:,">'
        '<link rel="stylesheet" href="/app.css"><link rel="stylesheet" href="/wow_skin.css"><link rel="stylesheet" href="/frontier_os.css">'
        '</head><body data-edition="prime" data-theme="apex-ember"><main class="main" id="mount" style="max-width:1400px;margin:0 auto;padding:12px;"></main>'
        '<script src="/intel_workbench.js"></script><script src="/war_room_viz.js"></script><script src="/boot.js"></script></body></html>'
    )
    boot_js = (
        'document.addEventListener("DOMContentLoaded", function () {'
        '  var m = document.getElementById("mount");'
        '  var IW = window.ApexIntelWorkbench, WR = window.ApexWarRoom;'
        '  m.innerHTML ='
        '    IW.renderZeroCapFleetRustPanelHtml({}, { edition: "prime" }) +'
        '    WR.renderProfitWaterfallGasWatchdogHtml({ pnl_waterfall: { start_equity: 50000, price_alpha: 500, funding_carry: 200, spread_capture: 50, maker_rebates: 20, taker_fees: -40, slippage_impact: -15, financing_borrow: -10, end_equity: 50705, paper_shadow_only: true, live_order_capable: false }, gas_watchdog: { chains: [{ id: "hyperevm", balance_native: 0.5, min_gas_floor_native: 0.15 }, { id: "sui", balance_native: 0.4, min_gas_floor_native: 1.0 }] } }, { theme: document.documentElement.dataset.theme }) +'
        '    IW.renderFrontiersCertificationTruthTableHtml({}, { edition: "prime" }) +'
        '    IW.renderZeroAccountOnboardingHtml({ edition: "prime" });'
        '});'
    )
    assets = {
        "/": ("text/html; charset=utf-8", page_html.encode("utf-8")),
        "/app.css": ("text/css; charset=utf-8", app_css.encode("utf-8")),
        "/wow_skin.css": ("text/css; charset=utf-8", wow_css.encode("utf-8")),
        "/frontier_os.css": ("text/css; charset=utf-8", fos_css.encode("utf-8")),
        "/intel_workbench.js": ("text/javascript; charset=utf-8", iw_js.encode("utf-8")),
        "/war_room_viz.js": ("text/javascript; charset=utf-8", wr_js.encode("utf-8")),
        "/boot.js": ("text/javascript; charset=utf-8", boot_js.encode("utf-8")),
    }
    csp = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; object-src 'none'; frame-ancestors 'none'"
    static_root = (ROOT / "apex" / "app" / "static").resolve()
    v2_root = V2.resolve()

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            return

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if path in assets:
                ctype, body = assets[path]
            else:
                rel = path.lstrip("/")
                cand = None
                for base in (v2_root, static_root):
                    try:
                        p = (base / rel).resolve()
                        p.relative_to(base)
                        if p.is_file():
                            cand = p
                            break
                    except Exception:
                        continue
                if cand is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                ext = cand.suffix.lower()
                ctype = (
                    "font/woff2" if ext == ".woff2"
                    else "image/svg+xml" if ext == ".svg"
                    else "text/css; charset=utf-8" if ext == ".css"
                    else "application/octet-stream"
                )
                body = cand.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", csp)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                viewports = (
                    ("1440x900", {"width": 1440, "height": 900}),
                    ("1280x800", {"width": 1280, "height": 800}),
                    ("390x844", {"width": 390, "height": 844}),
                )
                themes = ("apex-ember", "bloomberg-amber", "obsidian-acid")
                for vp_label, vp in viewports:
                    ctx = browser.new_context(viewport=vp)
                    page = ctx.new_page()
                    errors: List[str] = []
                    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
                    page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
                    page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
                    page.wait_for_selector('[data-v23-fleet-rust-panel="1"]', state="visible", timeout=10000)
                    page.wait_for_selector('[data-v23-profit-gas-card="1"]', state="visible", timeout=10000)
                    page.wait_for_selector('[data-v23-frontiers-truth="1"]', state="visible", timeout=10000)
                    page.wait_for_selector('[data-v23-onboarding="1"]', state="visible", timeout=10000)

                    for theme in themes:
                        page.evaluate("(t) => { document.documentElement.dataset.theme = t; document.body.dataset.theme = t; }", theme)
                        overflow = page.evaluate("() => Math.ceil(document.documentElement.scrollWidth - document.documentElement.clientWidth)")
                        assert overflow <= 0, f"Horizontal overflow {overflow}px at {vp_label} theme={theme}"
                        badges = page.locator("[data-provenance-badge]").count()
                        assert badges >= 12, f"Expected >= 12 provenance badges, got {badges}"
                    assert errors == [], f"Console/page errors at {vp_label}: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_wave49_s6a_security_audit_and_lane_a_invariants():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and len(report["findings"]) == 0, report["findings"][:5]
    owned = [
        "apex/app/stream.py",
        "apex/app/kill_status.py",
        "apex/app/phone_diag.py",
        "apex/ops/__init__.py",
        "apex/ops/telegram_kill_bridge.py",
        "apex/app/static/v2/live.js",
        "apex/app/static/v2/intel_workbench.js",
        "apex/app/static/v2/frontier_viz.js",
        "apex/app/static/v2/war_room_viz.js",
        "apex/app/static/v2/admin_console.js",
        "apex/app/static/v2/edition_studio.js",
        "apex/app/static/v2/alert_triage.js",
        "apex/app/static/v2/wow_skin.css",
        "apex/app/static/v2/frontier_os.css",
        "tests/test_wave49_s6a_sse_telegram_ui_v23.py",
    ]
    verdict = LG.evaluate_paths(owned)
    assert verdict["verdict"] == "PASS_LANE_A" and verdict["lane_b_files"] == []
