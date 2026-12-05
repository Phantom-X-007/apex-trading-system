"""W62 phone kill switch: replay watermark hygiene (H-1), disk-full HALT fallback (H-2) and live-loop flags from /halt all (E1).

Every test here fails on the pre-W62 code:
  H-1  a watermark written under another bot token (or > 6 days old) swallowed the owner's commands, and seeded getUpdates
       with a foreign offset that would confirm (drop) this bot's pending /halt;
  H-2  a full disk made the HALT write raise, so no HALT existed at all, although an empty flag needs no data block;
  E1   /halt all and /flatten all never reached the live loops' own HALT/FLATTEN flags.
The phone never lifts a halt and never writes ARMED; those invariants are asserted alongside.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Any, Mapping

import pytest

from apex import telegram_killswitch_bot as tg
from apex.ops import telegram_kill_bridge as bridge

T0_S = 1_796_000_000
OWNER_CHAT = 900_123_456
BOT_ID = 7_000_111
TOKEN = f"{BOT_ID}:AAunit-test-secret-part-never-logged"
FOREIGN_BOT_ID = 5_555_444
DAY_S = 86_400


def _upd(uid: int, text: str, *, date_s: int = T0_S - 2) -> dict[str, Any]:
    return {"update_id": uid, "message": {"message_id": uid, "chat": {"id": OWNER_CHAT, "type": "private"},
                                          "from": {"id": OWNER_CHAT}, "date": date_s, "text": text}}


def _write_json(path: Path, doc: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _audit(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []


def _bot(root: Path, monkeypatch: pytest.MonkeyPatch, transport: Any = None) -> tg.TelegramKillSwitchBot:
    monkeypatch.delenv(tg.BOT_TOKEN_ENV_VAR, raising=False)
    return tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=root, owner_chat_id=OWNER_CHAT, bot_token=TOKEN), transport=transport)


def _bridge(root: Path, transport: Any = None) -> bridge.TelegramKillBridge:
    return bridge.TelegramKillBridge(bridge.BridgeConfig(root=root, owner_chat_id=OWNER_CHAT, bot_token=TOKEN), transport=transport)


def _bot_replay(root: Path) -> Path:
    return root / "state" / "paper" / "telegram_killswitch" / "replay_state.json"


def _bridge_replay(root: Path) -> Path:
    return root / "state" / "paper" / "telegram_kill_bridge" / "replay_state.json"


def _recording_transport(seen: list[int]):
    def transport(method: str, payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
        if method == "getUpdates":
            seen.append(int(payload["offset"]))
            return {"ok": True, "result": []}
        return {"ok": True, "result": {"message_id": 1}}
    return transport


# ===================================================================================== H-1 replay watermark hygiene
@pytest.mark.parametrize("stored_bot_id, age_s, reason", [
    (FOREIGN_BOT_ID, 60, "BOT_ID_CHANGED"),          # another bot token's ids say nothing about this bot's
    (None, 60, "BOT_ID_CHANGED"),                    # pre-W62 file: no bot id recorded
    (BOT_ID, 7 * DAY_S, "WATERMARK_EXPIRED"),        # Telegram restarts ids at random after a week without updates
])
def test_h1_bot_untrusted_watermark_is_reset_and_audited(tmp_path, monkeypatch, stored_bot_id, age_s, reason):
    _write_json(_bot_replay(tmp_path), {"last_update_id": 10**9, "bot_id": stored_bot_id, "updated_at_s": T0_S - age_s})
    bot = _bot(tmp_path, monkeypatch)
    res = bot.handle_update(_upd(5, "/status"), now_s=T0_S)
    assert res.ok is True and res.code != "REPLAY_UPDATE_ID", res
    resets = [a for a in _audit(tmp_path / "state" / "paper" / "telegram_killswitch" / "audit.jsonl")
              if a.get("code") == "REPLAY_WATERMARK_RESET"]
    assert resets and resets[0]["reason"] == reason and resets[0]["last_update_id"] == 10**9
    doc = json.loads(_bot_replay(tmp_path).read_text(encoding="utf-8"))
    assert doc["last_update_id"] == 5 and doc["bot_id"] == BOT_ID and doc["updated_at_s"] == T0_S
    assert "secret" not in _bot_replay(tmp_path).read_text(encoding="utf-8")    # only the numeric id, never the token's secret


def test_h1_bot_fresh_own_watermark_still_refuses_every_replayed_non_halt_command(tmp_path, monkeypatch):
    _write_json(_bot_replay(tmp_path), {"last_update_id": 100, "bot_id": BOT_ID, "updated_at_s": T0_S - 5 * DAY_S})
    bot = _bot(tmp_path, monkeypatch)
    for text in ("/status", "/pnl", "/arm"):
        assert bot.handle_update(_upd(100, text), now_s=T0_S).code == "REPLAY_UPDATE_ID", text
    res = bot.handle_update(_upd(99, "/halt all"), now_s=T0_S)                 # a replayed /halt re-asserts the halt
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN"
    assert json.loads(_bot_replay(tmp_path).read_text(encoding="utf-8"))["last_update_id"] == 100
    assert list(tmp_path.rglob("ARMED")) == []


@pytest.mark.parametrize("stored_bot_id, age_s", [(FOREIGN_BOT_ID, 60), (BOT_ID, 7 * DAY_S)])
def test_h1_bot_get_updates_offset_never_seeded_from_foreign_or_stale_watermarks(tmp_path, monkeypatch, stored_bot_id, age_s):
    _write_json(_bot_replay(tmp_path), {"last_update_id": 10**9, "bot_id": stored_bot_id, "updated_at_s": T0_S - age_s})
    _write_json(tmp_path / "state" / "paper" / "telegram_killswitch" / "poll_offset.json",
                {"next_offset": 10**9 + 1, "bot_id": stored_bot_id, "updated_at_s": T0_S - age_s})
    seen: list[int] = []
    bot = _bot(tmp_path, monkeypatch, transport=_recording_transport(seen))
    bot.poll_once(now_s=T0_S)
    assert seen == [0]                     # a foreign high offset would confirm (drop) this bot's pending /halt


def test_h1_bot_get_updates_offset_still_seeded_from_own_fresh_watermark(tmp_path, monkeypatch):
    _write_json(_bot_replay(tmp_path), {"last_update_id": 41, "bot_id": BOT_ID, "updated_at_s": T0_S - 60})
    _write_json(tmp_path / "state" / "paper" / "telegram_killswitch" / "poll_offset.json",
                {"next_offset": 50, "bot_id": BOT_ID, "updated_at_s": T0_S - 60})
    seen: list[int] = []
    bot = _bot(tmp_path, monkeypatch, transport=_recording_transport(seen))
    bot.poll_once(now_s=T0_S)
    assert seen == [50]


@pytest.mark.parametrize("stored_bot_id, age_s, reason", [
    (FOREIGN_BOT_ID, 60, "BOT_ID_CHANGED"), (None, 60, "BOT_ID_CHANGED"), (BOT_ID, 7 * DAY_S, "WATERMARK_EXPIRED")])
def test_h1_bridge_untrusted_watermark_is_reset_and_never_seeds_the_offset(tmp_path, stored_bot_id, age_s, reason):
    _write_json(_bridge_replay(tmp_path), {"last_update_id": 10**9, "bot_id": stored_bot_id, "updated_at_s": T0_S - age_s})
    seen: list[int] = []
    b = _bridge(tmp_path, transport=_recording_transport(seen))
    b.poll_once(now_s=T0_S)
    assert seen == [0]
    res = b.handle_update(_upd(5, "/status"), now_s=T0_S)
    assert res.ok is True and res.code == "STATUS_OK", res
    resets = [a for a in _audit(tmp_path / "state" / "paper" / "telegram_kill_bridge" / "audit.jsonl")
              if a.get("code") == "REPLAY_WATERMARK_RESET"]
    assert resets and resets[0]["reason"] == reason
    doc = json.loads(_bridge_replay(tmp_path).read_text(encoding="utf-8"))
    assert doc["last_update_id"] == 5 and doc["bot_id"] == BOT_ID and doc["updated_at_s"] == T0_S


def test_h1_bridge_replayed_risk_reduction_is_exempt_but_status_is_not(tmp_path):
    b = _bridge(tmp_path)
    assert b.handle_update(_upd(30, "/status"), now_s=T0_S).code == "STATUS_OK"
    for text in ("/halt", "/flatten", "/kill_bots"):
        res = b.handle_update(_upd(30, text), now_s=T0_S)
        assert res.ok is True and res.code != "REPLAY_UPDATE_ID", (text, res)
    assert b.handle_update(_upd(30, "/status"), now_s=T0_S).code == "REPLAY_UPDATE_ID"
    assert b.handle_update(_upd(29, "/unhalt"), now_s=T0_S).code == "REPLAY_UPDATE_ID"
    assert json.loads(_bridge_replay(tmp_path).read_text(encoding="utf-8"))["last_update_id"] == 30
    seen: list[int] = []
    _bridge(tmp_path, transport=_recording_transport(seen)).poll_once(now_s=T0_S)
    assert seen == [31]                                                      # own fresh watermark still seeds the offset


# ===================================================================================== H-2 disk full: HALT still lands, empty
def _disk_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every data write fails with ENOSPC; creating an empty file (a directory entry only) still works, as on a full disk."""
    def no_space(_fd: int, data: bytes) -> int:
        if data:
            raise OSError(errno.ENOSPC, "No space left on device")
        return 0
    monkeypatch.setattr(os, "write", no_space)


