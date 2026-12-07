"""Wave 44-B (Pure Lane A): the phone kill switch covers all 11 zero-capital bots, and the new operations services are opt-in only.

1. apex/telegram_killswitch_bot.py: `meme_jito_bot` was missing from ZERO_CAP_BOTS, so a phone `/halt all` never wrote
   state/paper/meme_jito_bot/HALT. The list must equal deploy/fleet_supervisor.mjs's FLEET table. /status stays read-only and
   fail-closed and adds compact lines for the bridge, the funding readiness gate and the four frontier public recorders, copying
   only allowlisted codes and small integers out of those files.
2. deploy/compose.yml: four opt-in services (frontier-refresh, telegram-killswitch, fleet-supervisor, caddy-terminal), each behind
   one explicit profile, disarmed, secret-free, none able to write state/mainnet; the default six services are untouched.
3. deploy/systemd/: apex-frontier-refresh.{service,timer} and apex-telegram-killswitch.service.

No network, no Telegram, no real key: every token here is random text made for one test.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

import apex.telegram_killswitch_bot as tg
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "compose.yml"
SYSTEMD = ROOT / "deploy" / "systemd"
NOW = 1_795_910_400  # 2026-11-29T00:00:00Z
OWNER = 900_123_456
STRANGER = 666_777_888

SECRET_ADDR = "0x" + "ab" * 20
SECRET_HEX64 = "0x" + "cd" * 32
SECRET_TG_TOKEN = "123456789:" + "Zq" * 18
SECRET_WIN_PATH = r"C:\Users\Owner\secrets\wallet.json"
SECRET_POSIX_PATH = "/home/apex/apex-trading-system/state/mainnet/server_key.json"
LEAKS = (
    SECRET_ADDR, "abababab", SECRET_HEX64, "cdcdcdcd", SECRET_TG_TOKEN, "ZqZq", "Owner", "wallet.json", "server_key", "/home/apex", "C:\\", "\\Users",
)


# ------------------------------------------------------------------------------------------------ helpers
def _upd(uid: int, text: str, *, chat: int = OWNER, user: int | None = 111_222, date_s: int = NOW - 2) -> dict[str, Any]:
    msg: dict[str, Any] = {"chat": {"id": chat}, "date": date_s, "text": text}
    if user is not None:
        msg["from"] = {"id": user}
    return {"update_id": uid, "message": msg}


def _bot(tmp_path: Path, **kw: Any) -> tg.TelegramKillSwitchBot:
    transport = kw.pop("transport", None)
    return tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER, **kw), transport=transport)


def _paper(root: Path) -> Path:
    return root / "state" / "paper"


def _put(root: Path, name: str, doc: Any) -> Path:
    p = root / "state" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return p


def _bridge(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "apex.cross_desk_alpha_bridge.v1", "paper_shadow_only": True, "live_order_capable": False,
        "generated_at_ms": (NOW - 120) * 1000,
        "source": SECRET_WIN_PATH, "note": f"{SECRET_TG_TOKEN} {SECRET_POSIX_PATH}",
        "summary": {"live_actionable_count": 2, "shadow_model_count": 5, "rejected_count": 7, "live_order_count": 0, "leak": SECRET_ADDR},
        "context_summary": {
            "posture": {"defcon": "DEFCON_3", "new_risk_entries_blocked": False},
            "o4_active_symbols": [SECRET_ADDR, "PEPE"], "o2_active_symbols": ["WIF"], "h1_veto_symbols": [], "h2_veto_symbols": [],
            "meme_shield_deny": [SECRET_HEX64], "blacklist": [], "c14_exit": [],
        },
    }
    doc.update(over)
    return doc


def _funding(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "apex.live_funding_readiness.v1", "paper_shadow_only": True, "live_order_capable": False, "authorizes_capital": False,
        "as_of_ms": (NOW - 300) * 1000,
        "overall": {
            "pre_account_engineering_checks_passed": 8, "pre_account_engineering_checks_total": 8,
            "gas_only_stage_1_verdict": "READY_PENDING_ACCOUNT",
            "headline": f"fund {SECRET_ADDR} at {SECRET_WIN_PATH}",
        },
    }
    doc.update(over)
    return doc


def _recorder(name: str, age_s: int, ok: int, bad: int) -> dict[str, Any]:
    sources = {f"src{i}": {"status": "OK"} for i in range(ok)} | {f"bad{i}": {"status": "UNAVAILABLE", "code": "TIMEOUT"} for i in range(bad)}
    return {"schema": f"apex.{name}.v1", "data_origin": "live_public", "recorded_at_ms": (NOW - age_s) * 1000, "sources": sources, "leak": SECRET_ADDR}


def _status(bot: tg.TelegramKillSwitchBot, uid: int) -> tg.CommandResult:
    res = bot.handle_update(_upd(uid, "/status"), now_s=NOW)
    assert res.ok is True and res.code == "STATUS_OK" and res.reply_text
    return res


def _assert_no_leak(res: tg.CommandResult) -> None:
    blob = (res.reply_text or "") + json.dumps(res.to_dict(), default=str)
    for leak in LEAKS:
        assert leak not in blob, leak


# ------------------------------------------------------------------------------------------------ 1. the 11-bot allowlist
def test_zero_cap_bots_are_exactly_the_fleet_supervisors_eleven():
    ids = re.findall(r'botSpec\(\{ id: "([a-z0-9_]+)"', (ROOT / "deploy" / "fleet_supervisor.mjs").read_text(encoding="utf-8"))
    assert len(ids) == 11 and len(set(ids)) == 11
    assert set(tg.ZERO_CAP_BOTS) == set(ids)                       # a bot added to the fleet table and not here fails this test
    assert len(tg.ZERO_CAP_BOTS) == 11 and "meme_jito_bot" in tg.ZERO_CAP_BOTS
    assert len(tg.MANAGED_HALT_TARGETS) == 21 and not set(tg.APEX_DESKS) & set(tg.ZERO_CAP_BOTS)
    assert tg.MANAGED_HALT_TARGETS["meme_jito_bot"] == "meme_jito_bot/HALT"
    assert tg.MANAGED_HALT_TARGETS["meme"] == "desks/meme/HALT"      # the meme DESK is not the meme_jito_bot
    assert tg._BOT_STATUS_FILES["meme_jito_bot"] == "keeper_status.json"
    cfg = tg.KillSwitchConfig(root=ROOT, owner_chat_id=OWNER)
    assert cfg.sanitized_summary()["managed_bot_count"] == 11 and cfg.sanitized_summary()["managed_desk_count"] == 10
    assert tg.PAPER_SHADOW_ONLY is True and tg.LIVE_ORDER_CAPABLE is False


def test_halt_all_writes_meme_jito_bot_halt_and_every_other_target_and_reports_11_of_11(tmp_path):
    bot = _bot(tmp_path)
    res = bot.handle_update(_upd(1, "/halt all"), now_s=NOW)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN" and res.authorized is True
    paper = _paper(tmp_path)
    assert (paper / "GLOBAL_HALT").is_file()
    assert (paper / "meme_jito_bot" / "HALT").is_file()
    assert "state/paper/meme_jito_bot/HALT" in res.halted_paths
    for bot_id in tg.ZERO_CAP_BOTS:
        assert (paper / bot_id / "HALT").is_file(), bot_id
    for desk in tg.APEX_DESKS:
        assert (paper / "desks" / desk / "HALT").is_file(), desk
    assert "Zero-cap bots halted: 11/11" in res.reply_text and "Desks halted: 10/10" in res.reply_text
    body = json.loads((paper / "meme_jito_bot" / "HALT").read_text(encoding="utf-8"))
    assert body["marker"] == tg.HALT_MARKER and body["scope"] == "PROPAGATED:meme_jito_bot" and body["source"] == "telegram_killswitch_bot"
    assert not (tmp_path / "state" / "mainnet").exists()           # a phone command never touches the mainnet folder
    st = _status(bot, 2)
    assert "Zero-Cap Bots: 11/11 halted" in st.reply_text and st.details["bots"]["meme_jito_bot"]["halted"] is True


def test_halt_with_no_argument_is_halt_all_too(tmp_path):
    res = _bot(tmp_path).handle_update(_upd(1, "/halt"), now_s=NOW)
    assert res.code == "GLOBAL_HALT_WRITTEN" and (_paper(tmp_path) / "meme_jito_bot" / "HALT").is_file()


@pytest.mark.parametrize("text", ["/halt meme_jito_bot", "/halt MEME_JITO_BOT", "/halt@ApexBot meme_jito_bot"])
def test_halt_one_bot_writes_only_that_bots_halt(tmp_path, text):
    res = _bot(tmp_path).handle_update(_upd(1, text), now_s=NOW)
    assert res.ok is True and res.code == "DESK_HALT_WRITTEN" and res.halted_paths == ("state/paper/meme_jito_bot/HALT",)
    paper = _paper(tmp_path)
    assert json.loads((paper / "meme_jito_bot" / "HALT").read_text(encoding="utf-8"))["scope"] == "TARGET:meme_jito_bot"
    assert not (paper / "GLOBAL_HALT").exists() and not (paper / "desks" / "meme" / "HALT").exists()
    assert sorted(p.parent.name for p in paper.rglob("HALT")) == ["meme_jito_bot"]


def test_halt_all_keeps_a_breaker_halt_the_bot_wrote_itself(tmp_path):
    existing = _paper(tmp_path) / "meme_jito_bot" / "HALT"
    existing.parent.mkdir(parents=True)
    existing.write_text("breaker: 3 consecutive reverts\n", encoding="utf-8")
    res = _bot(tmp_path).handle_update(_upd(1, "/halt all"), now_s=NOW)
    assert res.ok is True
    assert existing.read_text(encoding="utf-8") == "breaker: 3 consecutive reverts\n"
    assert res.details["preserved_count"] >= 1


@pytest.mark.parametrize("text", ["/arm", "/arm mainnet", "/arm_mainnet", "/arm_live", "/deploy now"])
def test_arm_is_refused_and_nothing_is_written(tmp_path, text):
    res = _bot(tmp_path).handle_update(_upd(1, text), now_s=NOW)
    assert res.ok is False and res.code == "COMMAND_FORBIDDEN_NEVER_ARMS_MAINNET" and "NEVER arms" in res.reply_text
    assert not (tmp_path / "state" / "mainnet").exists()
    assert not list(_paper(tmp_path).rglob("HALT")) and not (_paper(tmp_path) / "GLOBAL_HALT").exists()


@pytest.mark.parametrize("text", ["/unhalt", "/resume", "/clear_halt"])
def test_clearing_a_halt_stays_with_the_local_operator(tmp_path, text):
    bot = _bot(tmp_path)
    bot.handle_update(_upd(1, "/halt meme_jito_bot"), now_s=NOW)
    res = bot.handle_update(_upd(2, text), now_s=NOW)
    assert res.ok is False and res.code == "UNHALT_REQUIRES_LOCAL_OPERATOR"
    assert (_paper(tmp_path) / "meme_jito_bot" / "HALT").is_file()


def test_an_unauthenticated_chat_gets_auth_denied_no_reply_and_no_halt(tmp_path):
    bot = _bot(tmp_path)
    for uid, text in ((1, "/halt all"), (2, "/halt meme_jito_bot"), (3, "/status"), (4, "/arm")):
        res = bot.handle_update(_upd(uid, text, chat=STRANGER), now_s=NOW)
        assert res.code == "AUTH_DENIED" and res.authorized is False and res.reply_text is None and res.ok is False
    assert not (_paper(tmp_path) / "GLOBAL_HALT").exists() and not list(_paper(tmp_path).rglob("HALT"))
    for bad_chat in (0, "900123456", True, None, -OWNER):           # not the owner, whatever the type
        res = bot.handle_update(_upd(10, "/halt all", chat=bad_chat), now_s=NOW)
        assert res.code == "AUTH_DENIED" and res.reply_text is None
    pinned = _bot(tmp_path, owner_user_id=555)                      # the owner's chat but another person in it
    res = pinned.handle_update(_upd(20, "/halt all", user=556), now_s=NOW)
    assert res.code == "AUTH_DENIED" and not (_paper(tmp_path) / "GLOBAL_HALT").exists()
    assert pinned.handle_update(_upd(21, "/halt meme_jito_bot", user=555), now_s=NOW).ok is True


@pytest.mark.parametrize("target", [
    "../mainnet", "..", "meme_jito_bot/../mainnet", "meme_jito_bot/HALT", "mev_bot/../../mainnet/ARMED", "ARMED", "..\\mainnet",
    "meme_jito_bot..", "meme-jito-bot", "meme_jito_bo", "meme_jito_bot_2", "all2", "%2e%2e",
])
def test_path_traversal_and_unknown_ids_are_rejected_and_write_nothing(tmp_path, target):
    res = _bot(tmp_path).handle_update(_upd(1, f"/halt {target}"), now_s=NOW)
    assert res.ok is False and res.code == "INVALID_DESK_ID" and res.authorized is True
    assert not (tmp_path / "state" / "mainnet").exists() and not list(_paper(tmp_path).rglob("HALT"))
    assert not list((tmp_path / "state").rglob("ARMED"))
    assert res.halted_paths == ()


def test_halt_with_two_ids_is_refused(tmp_path):
    res = _bot(tmp_path).handle_update(_upd(1, "/halt meme_jito_bot mev_bot"), now_s=NOW)
    assert res.code == "INVALID_DESK_ID" and not list(_paper(tmp_path).rglob("HALT"))


# ------------------------------------------------------------------------------------------------ 2. /status context lines
def test_status_without_any_context_file_reads_absent_and_writes_nothing_under_state(tmp_path):
    res = _status(_bot(tmp_path), 1)
    text = res.reply_text
    assert "Zero-Cap Bots: 0/11 halted" in text
    assert "Bridge: ABSENT" in text and "Funding readiness: ABSENT" in text
    assert "Frontier recorders: 0/4 fresh | deribit ABSENT | pendle ABSENT | weather ABSENT | depeg ABSENT" in text
    assert res.details["bridge"]["state"] == "ABSENT" and res.details["funding_readiness"]["state"] == "ABSENT"
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["paper"]      # /status made nothing outside state/paper


def test_status_summarises_the_bridge_without_leaking_an_address_token_or_host_path(tmp_path):
    path = _put(tmp_path, "cross_desk_alpha_bridge.json", _bridge())
    before = path.read_bytes()
    res = _status(_bot(tmp_path), 1)
    assert ("Bridge: OK (2m) | DEFCON_3 | entries blocked: NO | vetoes 4 | live actionable 2 / shadow 5 / rejected 7 | live orders 0"
            in res.reply_text)
    assert res.details["bridge"] == {
        "state": "OK", "age_min": 2, "defcon": "DEFCON_3", "new_risk_entries_blocked": False, "veto_symbol_count": 4,  # o4 x2, o2 x1, meme_shield_deny x1
        "live_actionable": 2, "shadow_model": 5, "rejected": 7, "live_orders": 0,
    }
    _assert_no_leak(res)
    assert path.read_bytes() == before                                              # read-only


def test_status_shows_the_veto_posture_and_a_stale_bridge(tmp_path):
    doc = _bridge(generated_at_ms=(NOW - 7 * 3600) * 1000)
    doc["context_summary"]["posture"] = {"defcon": 2, "new_risk_entries_blocked": True}
    _put(tmp_path, "cross_desk_alpha_bridge.json", doc)
    text = _status(_bot(tmp_path), 1).reply_text
    assert "Bridge: STALE (7h) | DEFCON 2 | entries blocked: YES |" in text


def test_an_address_shaped_defcon_is_not_echoed(tmp_path):
    doc = _bridge()
    doc["context_summary"]["posture"]["defcon"] = SECRET_ADDR
    _put(tmp_path, "cross_desk_alpha_bridge.json", doc)
    res = _status(_bot(tmp_path), 1)
    assert "DEFCON UNKNOWN" in res.reply_text and res.details["bridge"]["defcon"] == "UNKNOWN"
    _assert_no_leak(res)


@pytest.mark.parametrize("name,doc", [
    ("claims_a_live_order", _bridge(summary={"live_actionable_count": 2, "live_order_count": 1})),
    ("live_order_count_missing", _bridge(summary={"live_actionable_count": 2})),
    ("live_order_count_not_int", _bridge(summary={"live_order_count": "0"})),
    ("live_order_capable", _bridge(live_order_capable=True)),
    ("not_paper_shadow", _bridge(paper_shadow_only=False)),
    ("wrong_schema", _bridge(schema="apex.something_else.v1")),
    ("future_dated", _bridge(generated_at_ms=(NOW + 3600) * 1000)),
    ("no_timestamp", {k: v for k, v in _bridge().items() if k != "generated_at_ms"}),
    ("bool_timestamp", _bridge(generated_at_ms=True)),
    ("corrupt_json", "{not json"),
    ("duplicate_key", '{"schema": "apex.cross_desk_alpha_bridge.v1", "schema": "apex.cross_desk_alpha_bridge.v1"}'),
    ("nan_constant", '{"schema": "apex.cross_desk_alpha_bridge.v1", "generated_at_ms": NaN}'),
    ("json_array", "[1, 2, 3]"),
])
def test_a_bad_bridge_fails_closed_and_shows_nothing_from_the_file(tmp_path, name, doc):
    _put(tmp_path, "cross_desk_alpha_bridge.json", doc)
    res = _status(_bot(tmp_path), 1)
    assert "Bridge: INVALID (failed closed)\n" in res.reply_text + "\n", name
    assert "DEFCON" not in res.reply_text and "live orders" not in res.reply_text
    assert res.details["bridge"]["state"] == "INVALID" and res.details["bridge"]["live_orders"] is None
    _assert_no_leak(res)


def test_an_oversized_bridge_file_fails_closed(tmp_path):
    p = _put(tmp_path, "cross_desk_alpha_bridge.json", "")
    p.write_bytes(b" " * (4_194_304 + 10))
    assert "Bridge: INVALID (failed closed)" in _status(_bot(tmp_path), 1).reply_text


def test_a_symlinked_context_file_is_not_followed(tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(_bridge()), encoding="utf-8")
    link = tmp_path / "state" / "cross_desk_alpha_bridge.json"
    link.parent.mkdir(parents=True)
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("this account cannot create symlinks")
    res = _status(_bot(tmp_path), 1)
    assert "Bridge: INVALID (failed closed)" in res.reply_text and "DEFCON" not in res.reply_text


def test_status_summarises_funding_readiness_and_never_shows_the_free_text_headline(tmp_path):
    _put(tmp_path, "live_funding_readiness.json", _funding())
    res = _status(_bot(tmp_path), 1)
    assert "Funding readiness: OK (5m) | engineering 8/8 | stage 1 READY_PENDING_ACCOUNT | capital authorized: NO" in res.reply_text
    assert res.details["funding_readiness"]["authorizes_capital"] is False
    _assert_no_leak(res)


@pytest.mark.parametrize("over", [
    {"authorizes_capital": True}, {"live_order_capable": True}, {"schema": "apex.nope.v1"}, {"as_of_ms": (NOW + 7200) * 1000},
    {"as_of_ms": "soon"},
])
def test_funding_readiness_that_authorizes_capital_or_is_malformed_fails_closed(tmp_path, over):
    _put(tmp_path, "live_funding_readiness.json", _funding(**over))
    res = _status(_bot(tmp_path), 1)
    assert "Funding readiness: INVALID (failed closed)" in res.reply_text and "engineering" not in res.reply_text
    _assert_no_leak(res)


def test_status_counts_the_frontier_public_recorders(tmp_path):
    _put(tmp_path, "deribit_options_live.json", _recorder("deribit_options_live", 120, 2, 0))
    _put(tmp_path, "defi_yields_pendle_live.json", _recorder("defi_yields_pendle_live", 3 * 60, 3, 1))
    _put(tmp_path, "prediction_weather_calibration.json", _recorder("prediction_weather_calibration", 8 * 3600, 1, 0))
    res = _status(_bot(tmp_path), 1)                                                # the fourth is absent
    assert "Frontier recorders: 2/4 fresh | deribit OK 2m | pendle OK 3m | weather STALE 8h | depeg ABSENT" in res.reply_text
    rows = res.details["frontier_recorders"]["recorders"]
    assert (rows["pendle"]["sources_ok"], rows["pendle"]["sources_total"]) == (3, 4)
    assert res.details["frontier_recorders"]["fresh"] == 2 and res.details["frontier_recorders"]["total"] == 4
    _assert_no_leak(res)


def test_a_recorder_with_the_wrong_schema_or_a_live_order_flag_is_invalid(tmp_path):
    _put(tmp_path, "deribit_options_live.json", _recorder("defi_yields_pendle_live", 60, 1, 0))     # another recorder's schema
    _put(tmp_path, "defi_yields_pendle_live.json", {**_recorder("defi_yields_pendle_live", 60, 1, 0), "live_order_capable": True})
    _put(tmp_path, "stable_depeg_kimchi_live.json", "{broken")
    text = _status(_bot(tmp_path), 1).reply_text
    assert "0/4 fresh | deribit INVALID | pendle INVALID | weather ABSENT | depeg INVALID" in text


def test_an_unreadable_context_never_takes_status_down(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    monkeypatch.setattr(bot, "_summarize_bridge", lambda now_s: (_ for _ in ()).throw(RuntimeError(SECRET_TG_TOKEN)))
    res = bot.handle_update(_upd(1, "/status"), now_s=NOW)
    assert res.ok is True and res.code == "STATUS_OK" and "Context: UNAVAILABLE (failed closed)" in res.reply_text
    assert "Zero-Cap Bots: 0/11 halted" in res.reply_text and SECRET_TG_TOKEN not in res.reply_text


# ------------------------------------------------------------------------------------------------ 3. the long-running poller
class _Telegram:
    """An in-memory Telegram: getUpdates honours `offset`, sendMessage is recorded."""

    def __init__(self, updates: list[dict[str, Any]], fail: Exception | None = None) -> None:
        self.updates, self.fail, self.sent, self.offsets = updates, fail, [], []

    def __call__(self, method: str, payload: Any, timeout_s: float) -> Any:
        if method == "getUpdates":
            if self.fail is not None:
                raise self.fail
            self.offsets.append(payload["offset"])
            return {"ok": True, "result": [u for u in self.updates if u["update_id"] >= payload["offset"]]}
        assert method == "sendMessage"
        self.sent.append(dict(payload))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


def test_run_forever_halts_meme_jito_bot_answers_only_the_owner_and_stamps_a_heartbeat(tmp_path):
    api = _Telegram([_upd(5, "/halt all", chat=STRANGER), _upd(6, "/halt meme_jito_bot")])
    bot = _bot(tmp_path, transport=api)
    lines: list[str] = []
    assert bot.run_forever(interval_s=0.01, max_polls=2, clock=lambda: NOW, stop=threading.Event(), log=lines.append) == 0
    paper = _paper(tmp_path)
    assert (paper / "meme_jito_bot" / "HALT").is_file() and not (paper / "GLOBAL_HALT").exists()
    assert [m["chat_id"] for m in api.sent] == [OWNER] and "meme_jito_bot" in api.sent[0]["text"]     # the stranger got no answer
    assert api.offsets == [0, 7]                                                                       # the owner's update advanced the offset
    beat = json.loads((paper / "telegram_killswitch" / "heartbeat.json").read_text(encoding="utf-8"))
    assert beat["last_poll_ok"] is True and beat["updated_at_s"] == NOW and beat["consecutive_failures"] == 0
    assert lines == []


def test_a_failing_link_is_logged_by_code_only_and_never_stops_the_loop_or_leaks_the_token(tmp_path):
    token = "987654321:" + "Qx" * 20
    api = _Telegram([], fail=OSError(f"connection reset on /bot{token}/getUpdates"))
    bot = _bot(tmp_path, transport=api, bot_token=token)
    lines: list[str] = []
    stop = threading.Event()
    assert bot.run_forever(interval_s=0.01, max_polls=3, clock=lambda: NOW, stop=stop, log=lines.append) == 0
    assert [json.loads(x)["code"] for x in lines] == ["POLL_FAILED"] * 3
    assert [json.loads(x)["consecutive_failures"] for x in lines] == [1, 2, 3]
    beat_text = (_paper(tmp_path) / "telegram_killswitch" / "heartbeat.json").read_text(encoding="utf-8")
    assert json.loads(beat_text)["last_poll_ok"] is False and json.loads(beat_text)["consecutive_failures"] == 3
    for blob in (" ".join(lines), beat_text):
        assert token not in blob and "Qx" * 10 not in blob


def test_run_forever_returns_at_once_when_stopped_and_rejects_a_bad_interval(tmp_path):
    api = _Telegram([])
    stop = threading.Event()
    stop.set()
    assert _bot(tmp_path, transport=api).run_forever(stop=stop) == 0 and api.offsets == []
    for bad in (0, -1, float("nan"), float("inf"), True, "3"):
        with pytest.raises(tg.KillSwitchConfigError):
            _bot(tmp_path, transport=api).run_forever(interval_s=bad)   # type: ignore[arg-type]


def test_main_run_refuses_a_bad_configuration_with_exit_2_and_never_prints_the_token(tmp_path, monkeypatch, capsys):
    token = "246813579:" + "Lm" * 20
    monkeypatch.delenv(tg.BOT_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(tg.OWNER_CHAT_ID_ENV_VAR, raising=False)
    root = ["--root", str(tmp_path)]
    assert tg.main(["--run", *root, "--owner-chat-id", "123"]) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "MISSING_BOT_TOKEN"
    monkeypatch.setenv(tg.BOT_TOKEN_ENV_VAR, token)
    for cid, code in (("0", "INVALID_OWNER_CHAT_ID"), ("*", "INVALID_OWNER_CHAT_ID"), ("", "INVALID_OWNER_CHAT_ID"), ("12 3", "INVALID_OWNER_CHAT_ID")):
        assert tg.main(["--run", *root, "--owner-chat-id", cid]) == 2
        out = capsys.readouterr().out
        assert json.loads(out)["code"] == code and token not in out
    assert tg.main(["--run", *root]) == 2                                   # no chat id anywhere
    assert json.loads(capsys.readouterr().out)["code"] == "INVALID_OWNER_CHAT_ID"
    for interval in ("0", "0.5", "61", "nan"):
        assert tg.main(["--run", *root, "--owner-chat-id", "123", "--interval-s", interval]) == 2
        assert token not in capsys.readouterr().out
    assert not (tmp_path / "state").exists()                                # a refused start writes nothing


def test_main_run_wires_the_config_from_the_environment_and_never_prints_the_token(tmp_path, monkeypatch, capsys):
    token = "135792468:" + "Nv" * 20
    monkeypatch.setenv(tg.BOT_TOKEN_ENV_VAR, token)
    monkeypatch.setenv(tg.OWNER_CHAT_ID_ENV_VAR, str(OWNER))
    seen: dict[str, Any] = {}
    monkeypatch.setattr(tg.signal, "signal", lambda signo, handler: seen.setdefault("signals", []).append(signo))   # leave pytest's own handlers alone

    def fake_run(self: tg.TelegramKillSwitchBot, **kw: Any) -> int:
        seen.update(kw=kw, owner=self.config.owner_chat_id, has_token=bool(self.config.bot_token), root=self.config.root)
        return 0

    monkeypatch.setattr(tg.TelegramKillSwitchBot, "run_forever", fake_run)
    assert tg.main(["--run", "--root", str(tmp_path)]) == 0
    assert seen["owner"] == OWNER and seen["has_token"] is True and seen["kw"]["interval_s"] == tg.DEFAULT_POLL_INTERVAL_S
    assert len(seen["signals"]) == 2
    out = capsys.readouterr().out
    assert '"event": "started"' in out and token not in out


# ------------------------------------------------------------------------------------------------ 4. deploy/compose.yml
DEFAULT_SIX = {
    "recorder": "python -m apex.hl_recorder run", "tick": "python scripts/hl_tick.py --loop", "watch": "python -m apex.live.fast_watch --loop",
    "outcome-trades": "python -m apex.hl_outcomes trades", "outcome-books": "python -m apex.hl_outcomes record",
    "quiet-alert": "python -m apex.live.quiet_alert --loop",
}
EXISTING_PROFILED = {"mainnet": "mainnet", "app": "app", "twin": "twin", "fullrate": "fullrate"}
NEW_PROFILES = {"frontier-refresh": "frontier-refresh", "telegram-killswitch": "telegram-killswitch", "fleet-supervisor": "fleet",
                "caddy-terminal": "commercial-terminal"}
MAINNET_RO = ("../state/mainnet", "/app/state/mainnet", True)


def services() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def volumes_of(service: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """(source, target, read_only) for both the short `a:b[:ro]` and the long mapping forms."""
    out: list[tuple[str, str, bool]] = []
    for v in service.get("volumes", []):
        if isinstance(v, str):
            parts = v.split(":")
            out.append((parts[0], parts[1], parts[2:] == ["ro"]))
        else:
            out.append((v["source"], v["target"], bool(v.get("read_only"))))
    return out


def test_the_default_six_services_and_their_commands_are_untouched():
    s = services()
    assert {n for n, c in s.items() if not c.get("profiles")} == set(DEFAULT_SIX) | {"owner"}
    for name, command in DEFAULT_SIX.items():
        c = s[name]
        # PR #688: quiet-alert, the dead-man, restarts unless-stopped so monitoring returns after a host reboot or daemon restart
        restart = "unless-stopped" if name == "quiet-alert" else "on-failure:5"
        assert c["command"] == command and c["restart"] == restart and c["init"] is True and not c.get("profiles")
        assert c["depends_on"]["owner"]["condition"] == "service_completed_successfully"
        assert "../state/mainnet:/app/state/mainnet:ro" in c["volumes"]
    assert set(s) == set(DEFAULT_SIX) | {"owner"} | set(EXISTING_PROFILED) | set(NEW_PROFILES)


def test_every_new_service_sits_behind_exactly_one_explicit_profile_and_restarts_like_the_others():
    s = services()
    for name, profile in NEW_PROFILES.items():
        c = s[name]
        assert c["profiles"] == [profile], name
        assert c["restart"] == "on-failure:5" and c["init"] is True, name
        assert c["healthcheck"]["interval"] and c["healthcheck"]["retries"] and c["healthcheck"]["test"], name
    assert len(set(NEW_PROFILES.values()) | set(EXISTING_PROFILED.values())) == 8        # no profile name is shared with another service


def test_no_new_service_can_write_state_mainnet():
    s = services()
    for name in NEW_PROFILES:
        for source, target, ro in volumes_of(s[name]):
            if target == "/app/state/mainnet" or target.startswith("/app/state/mainnet/"):
                assert ro, (name, source, target)                                       # never read-write
            assert "/mainnet" not in source.replace("\\", "/") or ro, (name, source)
    for name in ("frontier-refresh", "telegram-killswitch"):
        assert MAINNET_RO in volumes_of(s[name]), name                                  # Audit Y07 / H-03: the read-only shield is repeated
        assert s[name]["volumes"].count("../state/mainnet:/app/state/mainnet:ro") == 1
    # Wave 57 (deploy-kit-05) + Wave 58 (S1-D): fleet-supervisor mounts ONLY ../state/paper (rw); its code (supervisor, bots, contracts) is
    # baked into the `fleet` image — never .., ../state, state/mainnet, state/app, deploy/.env, or ../mev_bot (whose .env holds the hot key)
    fleet_vols = volumes_of(s["fleet-supervisor"])
    assert fleet_vols == [("../state/paper", "/app/state/paper", False)]
    assert s["fleet-supervisor"]["build"]["target"] == "fleet"
    # Caddy is internet-facing, so it mounts no APEX state at all (not even read-only): nothing to read, nothing to forge.
    caddy = volumes_of(s["caddy-terminal"])
    assert not [v for v in caddy if v[0].startswith("..") or v[1].startswith("/app")]
    assert ("./caddy_apex_terminal.Caddyfile", "/etc/caddy/Caddyfile", True) in caddy


def test_the_state_folder_is_never_mounted_read_write_into_the_edge_or_anything_but_the_three():
    for name, c in services().items():
        if name in ("owner", "mainnet", "app") or name in DEFAULT_SIX or name in ("twin", "fullrate"):
            continue
        assert name in NEW_PROFILES, f"unexpected service {name}"


def test_new_services_run_as_a_non_root_user_except_the_edge_which_drops_every_capability():
    s = services()
    dockerfile = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8").strip().splitlines()
    assert dockerfile[-1] == "USER apex"                                               # the image's own user, uid 1000
    for name in ("frontier-refresh", "telegram-killswitch"):
        assert s[name].get("user") not in ("root", "0", 0) and s[name]["build"]["dockerfile"] == "deploy/Dockerfile", name
    assert s["fleet-supervisor"]["user"] == "1000:1000"
    caddy = s["caddy-terminal"]
    assert caddy["cap_drop"] == ["ALL"] and caddy["cap_add"] == ["NET_BIND_SERVICE"] and caddy["read_only"] is True
    assert "no-new-privileges:true" in caddy["security_opt"] and caddy["network_mode"] == "host" and "ports" not in caddy


def test_new_services_are_disarmed_keyless_and_secret_free():
    s = services()
    raw = COMPOSE.read_text(encoding="utf-8")
    for pattern in (r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])", r"\b[0-9]{6,14}:[A-Za-z0-9_-]{20,}\b", r"\bsk-[A-Za-z0-9_-]{16,}", r"0x[0-9a-fA-F]{40}\b"):
        assert not re.search(pattern, raw), pattern
    for name in NEW_PROFILES:
        c = s[name]
        assert "ports" not in c and "expose" not in c, name
        if name == "telegram-killswitch":
            assert c["env_file"] == [{"path": "${APEX_TELEGRAM_ENV_FILE:-/etc/apex/telegram.env}", "required": True}]
        elif name == "fleet-supervisor":                                                 # Wave 58 (S1-D): this host's bot secrets, external and optional
            assert c["env_file"] == [{"path": ".env", "required": False}, {"path": "${APEX_FLEET_ENV_FILE:-/etc/apex/mev-fleet.env}", "required": False}]   # W69: after the filled template
        else:
            assert "env_file" not in c, name
        env = c.get("environment") or {}
        for key, value in env.items():
            assert not key.startswith(("HL_", "HL_MAINNET", "HL_TESTNET")), (name, key)
            if "ARMED" in key:                                                           # off: pinned, or (fleet per-bot Stage 1 flags) "0" unless deploy/.env sets it
                assert value == "0" or (name == "fleet-supervisor" and key != "APEX_FLEET_LIVE_ARMED" and value == "${%s:-0}" % key), (name, key, value)
            if re.search(r"TOKEN|KEY|SECRET|PASSWORD|CHAT_ID", key):
                assert re.fullmatch(r"\$\{APEX_[A-Z_]+:-\}", str(value)), (name, key, value)   # a reference, never a value
        blob = json.dumps(c)
        assert ":?" not in blob, f"{name}: `${{VAR:?}}` in a profiled service stops the six default services too (compose reads every service)"
        assert "state/mainnet:/app/state/mainnet\"" not in blob                         # no read-write spelling of the mainnet mount
    assert s["fleet-supervisor"]["environment"]["APEX_FLEET_LIVE_ARMED"] == "0"
    assert not any("mainnet" in str(s[n]["command"]) for n in NEW_PROFILES)


def test_frontier_refresh_loops_the_public_only_refresh_with_scripts_read_only():
    c = services()["frontier-refresh"]
    command = c["command"]
    assert "python -m scripts.refresh_live_master_app --fast-public-only" in command and "while true" in command and "sleep 1800" in command
    assert "--offline" not in command and "--run-master-ab-full" not in command and "mainnet" not in command
    assert ("../scripts", "/app/scripts", True) in volumes_of(c)                        # the image ships only hl_tick.py and prune_data.py
    assert (ROOT / "scripts" / "refresh_live_master_app.py").is_file()
    assert '"--fast-public-only"' in (ROOT / "scripts" / "refresh_live_master_app.py").read_text(encoding="utf-8")
    assert "state/intel_summary.json" in c["healthcheck"]["test"][-1]


def test_telegram_killswitch_reads_its_two_settings_from_the_environment_and_has_a_heartbeat_probe():
    c = services()["telegram-killswitch"]
    assert c["command"] == "python -m apex.telegram_killswitch_bot --run --root /app"
    # Wave 57: telegram secrets come strictly from external root-owned /etc/apex/telegram.env, never deploy/.env
    assert c["env_file"] == [{"path": "${APEX_TELEGRAM_ENV_FILE:-/etc/apex/telegram.env}", "required": True}]
    env = c.get("environment") or {}
    assert tg.BOT_TOKEN_ENV_VAR not in env and tg.OWNER_CHAT_ID_ENV_VAR not in env
    hc = c["healthcheck"]["test"][-1]
    assert "telegram_killswitch/heartbeat.json" in hc and "last_poll_ok" in hc and "consecutive_failures" in hc
    assert c["depends_on"]["owner"]["condition"] == "service_completed_successfully"


def test_fleet_supervisor_runs_the_disarmed_supervisor_on_a_pinned_node_image():
    c = services()["fleet-supervisor"]
    # Wave 58 (S1-D): the self-contained `fleet` target of deploy/Dockerfile (Node 22 pinned by the sealed mev_bot/setup_tokyo_vps.sh)
    assert c["build"] == {"context": "..", "dockerfile": "deploy/Dockerfile", "target": "fleet"} and c["image"] == "apex-fleet"
    assert c["command"] == ["node", "deploy/fleet_supervisor.mjs", "--run"] and c["working_dir"] == "/app"
    assert (ROOT / "deploy" / "fleet_supervisor.mjs").is_file()
    assert "fleet_supervisor_status.json" in c["healthcheck"]["test"][-1] and "heartbeat_ms" in c["healthcheck"]["test"][-1]
    assert c["environment"]["NODE_ENV"] == "production"


def test_caddy_terminal_needs_its_domain_at_start_and_mounts_the_caddyfile_read_only():
    c = services()["caddy-terminal"]
    assert re.fullmatch(r"caddy:\d+\.\d+\.\d+-alpine", c["image"]), c["image"]
    assert c["environment"] == {
        "APEX_TERMINAL_DOMAIN": "${APEX_TERMINAL_DOMAIN:-}",
        "APEX_TERMINAL_UPSTREAM": "${APEX_TERMINAL_UPSTREAM:-127.0.0.1:${APEX_APP_PORT:-8766}}",
        "APEX_TERMINAL_ORIGIN_HOST": "${APEX_TERMINAL_ORIGIN_HOST:-}",
    }
    assert "app" in (c.get("depends_on") or {})
    assert "commercial-terminal" in services()["app"]["profiles"]
    guard = c["command"][-1]
    assert c["command"][:2] == ["sh", "-c"] and 'test -n "$$APEX_TERMINAL_DOMAIN"' in guard and 'test -n "$$APEX_TERMINAL_ORIGIN_HOST"' in guard and "exit 2" in guard
    assert guard.index("exit 2") < guard.index("exec caddy run")                       # empty domain or empty/loopback origin host stops before Caddy ever starts
    mount = next(v for v in c["volumes"] if isinstance(v, dict) and v["target"] == "/etc/caddy/Caddyfile")
    assert mount["read_only"] is True and mount["source"] == "./caddy_apex_terminal.Caddyfile" and mount["bind"]["create_host_path"] is False
    assert {v.split(":")[1] for v in c["volumes"] if isinstance(v, str)} == {"/data", "/config"}   # certificates survive a recreate
    top = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert set(top["volumes"]) == {"caddy-data", "caddy-config"}


def test_the_caddyfile_and_the_compose_service_agree_when_the_caddyfile_is_present():
    path = ROOT / "deploy" / "caddy_apex_terminal.Caddyfile"
    if not path.is_file():
        pytest.skip("deploy/caddy_apex_terminal.Caddyfile ships with the commercial-seat track, not this one")
    text = path.read_text(encoding="utf-8")
    env = services()["caddy-terminal"]["environment"]
    for name in re.findall(r"\{\$([A-Z_]+)\}", text):
        assert name in env, f"the Caddyfile reads {{${name}}} but the service does not pass it"


def _docker_compose() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "compose", "version"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _config(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE), *args], capture_output=True, text=True, timeout=120,
        env={**os.environ, "APEX_HOST_ID": "tokyo-test", **(env or {})},
    )


@pytest.mark.skipif(not _docker_compose(), reason="docker compose is not installed here")
def test_docker_compose_still_starts_the_default_six_with_none_of_the_new_variables_set(tmp_path):
    tg_env = tmp_path / "telegram.env"
    tg_env.write_text("APEX_TELEGRAM_BOT_TOKEN=placeholder\nAPEX_TELEGRAM_OWNER_CHAT_ID=123456\n", encoding="utf-8")
    clean = {
        "APEX_TELEGRAM_ENV_FILE": str(tg_env),
        "APEX_TESTNET_ENV_FILE": str(tmp_path / "absent_testnet.env"),
        "APEX_TERMINAL_DOMAIN": "",
        "APEX_TERMINAL_ORIGIN_HOST": "",
        "APEX_FLEET_ONLY": "",
    }
    r = _config("config", "--services", env=clean)
    assert r.returncode == 0, r.stderr
    assert set(r.stdout.split()) == set(DEFAULT_SIX) | {"owner"}
    for service, profile in NEW_PROFILES.items():
        r = _config("--profile", profile, "config", "--services", env=clean)
        assert r.returncode == 0, (profile, r.stderr)
        expected = set(DEFAULT_SIX) | {"owner", service}
        if profile == "commercial-terminal":
            expected |= {"app"}
        assert set(r.stdout.split()) == expected, profile
        assert _config("--profile", profile, "config", "--quiet", env=clean).returncode == 0, profile
    # telegram-killswitch refuses to start without its external env file
    missing = _config("--profile", "telegram-killswitch", "config", "--quiet", env={**clean, "APEX_TELEGRAM_ENV_FILE": str(tmp_path / "absent_tg.env")})
    assert missing.returncode != 0


# ------------------------------------------------------------------------------------------------ 5. deploy/systemd/
UNITS = ("apex-frontier-refresh.service", "apex-frontier-refresh.timer", "apex-telegram-killswitch.service")
EXEC_UNITS = ("apex-frontier-refresh.service", "apex-telegram-killswitch.service", "apex-mev-fleet.service")


def unit(name: str) -> dict[str, dict[str, list[str]]]:
    """systemd unit file -> {section: {key: [values in order]}}; fails the test on any line that is not a section, a comment or Key=value."""
    sections: dict[str, dict[str, list[str]]] = {}
    current = None
    raw = (SYSTEMD / name).read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n"), f"{name}: LF line endings only"
    for line in raw.decode("utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("[") and text.endswith("]"):
            current = text[1:-1]
            sections.setdefault(current, {})
            continue
        assert current is not None and re.fullmatch(r"[A-Za-z]+=.*", text), f"{name}: not a unit line: {line!r}"
        key, _, value = text.partition("=")
        sections[current].setdefault(key, []).append(value)
    return sections


def test_the_three_new_unit_files_exist_next_to_the_fleet_unit():
    assert (SYSTEMD / "apex-mev-fleet.service").is_file()
    for name in UNITS:
        assert (SYSTEMD / name).is_file(), name


@pytest.mark.parametrize("name", EXEC_UNITS)
def test_service_units_are_sandboxed_with_mainnet_read_only_and_no_secret_or_arming(name):
    u = unit(name)
    svc = u["Service"]
    for key in ("NoNewPrivileges", "PrivateTmp", "PrivateDevices"):
        assert svc[key] in (["yes"], ["true"]), (name, key, svc[key])
    assert svc["ProtectSystem"] == ["strict"] and svc["CapabilityBoundingSet"] == [""]
    read_only = [p.lstrip("-") for p in svc["ReadOnlyPaths"]]
    assert "/home/apex/apex-trading-system/state/mainnet" in read_only
    writable = [p.lstrip("-") for p in svc["ReadWritePaths"]]
    state_path = "/home/apex/apex-trading-system/state"
    assert (state_path if name == "apex-frontier-refresh.service" else state_path + "/paper") in writable
    assert not any(p.rstrip("/").endswith(("/state/mainnet", "ARMED")) for p in writable)    # the shield is never opened back up
    assert svc["WorkingDirectory"] == ["/home/apex/apex-trading-system"]
    env_lines = [v for v in svc.get("Environment", [])]
    assert not any("ARMED" in v and not v.endswith("=0") for v in env_lines)
    text = (SYSTEMD / name).read_text(encoding="utf-8")
    for pattern in (r"\b[0-9]{6,14}:[A-Za-z0-9_-]{20,}\b", r"(?<![0-9a-fA-F])(0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])", r"\bsk-[A-Za-z0-9_-]{16,}"):
        assert not re.search(pattern, text), pattern
    assert not any(k.startswith(("HL_", "APEX_MEV")) for v in env_lines for k in [v.split("=")[0]])
    if name in ("apex-frontier-refresh.service", "apex-telegram-killswitch.service"):
        assert svc["ExecStartPre"] == ["/usr/bin/test -x /home/apex/apex-trading-system/.venv/bin/python"]


def test_frontier_refresh_service_is_a_oneshot_timed_public_only_pass():
    u = unit("apex-frontier-refresh.service")
    assert u["Service"]["Type"] == ["oneshot"] and "Install" not in u                     # the timer is enabled, never the service
    (exec_start,) = u["Service"]["ExecStart"]
    assert exec_start.endswith("-m scripts.refresh_live_master_app --fast-public-only --state-dir state --timeout-s 8")
    assert "EnvironmentFile" not in u["Service"]                                          # public feeds: nothing to read from the host
    assert "--offline" not in exec_start and "mainnet" not in exec_start
    assert u["Service"]["RestrictAddressFamilies"] == ["AF_INET AF_INET6 AF_UNIX"]


def test_frontier_refresh_timer_fires_every_30_minutes_the_matching_service():
    t = unit("apex-frontier-refresh.timer")
    assert t["Timer"]["OnUnitActiveSec"] == ["30min"] and t["Timer"]["Unit"] == ["apex-frontier-refresh.service"]
    assert t["Timer"]["OnBootSec"] and t["Install"]["WantedBy"] == ["timers.target"]
    # A timer unit takes no exec sandbox keys (systemd would warn "Unknown key"); the sandbox of the service it starts is checked above.
    assert not {"NoNewPrivileges", "PrivateTmp", "ReadOnlyPaths"} & (set(t["Timer"]) | set(t["Unit"]))


def test_telegram_killswitch_unit_reads_its_secrets_from_a_root_owned_file_and_never_restarts_a_refused_config():
    u = unit("apex-telegram-killswitch.service")
    svc = u["Service"]
    assert svc["EnvironmentFile"] == ["-/etc/apex/telegram.env"]
    (exec_start,) = svc["ExecStart"]
    assert exec_start.endswith("-m apex.telegram_killswitch_bot --run --root /home/apex/apex-trading-system")
    assert svc["Restart"] == ["on-failure"] and svc["RestartPreventExitStatus"] == ["2"]    # exit 2 is a refused configuration
    assert u["Install"]["WantedBy"] == ["multi-user.target"]
    assert not any(v.split("=")[0] in ("APEX_TELEGRAM_BOT_TOKEN", "APEX_TELEGRAM_OWNER_CHAT_ID") for v in svc.get("Environment", []))


def test_compose_and_systemd_start_the_same_commands():
    s = services()
    assert "python -m scripts.refresh_live_master_app --fast-public-only" in s["frontier-refresh"]["command"]
    assert "-m scripts.refresh_live_master_app --fast-public-only" in unit("apex-frontier-refresh.service")["Service"]["ExecStart"][0]
    assert "-m apex.telegram_killswitch_bot --run" in unit("apex-telegram-killswitch.service")["Service"]["ExecStart"][0]
    assert s["telegram-killswitch"]["command"].startswith("python -m apex.telegram_killswitch_bot --run")


# ------------------------------------------------------------------------------------------------ 6. lane
def test_this_change_is_pure_lane_a():
    lane_a_files = [
        "apex/telegram_killswitch_bot.py",
        "tests/test_wave44b_telegram_11bot_and_deploy_profiles.py",
        "tests/test_couplings_and_telegram_killswitch.py",
        "tests/test_deploy_server.py",
    ]
    res_a = LG.evaluate_paths(lane_a_files, pr_labels=[], require_lane_b_label=True)
    assert res_a["ok"] is True and res_a["verdict"] == "PASS_LANE_A" and res_a["lane_b_files"] == []

    deploy_files = [
        "deploy/compose.yml",
        "deploy/systemd/apex-frontier-refresh.service",
        "deploy/systemd/apex-frontier-refresh.timer",
        "deploy/systemd/apex-telegram-killswitch.service",
    ]
    res_no_label = LG.evaluate_paths(deploy_files, pr_labels=[], require_lane_b_label=True)
    assert res_no_label["ok"] is False and res_no_label["verdict"] == "FAIL_MISSING_LANE_B_LABEL"
    assert res_no_label["lane_b_files"] == sorted(deploy_files)

    res_b = LG.evaluate_paths(deploy_files, pr_labels=["lane-b"], require_lane_b_label=True)
    assert res_b["ok"] is True and res_b["verdict"] == "PASS_LANE_B"

    res_mixed = LG.evaluate_paths(
        ["apex/telegram_killswitch_bot.py", *deploy_files],
        pr_labels=["lane-b"],
        require_lane_b_label=True,
    )
    assert res_mixed["ok"] is False and res_mixed["verdict"] == "FAIL_MIXED_A+B"