def test_h2_bot_disk_full_halt_all_still_creates_global_halt(tmp_path, monkeypatch):
    bot = _bot(tmp_path, monkeypatch)
    with monkeypatch.context() as m:
        _disk_full(m)
        res = bot.handle_update(_upd(7, "/halt all"), now_s=T0_S)
    gh = tmp_path / "state" / "paper" / "GLOBAL_HALT"
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN", res
    assert gh.is_file() and gh.stat().st_size == 0
    assert (tmp_path / "state" / "paper" / "desks" / "trend" / "HALT").is_file()
    assert list(tmp_path.rglob("ARMED")) == []


def test_h2_bot_never_reports_a_halt_that_did_not_happen(tmp_path, monkeypatch):
    bot = _bot(tmp_path, monkeypatch)
    with monkeypatch.context() as m:
        _disk_full(m)
        m.setattr(tg, "_create_empty_flag", lambda _p: False)
        with pytest.raises(OSError):
            bot.handle_update(_upd(8, "/halt all"), now_s=T0_S)
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()


def test_h2_create_empty_flag_keeps_an_existing_flag_and_its_reason(tmp_path):
    for mod in (tg, bridge):
        p = tmp_path / mod.__name__.rsplit(".", 1)[-1] / "HALT"
        p.parent.mkdir(parents=True)
        p.write_text('{"why":"breaker"}', encoding="utf-8")
        assert mod._create_empty_flag(p) is True and p.read_text(encoding="utf-8") == '{"why":"breaker"}'
        fresh = p.parent / "sub" / "FLATTEN"
        assert mod._create_empty_flag(fresh) is True and fresh.is_file() and fresh.stat().st_size == 0


@pytest.mark.parametrize("text, flags", [
    ("/halt", ["GLOBAL_HALT"]),
    ("/flatten", ["GLOBAL_HALT", "GLOBAL_FLATTEN"]),
    ("/kill_bots", ["GLOBAL_HALT"]),
    ("/halt carry_exec", None),
])
def test_h2_bridge_disk_full_still_creates_the_flags(tmp_path, monkeypatch, text, flags):
    b = _bridge(tmp_path)
    with monkeypatch.context() as m:
        _disk_full(m)
        res = b.handle_update(_upd(9, text), now_s=T0_S)
    assert res.ok is True, res
    paper = tmp_path / "state" / "paper"
    for name in flags or []:
        assert (paper / name).is_file() and (paper / name).stat().st_size == 0, name
    for rel in res.written_paths:
        assert (tmp_path / rel).is_file(), rel
    assert res.written_paths and list(tmp_path.rglob("ARMED")) == []


def test_h2_bridge_never_reports_a_halt_that_did_not_happen(tmp_path, monkeypatch):
    b = _bridge(tmp_path)
    with monkeypatch.context() as m:
        _disk_full(m)
        m.setattr(bridge, "_create_empty_flag", lambda _p: False)
        with pytest.raises(OSError):
            b.handle_update(_upd(10, "/halt all"), now_s=T0_S)
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()


# ===================================================================================== E1 live loops' own flags
MAINNET_HALT = Path("state/mainnet/HALT")
MAINNET_FLATTEN = Path("state/mainnet/book/FLATTEN")
PAIR_HALT = Path("state/bn_hl_pair/production/HALT")
CARRY_HALT = Path("state/carry_live/production/HALT")
CARRY_FLATTEN = Path("state/carry_live/production/FLATTEN")


def _deploy(root: Path, *dirs: str) -> None:
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)


def test_e1_allowlist_is_exactly_the_five_live_flags_and_never_armed(tmp_path):
    assert set(bridge.LIVE_HALT_FLAGS.values()) | set(bridge.LIVE_FLATTEN_FLAGS.values()) == {
        MAINNET_HALT.as_posix(), MAINNET_FLATTEN.as_posix(), PAIR_HALT.as_posix(), CARRY_HALT.as_posix(), CARRY_FLATTEN.as_posix()}
    for bad in ("state/mainnet/ARMED", "state/bn_hl_pair/production/ARMED", "state/carry_live/production/ARMED", "state/mainnet/../mainnet/HALT", "state/paper/HALT"):
        with pytest.raises(bridge.BridgeError):
            bridge._safe_live_flag_path(tmp_path, bad)


def test_e1_halt_all_creates_live_halts_only_where_the_loop_exists(tmp_path):
    _deploy(tmp_path, "state/mainnet/book", "state/bn_hl_pair/production")
    res = _bridge(tmp_path).handle_update(_upd(20, "/halt all"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN", res
    assert (tmp_path / MAINNET_HALT).is_file() and (tmp_path / PAIR_HALT).is_file()
    assert not (tmp_path / MAINNET_FLATTEN).exists()                     # a HALT never flattens the book
    assert MAINNET_HALT.as_posix() in res.written_paths and PAIR_HALT.as_posix() in res.written_paths
    assert res.details["live_flags"] == {MAINNET_HALT.as_posix(): "WROTE", PAIR_HALT.as_posix(): "WROTE",
                                         CARRY_HALT.as_posix(): "NOT_DEPLOYED"}
    assert "Live loops halted here" in (res.reply_text or "")
    assert list(tmp_path.rglob("ARMED")) == []


def test_e1_halt_all_on_a_host_without_live_loops_creates_nothing_outside_paper(tmp_path):
    res = _bridge(tmp_path).handle_update(_upd(21, "/halt all"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN"
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["paper"]   # no mainnet / bn_hl_pair folder conjured
    assert set(res.details["live_flags"].values()) == {"NOT_DEPLOYED"}
    assert bridge.GLOBAL_HALT_SCOPE_NOTE in (res.reply_text or "")     # W66: GLOBAL_HALT holds mainnet, so the reply says so
    assert "NOT halted: HL mainnet loop" not in (res.reply_text or "")


def test_e1_partial_deploy_halts_mainnet_and_leaves_the_missing_pair_folder_alone(tmp_path):
    _deploy(tmp_path, "state/mainnet")
    res = _bridge(tmp_path).handle_update(_upd(22, "/flatten all"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_FLATTEN_WRITTEN", res
    assert (tmp_path / MAINNET_HALT).is_file()
    assert not (tmp_path / MAINNET_FLATTEN).exists() and not (tmp_path / "state" / "mainnet" / "book").exists()
    assert not (tmp_path / "state" / "bn_hl_pair").exists()
    assert res.details["live_flags"] == {MAINNET_FLATTEN.as_posix(): "NOT_DEPLOYED", CARRY_FLATTEN.as_posix(): "NOT_DEPLOYED",
                                         MAINNET_HALT.as_posix(): "WROTE", PAIR_HALT.as_posix(): "NOT_DEPLOYED",
                                         CARRY_HALT.as_posix(): "NOT_DEPLOYED"}
    assert not (tmp_path / "state" / "carry_live").exists()


def test_e1_flatten_all_creates_book_flatten_and_live_halts(tmp_path):
    _deploy(tmp_path, "state/mainnet/book", "state/bn_hl_pair/production")
    res = _bridge(tmp_path).handle_update(_upd(23, "/flatten all"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_FLATTEN_WRITTEN", res
    for rel in (MAINNET_FLATTEN, MAINNET_HALT, PAIR_HALT):
        assert (tmp_path / rel).is_file() and rel.as_posix() in res.written_paths, rel
    assert json.loads((tmp_path / MAINNET_FLATTEN).read_text(encoding="utf-8"))["update_id"] == 23
    assert list(tmp_path.rglob("ARMED")) == []


def test_e1_existing_live_flags_and_armed_are_preserved_and_never_lifted(tmp_path):
    _deploy(tmp_path, "state/mainnet/book", "state/bn_hl_pair/production")
    (tmp_path / MAINNET_HALT).write_text('{"why":"breaker trip"}', encoding="utf-8")
    armed = tmp_path / "state" / "mainnet" / "ARMED"
    armed.write_text("owner-armed", encoding="utf-8")
    b = _bridge(tmp_path)
    res = b.handle_update(_upd(24, "/halt all"), now_s=T0_S)
    assert res.ok is True and res.details["live_flags"][MAINNET_HALT.as_posix()] == "PRESERVED"
    assert (tmp_path / MAINNET_HALT).read_text(encoding="utf-8") == '{"why":"breaker trip"}'
    assert armed.read_text(encoding="utf-8") == "owner-armed"            # the phone never writes, moves or removes ARMED
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("ARMED")) == ["state/mainnet/ARMED"]
    for text in ("/unhalt", "/resume", "/clear_halt"):
        out = b.handle_update(_upd(25 + ("/unhalt", "/resume", "/clear_halt").index(text), text), now_s=T0_S)
        assert out.ok is False and out.code == "UNHALT_REQUIRES_LOCAL_OPERATOR"
    assert (tmp_path / MAINNET_HALT).is_file() and (tmp_path / PAIR_HALT).is_file()


def test_e1_halt_all_reaches_the_carry_live_runner_and_flatten_all_flattens_it(tmp_path):
    """The carry live runner (apex.carry_exec.live_runner) keeps HALT/FLATTEN under state/carry_live/production, not bn_hl_pair."""
    from apex.carry_exec import executor as CX
    from apex.carry_exec import live_runner as LR
    assert Path(LR.DEFAULT_STATE_DIRS[LR.LIVE_MAINNET_FULL]) / CX.HALT == CARRY_HALT
    assert Path(LR.DEFAULT_STATE_DIRS[LR.LIVE_MAINNET_CANARY]) / CX.FLATTEN == CARRY_FLATTEN
    _deploy(tmp_path, "state/carry_live/production")
    b = _bridge(tmp_path)
    res = b.handle_update(_upd(40, "/halt all"), now_s=T0_S)
    assert res.ok is True and res.details["live_flags"][CARRY_HALT.as_posix()] == "WROTE"
    assert (tmp_path / CARRY_HALT).is_file() and not (tmp_path / CARRY_FLATTEN).exists()      # a HALT never flattens
    res = b.handle_update(_upd(41, "/flatten all"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_FLATTEN_WRITTEN", res
    assert res.details["live_flags"][CARRY_FLATTEN.as_posix()] == "WROTE" and CARRY_FLATTEN.as_posix() in res.written_paths
    assert res.details["live_flags"][CARRY_HALT.as_posix()] == "PRESERVED"
    assert not (tmp_path / "state" / "mainnet").exists() and not (tmp_path / "state" / "bn_hl_pair").exists()
    assert list(tmp_path.rglob("ARMED")) == []


def test_e1_carry_live_paper_folder_is_never_written(tmp_path):
    _deploy(tmp_path, "state/carry_live/paper")
    res = _bridge(tmp_path).handle_update(_upd(42, "/flatten all"), now_s=T0_S)
    assert res.ok is True and res.details["live_flags"][CARRY_FLATTEN.as_posix()] == "NOT_DEPLOYED"
    assert sorted(p.name for p in (tmp_path / "state" / "carry_live").iterdir()) == ["paper"]
    assert list((tmp_path / "state" / "carry_live" / "paper").iterdir()) == []


def test_e1_targeted_halt_never_touches_live_flags(tmp_path):
    _deploy(tmp_path, "state/mainnet/book", "state/bn_hl_pair/production", "state/carry_live/production")
    res = _bridge(tmp_path).handle_update(_upd(30, "/halt carry_exec"), now_s=T0_S)
    assert res.ok is True and res.code == "TARGET_HALT_WRITTEN"
    for rel in (MAINNET_HALT, MAINNET_FLATTEN, PAIR_HALT, CARRY_HALT, CARRY_FLATTEN):
        assert not (tmp_path / rel).exists(), rel


def test_e1_a_failed_live_flag_is_reported_incomplete_never_halted(tmp_path, monkeypatch):
    _deploy(tmp_path, "state/mainnet/book", "state/bn_hl_pair/production")
    real = bridge._write_flag_preserve_existing

    def fail_pair(path: Path, payload: Mapping[str, Any]) -> str:
        if path.parent.name == "production":
            raise OSError(errno.EACCES, "read-only mount")
        return real(path, payload)

    monkeypatch.setattr(bridge, "_write_flag_preserve_existing", fail_pair)
    res = _bridge(tmp_path).handle_update(_upd(31, "/halt all"), now_s=T0_S)
    assert res.ok is False and res.code == "HALT_WRITE_FAILED"
    assert res.details["live_flags"][PAIR_HALT.as_posix()] == "FAILED" and PAIR_HALT.as_posix() not in res.written_paths
    assert "INCOMPLETE" in (res.reply_text or "") and (tmp_path / MAINNET_HALT).is_file()
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()       # everything else still halted
