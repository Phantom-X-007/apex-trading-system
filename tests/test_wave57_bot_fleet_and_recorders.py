"""Wave 57 Batch A4 (Pure Lane A) regression tests:
- kill_status carry_exec isolation from paper HALT/FLATTEN (server-security-02)
- explicit HALT scope disclaimer in Telegram kill bridge & kill-switch bot (server-security-01)
- Telegram kill-switch poll offset separation, stale/future /halt bypass, write order +
  supervisor mirror upgrade, honest per-class counts, is_file(), single-target breaker
  preservation (bot-fleet-01, 02, 03, 09, 10)
- Data recorders: hl_recorder error channel & per-IP comment, gzip zlib/UTF-8 resilience,
  truncated gzip tail salvage/rotation on append, hl_status alerts & zero-byte snap guard
  (data-recorders-03, 04, 08, 09)
- GROUND_TRUTH.md ctx clock domain & Lean-Pro / Zero-Cap runbook alignment
  (bot-fleet-06, golive-readiness-10)
"""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
from typing import Any, Mapping

import pandas as pd
import pytest

from apex import hl_recorder, hl_status, tape_io, telegram_killswitch_bot as tg, vault_book, venue_recorder, wallet_book
from apex.app import kill_status as ks
from apex.fund import paper_ideas
from apex.ops import telegram_kill_bridge as bridge

ROOT = Path(__file__).resolve().parent.parent
T0_S = 1_796_000_000
OWNER_CHAT = 900_123_456
DISCLAIMER = (
    "NOT halted: HL mainnet loop, hl_core_exec runners, bn_hl_pair carry executor. "
    "Use Control Center HALT/FLATTEN or state/mainnet/HALT."
)


def _upd(
    uid: int,
    text: str,
    *,
    chat_id: int = OWNER_CHAT,
    date_s: int = T0_S - 2,
) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": uid,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id},
            "date": date_s,
            "text": text,
        },
    }


# ---------------------------------------------------------------------------
# 1. server-security-02: kill_status carry_exec isolation from paper HALT
# ---------------------------------------------------------------------------
def test_01_carry_exec_halt_does_not_inherit_paper_halt_or_flatten(tmp_path: Path):
    # Paper HALTs written by Telegram /halt all must NOT falsely report live carry_exec as halted.
    (tmp_path / "state" / "paper").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "paper" / "GLOBAL_HALT").write_text("telegram\n", encoding="utf-8")
    ce_paper = tmp_path / "state" / "paper" / "carry_exec"
    ce_paper.mkdir(parents=True, exist_ok=True)
    (ce_paper / "HALT").write_text("telegram\n", encoding="utf-8")
    (ce_paper / "FLATTEN").write_text("telegram\n", encoding="utf-8")

    now = pd.Timestamp("2026-12-02 12:00:00", tz="UTC")
    snap = ks.snapshot(tmp_path, now=now)
    ce = snap["carry_exec"]
    assert ce["halt_active"] is False
    assert ce["flatten_active"] is False
    assert ce["state"] == "disarmed"
    assert ce["production"]["halt"]["active"] is False
    assert ce["production"]["flatten"]["active"] is False
    assert ce["production"]["state"] == "disarmed"
    assert ce["testnet"]["halt"]["active"] is False
    assert ce["testnet"]["state"] == "disarmed"
    # Paper flags remain visible as separate fields
    assert ce["paper_halt_active"] is True
    assert ce["paper_flatten_active"] is True

    # Real production carry_exec HALT flips carry_exec halt_active & state cleanly
    prod_dir = tmp_path / "state" / "bn_hl_pair" / "production"
    prod_dir.mkdir(parents=True, exist_ok=True)
    (prod_dir / "HALT").write_text("operator\n", encoding="utf-8")

    snap2 = ks.snapshot(tmp_path, now=now)
    ce2 = snap2["carry_exec"]
    assert ce2["halt_active"] is True
    assert ce2["flatten_active"] is False
    assert ce2["state"] == "halted"
    assert ce2["production"]["halt"]["active"] is True
    assert ce2["production"]["state"] == "halted"
    assert ce2["testnet"]["halt"]["active"] is False
    assert ce2["testnet"]["state"] == "disarmed"


# ---------------------------------------------------------------------------
# 2. server-security-01: explicit scope disclaimer in bridge & bot /halt
# ---------------------------------------------------------------------------
def test_02_scope_disclaimer_present_in_bridge_and_bot_halt_replies(tmp_path: Path):
    # Bot /halt all and /halt <target>
    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path / "bot", owner_chat_id=OWNER_CHAT))
    r_all = bot.handle_update(_upd(1, "/halt all"), now_s=T0_S)
    r_one = bot.handle_update(_upd(2, "/halt mev_bot"), now_s=T0_S)
    # W66 (after #665): /halt all writes GLOBAL_HALT, which holds the HL mainnet loop, so its reply no longer says it is NOT halted
    assert r_all.ok is True and tg.GLOBAL_HALT_SCOPE_NOTE in (r_all.reply_text or "")
    assert "NOT halted: HL mainnet loop" not in (r_all.reply_text or "")
    assert "HL mainnet loop on this host: HELD by GLOBAL_HALT" in (r_all.reply_text or "")
    assert "delete state/paper/GLOBAL_HALT" in (r_all.reply_text or "")
    assert r_one.ok is True and DISCLAIMER in (r_one.reply_text or "")      # a single desk's /halt leaves mainnet alone

    # Bridge /halt all and /halt <target>
    b_root = tmp_path / "bridge"
    b = bridge.TelegramKillBridge(
        bridge.BridgeConfig(root=b_root, owner_chat_id=OWNER_CHAT, bot_token="unit-test-bridge-token"),
        transport=lambda _m, _p, _t: {"ok": True, "result": {"message_id": 1}},
    )
    br_all = b.handle_update(_upd(1, "/halt all"), now_s=T0_S)
    br_one = b.handle_update(_upd(2, "/halt mev_bot"), now_s=T0_S)
    assert br_all.ok is True and bridge.GLOBAL_HALT_SCOPE_NOTE in (br_all.reply_text or "")   # no live loop folder here
    assert "NOT halted: HL mainnet loop" not in (br_all.reply_text or "")
    assert br_one.ok is True and DISCLAIMER in (br_one.reply_text or "")


# ---------------------------------------------------------------------------
# 3. bot-fleet-01: separate poll offset advances on denied/stale/malformed,
#    never advances past unhandled OSError so /halt retries
# ---------------------------------------------------------------------------
def test_03_poll_offset_advances_on_denied_stale_malformed_without_stalling(tmp_path: Path):
    seen_offsets: list[int] = []
    batches = [
        [
            _upd(50, "/halt all", chat_id=666_666),          # unauthorized
            _upd(51, "/status", date_s=T0_S - 600),          # stale non-halt
            {"update_id": 52, "edited_message": {}},         # unsupported/malformed
        ],
        [
            _upd(53, "/status"),                             # valid owner command
        ],
        [],
    ]
    idx = 0

    def transport(method: str, payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
        nonlocal idx
        if method == "getUpdates":
            seen_offsets.append(int(payload["offset"]))
            out = batches[idx] if idx < len(batches) else []
            idx += 1
            return {"ok": True, "result": out}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 1}}
        raise AssertionError(method)

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT), transport=transport)
    r1 = bot.poll_once(now_s=T0_S)
    assert [r.code for r in r1] == ["AUTH_DENIED", "STALE_MESSAGE", "UNSUPPORTED_UPDATE_TYPE"]
    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()

    # Second poll must advance past 50, 51, 52 (offset == 53) instead of stalling at 0
    r2 = bot.poll_once(now_s=T0_S)
    assert seen_offsets[:2] == [0, 53]
    assert len(r2) == 1 and r2[0].ok is True and r2[0].code == "STATUS_OK"

    bot.poll_once(now_s=T0_S)
    assert seen_offsets[2] == 54


def test_04_poll_offset_does_not_advance_on_unhandled_global_halt_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen_offsets: list[int] = []
    updates_by_poll = [
        [_upd(10, "/status"), _upd(11, "/halt all")],
        [_upd(11, "/halt all")],
        [],
    ]
    poll_idx = 0

    def transport(method: str, payload: Mapping[str, Any], _timeout: float) -> Mapping[str, Any]:
        nonlocal poll_idx
        if method == "getUpdates":
            seen_offsets.append(int(payload["offset"]))
            out = updates_by_poll[poll_idx]
            poll_idx += 1
            return {"ok": True, "result": out}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 1}}
        raise AssertionError(method)

    real_atomic_write = tg._atomic_write_json
    fail_once = {"armed": True}

    def flaky_atomic_write(path: Path, payload: Mapping[str, Any]) -> None:
        if path.name == "GLOBAL_HALT" and fail_once["armed"]:
            fail_once["armed"] = False
            raise OSError("transient disk full on GLOBAL_HALT")
        real_atomic_write(path, payload)

    monkeypatch.setattr(tg, "_atomic_write_json", flaky_atomic_write)
    # W62 H-2: the empty-file fallback must fail too for the write to stay unhandled (a full disk now still gets an empty HALT)
    real_empty = tg._create_empty_flag
    empty_fail_once = {"armed": True}

    def flaky_empty(path: Path) -> bool:
        if path.name == "GLOBAL_HALT" and empty_fail_once["armed"]:
            empty_fail_once["armed"] = False
            return False
        return real_empty(path)

    monkeypatch.setattr(tg, "_create_empty_flag", flaky_empty)

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT), transport=transport)
    with pytest.raises(OSError, match="transient disk full"):
        bot.poll_once(now_s=T0_S)

    assert not (tmp_path / "state" / "paper" / "GLOBAL_HALT").exists()

    # Next poll starts at offset=11 (past update 10, retrying failed update 11)
    r2 = bot.poll_once(now_s=T0_S)
    assert seen_offsets[:2] == [0, 11]
    assert len(r2) == 1 and r2[0].ok is True and r2[0].code == "GLOBAL_HALT_WRITTEN"
    assert (tmp_path / "state" / "paper" / "GLOBAL_HALT").is_file()

    bot.poll_once(now_s=T0_S)
    assert seen_offsets[2] == 12


# ---------------------------------------------------------------------------
# 4. bot-fleet-02: stale/future /halt bypass with age_s in reply & audit
# ---------------------------------------------------------------------------
def test_05_stale_and_future_halt_bypass_freshness_with_age_s_and_replay_guard(tmp_path: Path):
    bot = tg.TelegramKillSwitchBot(
        tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT, max_message_age_s=120)
    )
    # Unauthorized stale /halt is STILL denied
    unauth = bot.handle_update(_upd(1, "/halt all", chat_id=555, date_s=T0_S - 500), now_s=T0_S)
    assert unauth.code == "AUTH_DENIED" and unauth.ok is False

    # Owner stale/future non-/halt commands still rejected
    assert bot.handle_update(_upd(2, "/status", date_s=T0_S - 300), now_s=T0_S).code == "STALE_MESSAGE"
    assert bot.handle_update(_upd(3, "/status", date_s=T0_S + 60), now_s=T0_S).code == "FUTURE_MESSAGE"

    # Owner stale /halt all executes and logs age_s in both reply and audit.jsonl
    res_stale = bot.handle_update(_upd(4, "/halt all", date_s=T0_S - 300), now_s=T0_S)
    assert res_stale.ok is True and res_stale.code == "GLOBAL_HALT_WRITTEN"
    assert res_stale.details["age_s"] == 300
    assert "300s" in (res_stale.reply_text or "")

    # W62 H-1: replaying update_id=4 as /halt re-asserts the halt; as any other command it is still rejected
    replay = bot.handle_update(_upd(4, "/halt all", date_s=T0_S - 300), now_s=T0_S)
    assert replay.ok is True and replay.code == "GLOBAL_HALT_WRITTEN"
    replay_status = bot.handle_update(_upd(4, "/status"), now_s=T0_S)
    assert replay_status.ok is False and replay_status.code == "REPLAY_UPDATE_ID"

    # Owner future-dated targeted /halt executes with negative age_s
    res_future = bot.handle_update(_upd(5, "/halt mev_bot", date_s=T0_S + 60), now_s=T0_S)
    assert res_future.ok is True and res_future.details["age_s"] == -60
    assert "-60s" in (res_future.reply_text or "")

    audit_lines = [
        json.loads(line)
        for line in (tmp_path / "state" / "paper" / "telegram_killswitch" / "audit.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    halt_audits = [a for a in audit_lines if str(a.get("command", "")).startswith("/halt")]
    assert any(a.get("update_id") == 4 and a.get("age_s") == 300 for a in halt_audits)
    assert any(a.get("update_id") == 5 and a.get("age_s") == -60 for a in halt_audits)


# ---------------------------------------------------------------------------
# 5. bot-fleet-03: per-target HALTs before GLOBAL_HALT + mirror upgrade
# ---------------------------------------------------------------------------
def test_06_per_target_halts_written_before_global_halt_and_supervisor_mirror_upgraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paper = tmp_path / "state" / "paper"
    # Pre-seed 3 distinct existing HALT kinds:
    # 1) Fleet supervisor GLOBAL_HALT mirror -> MUST be upgraded to Telegram payload
    mev_halt = paper / "mev_bot" / "HALT"
    mev_halt.parent.mkdir(parents=True, exist_ok=True)
    mev_halt.write_text("APEX_FLEET_GLOBAL_HALT 2026-12-01T00:00:00Z pid=99 reason=mirror\n", encoding="utf-8")
    # 2) Fleet supervisor GAS_FLOOR HALT -> MUST be preserved
    sol_halt = paper / "sol_jito_bot" / "HALT"
    sol_halt.parent.mkdir(parents=True, exist_ok=True)
    sol_halt.write_text("APEX_FLEET_GAS_FLOOR_HALT 2026-12-01T00:00:00Z pid=99 reason=GAS_FLOOR_BREACHED:SOL\n", encoding="utf-8")
    # 3) Bot breaker JSON HALT -> MUST be preserved
    sui_halt = paper / "sui_mev_bot" / "HALT"
    sui_halt.parent.mkdir(parents=True, exist_ok=True)
    sui_halt.write_text('{"reason":"SUI_BREAKER_TRIPPED"}\n', encoding="utf-8")

    targets_present_at_global_write: list[bool] = []
    real_atomic = tg._atomic_write_json

    def spy_atomic(path: Path, payload: Mapping[str, Any]) -> None:
        if path.name == "GLOBAL_HALT":
            targets_present_at_global_write.extend(
                (paper / rel).is_file() for rel in tg.MANAGED_HALT_TARGETS.values()
            )
        real_atomic(path, payload)

    monkeypatch.setattr(tg, "_atomic_write_json", spy_atomic)

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    res = bot.handle_update(_upd(1, "/halt all"), now_s=T0_S)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN"
    # Every single managed target HALT existed BEFORE GLOBAL_HALT was written!
    assert len(targets_present_at_global_write) == len(tg.MANAGED_HALT_TARGETS)
    assert all(targets_present_at_global_write)

    # Mirror marker upgraded to Telegram JSON payload
    upgraded = json.loads(mev_halt.read_text(encoding="utf-8"))
    assert upgraded["source"] == "telegram_killswitch_bot"
    assert upgraded["scope"] == "PROPAGATED:mev_bot"

    # Gas-floor HALT & breaker HALT preserved intact
    assert sol_halt.read_text(encoding="utf-8").startswith("APEX_FLEET_GAS_FLOOR_HALT")
    assert "SUI_BREAKER_TRIPPED" in sui_halt.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 6. bot-fleet-09: honest per-class counts, GLOBAL_HALT_PARTIAL, is_file()
# ---------------------------------------------------------------------------
def test_07_halt_all_reports_partial_and_honest_counts_when_halt_path_is_directory(tmp_path: Path):
    paper = tmp_path / "state" / "paper"
    # Place directories at two HALT paths so is_file() rejects them instead of falsely succeeding
    (paper / "mev_bot" / "HALT").mkdir(parents=True, exist_ok=True)
    (paper / "desks" / "meme" / "HALT").mkdir(parents=True, exist_ok=True)

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    res = bot.handle_update(_upd(1, "/halt all"), now_s=T0_S)
    assert res.ok is False
    assert res.code == "GLOBAL_HALT_PARTIAL"
    assert (paper / "GLOBAL_HALT").is_file()
    assert res.details["desks_halted"] == len(tg.APEX_DESKS) - 1
    assert res.details["bots_halted"] == len(tg.ZERO_CAP_BOTS) - 1
    assert set(res.details["failed_targets"]) == {"mev_bot", "meme"}
    reply = res.reply_text or ""
    assert f"Desks halted: {len(tg.APEX_DESKS) - 1}/{len(tg.APEX_DESKS)}" in reply
    assert f"Zero-cap bots halted: {len(tg.ZERO_CAP_BOTS) - 1}/{len(tg.ZERO_CAP_BOTS)}" in reply
    assert "FAILED: mev_bot" in reply
    assert "FAILED: meme" in reply


# ---------------------------------------------------------------------------
# 7. bot-fleet-10: single-target /halt preserves breaker HALT
# ---------------------------------------------------------------------------
def test_08_single_target_halt_preserves_breaker_and_upgrades_supervisor_mirror(tmp_path: Path):
    paper = tmp_path / "state" / "paper"
    mev_halt = paper / "mev_bot" / "HALT"
    mev_halt.parent.mkdir(parents=True, exist_ok=True)
    mev_halt.write_text('{"reason":"REVERT_GAS_BREAKER"}\n', encoding="utf-8")

    sol_halt = paper / "sol_jito_bot" / "HALT"
    sol_halt.parent.mkdir(parents=True, exist_ok=True)
    sol_halt.write_text("APEX_FLEET_GLOBAL_HALT 2026-12-01T00:00:00Z pid=9 reason=mirror\n", encoding="utf-8")

    bot = tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=tmp_path, owner_chat_id=OWNER_CHAT))
    r_breaker = bot.handle_update(_upd(1, "/halt mev_bot"), now_s=T0_S)
    assert r_breaker.ok is True
    assert r_breaker.code == "DESK_HALT_ALREADY_PRESENT"
    assert r_breaker.details["existing_preserved"] is True
    assert "existing HALT preserved" in (r_breaker.reply_text or "")
    assert "REVERT_GAS_BREAKER" in mev_halt.read_text(encoding="utf-8")

    r_mirror = bot.handle_update(_upd(2, "/halt sol_jito_bot"), now_s=T0_S)
    assert r_mirror.ok is True
    assert r_mirror.code == "DESK_HALT_WRITTEN"
    assert json.loads(sol_halt.read_text(encoding="utf-8"))["source"] == "telegram_killswitch_bot"


# ---------------------------------------------------------------------------
# 8. Data Recorders: error channel, per-IP comment, gzip resilience & salvage
# ---------------------------------------------------------------------------
def test_09_hl_recorder_error_channel_raises_and_comment_is_per_ip(tmp_path: Path):
    rec = hl_recorder.Recorder(hl_recorder.Tape(tmp_path))
    with pytest.raises(ValueError, match="venue error: Already subscribed"):
        rec.handle({"channel": "error", "data": "Already subscribed: trades BTC"})

    src = (ROOT / "apex" / "hl_recorder.py").read_text(encoding="utf-8")
    assert "limit per IP" in src
    assert "limit per address" not in src


def test_10_gzip_readers_tolerate_zlib_error_and_unicode_decode_error(tmp_path: Path):
    # (a) venue_recorder.latest: valid first member + corrupt deflate second member (zlib.error)
    good_row = {"read_at": "2026-12-02T01:00:00+00:00", "venue": "hyperliquid", "symbol": "BTC", "rate": 0.0001}
    good_member = gzip.compress((json.dumps(good_row) + "\n").encode("utf-8"))
    # Gzip header + corrupt deflate payload -> raises zlib.error on streaming read
    bad_deflate = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff\xff\xff\xff\xff\x00\x00\x00\x00"
    v_dir = tmp_path / "venues" / "hyperliquid"
    v_dir.mkdir(parents=True, exist_ok=True)
    f_zlib = v_dir / "2026-12-02.jsonl.gz"
    f_zlib.write_bytes(good_member + bad_deflate)
    got = venue_recorder.latest("hyperliquid", root=tmp_path / "venues")
    assert "BTC" in got and got["BTC"]["rate"] == 0.0001

    # (b) venue_recorder.latest + paper_ideas._parse_day: invalid UTF-8 bytes inside gzip -> UnicodeDecodeError
    good_pred = {
        "read_at": "2026-12-02T01:00:00+00:00",
        "symbol": "ETH",
        "bin_rate": 0.0002,
        "bin_next_ms": 1_796_198_400_000,
        "bin_interval_h": 8,
    }
    bad_utf8_member = gzip.compress(b"\xff\xfe\xfd\n")
    f_utf8 = v_dir / "2026-12-03.jsonl.gz"
    f_utf8.write_bytes(gzip.compress((json.dumps(good_pred) + "\n").encode("utf-8")) + bad_utf8_member)
    got_utf8 = venue_recorder.latest("hyperliquid", root=tmp_path / "venues")
    assert "ETH" in got_utf8
    df_pred = paper_ideas._parse_day(f_utf8)
    assert len(df_pred) == 1 and df_pred.iloc[0]["coin"] == "ETH"

    # paper_ideas._parse_day with zlib.error member
    f_pred_zlib = v_dir / "2026-12-04.jsonl.gz"
    f_pred_zlib.write_bytes(gzip.compress((json.dumps(good_pred) + "\n").encode("utf-8")) + bad_deflate)
    df_zlib = paper_ideas._parse_day(f_pred_zlib)
    assert len(df_zlib) == 1 and df_zlib.iloc[0]["coin"] == "ETH"

    # (c) hl_status.untaped_targets with corrupt gzip book hour file (zlib.error & bad utf-8)
    shadow = tmp_path / "shadow"
    shadow.mkdir(parents=True, exist_ok=True)
    targets = shadow / "hl_core_targets.json"
    targets.write_text(json.dumps({"binance_sleeve_perps": {"BTC": 0.5}}), encoding="utf-8")
    now = pd.Timestamp("2026-12-02 12:00:00")
    old_ts = (now - pd.Timedelta(hours=10)).timestamp()
    os.utime(targets, (old_ts, old_ts))
    tape = tmp_path / "tape"
    book_file = tape / "book" / "2026-12-02" / "11.csv.gz"
    book_file.parent.mkdir(parents=True, exist_ok=True)
    book_file.write_bytes(bad_deflate)
    assert hl_status.untaped_targets(shadow, tape, now) == []
    book_file.write_bytes(bad_utf8_member)
    assert hl_status.untaped_targets(shadow, tape, now) == []


def test_11_ensure_clean_gzip_tail_salvages_and_rotates_before_append(tmp_path: Path):
    # Direct unit test of tape_io.ensure_clean_gzip_tail
    p = tmp_path / "sample.csv.gz"
    assert tape_io.ensure_clean_gzip_tail(p) == "absent"

    m1 = gzip.compress(b"a,b\n1,2\n")
    m2 = gzip.compress(b"3,4\n")
    p.write_bytes(m1 + m2)
    assert tape_io.ensure_clean_gzip_tail(p) == "clean"

    # Truncate m2 mid-stream -> salvaged back to m1
    p.write_bytes(m1 + m2[:-6])
    assert tape_io.ensure_clean_gzip_tail(p) == "salvaged"
    assert p.read_bytes() == m1

    # Corrupt from byte 0 -> rotated aside
    p.write_bytes(b"not-gzip-at-all")
    assert tape_io.ensure_clean_gzip_tail(p) == "rotated"
    assert not p.exists()
    assert len(list(tmp_path.glob("sample.csv.gz.corrupt.*"))) == 1

    # Zero-byte file -> unlinked ("rotated")
    p.write_bytes(b"")
    assert tape_io.ensure_clean_gzip_tail(p) == "rotated"
    assert not p.exists()

    # End-to-end Tape.flush salvages truncated tail before appending batch 2
    tape_root = tmp_path / "hl_tape"
    t = hl_recorder.Tape(tape_root)
    ts_ms = int(pd.Timestamp("2026-12-02 10:05:00", tz="UTC").timestamp() * 1000)
    t.add("bbo", [ts_ms, "BTC", "100", "1", "101", "1"])
    assert t.flush() == 1
    hour_gz = tape_root / "bbo" / "2026-12-02" / "10.csv.gz"
    # Append truncated half of a second gzip member
    corrupt_partial = gzip.compress(b"broken,row\n")[:-5]
    with open(hour_gz, "ab") as fh:
        fh.write(corrupt_partial)

    t.add("bbo", [ts_ms + 1000, "ETH", "50", "2", "51", "2"])
    assert t.flush() == 1
    df = pd.read_csv(hour_gz)
    assert list(df["coin"]) == ["BTC", "ETH"]

    # End-to-end venue_recorder._append salvages truncated tail before appending
    vr_path = tmp_path / "vr" / "binance" / "2026-12-02.jsonl.gz"
    venue_recorder._append(vr_path, [{"read_at": "2026-12-02T10:00:00+00:00", "symbol": "BTCUSDT", "rate": 0.0001}])
    with open(vr_path, "ab") as fh:
        fh.write(gzip.compress(b'{"symbol":"BROKEN"}\n')[:-4])
    venue_recorder._append(vr_path, [{"read_at": "2026-12-02T11:00:00+00:00", "symbol": "ETHUSDT", "rate": 0.0002}])
    got = venue_recorder.latest("binance", root=tmp_path / "vr")
    assert set(got) == {"BTCUSDT", "ETHUSDT"}


# ---------------------------------------------------------------------------
# 9. hl_status new alerts + zero-byte wallet_book/vault_book guard
# ---------------------------------------------------------------------------
def test_12_hl_status_recorder_staleness_venue_runs_telegram_hb_and_zero_byte_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    now = pd.Timestamp("2026-12-02 12:00:00")

    # (0) Absent directories/files produce zero alerts
    assert hl_status.recorder_freshness_lines(now, tmp_path) == ([], [])
    assert hl_status.venue_funding_run_lines(now, tmp_path / "data/venues/funding/_runs") == ([], [])
    assert hl_status.telegram_heartbeat_lines(now, tmp_path / "state/paper/telegram_killswitch/heartbeat.json") == ([], [])

    # (a) Zero-byte newest parquet snaps in wallet_book and vault_book never crash status_line
    wb_snap = tmp_path / "state" / "wallet_book" / "snaps" / "2026-12-02" / "01.parquet"
    wb_snap.parent.mkdir(parents=True, exist_ok=True)
    wb_snap.write_bytes(b"")
    vb_snap = tmp_path / "state" / "vault_book" / "snaps" / "2026-12-02" / "01.parquet"
    vb_snap.parent.mkdir(parents=True, exist_ok=True)
    vb_snap.write_bytes(b"")
    assert "unreadable" in wallet_book.status_line(tmp_path / "state" / "wallet_book")
    assert "unreadable" in vault_book.status_line(tmp_path / "state" / "vault_book")

    # Stale gate_recorder + wallet_book + vault_book (> 4h = 14400s from 01:00 to 12:00)
    gate_snap = tmp_path / "state" / "gates" / "oi" / "2026-12-02" / "01.parquet"
    gate_snap.parent.mkdir(parents=True, exist_ok=True)
    gate_snap.write_bytes(b"")
    _, stale_bad = hl_status.recorder_freshness_lines(now, tmp_path)
    assert any("gate_recorder (oi) is stale" in b for b in stale_bad)
    assert any("wallet_book is stale" in b for b in stale_bad)
    assert any("vault_book is stale" in b for b in stale_bad)

    # Fresh hour clears staleness
    (tmp_path / "state" / "gates" / "oi" / "2026-12-02" / "11.parquet").write_bytes(b"")
    (tmp_path / "state" / "wallet_book" / "snaps" / "2026-12-02" / "11.parquet").write_bytes(b"")
    (tmp_path / "state" / "vault_book" / "snaps" / "2026-12-02" / "11.parquet").write_bytes(b"")
    assert hl_status.recorder_freshness_lines(now, tmp_path) == ([], [])

    # (b) Consecutive all-venue-failed funding runs
    runs_dir = tmp_path / "data" / "venues" / "funding" / "_runs"
    run_file = runs_dir / "2026-12-02.jsonl.gz"
    venue_recorder._append(
        run_file,
        [
            {"read_at": "2026-12-02T09:00:00+00:00", "venue": "binance", "ok": True, "rows": 10},
            {"read_at": "2026-12-02T09:00:00+00:00", "venue": "hyperliquid", "ok": True, "rows": 10},
        ],
    )
    venue_recorder._append(
        run_file,
        [
            {"read_at": "2026-12-02T10:00:00+00:00", "venue": "binance", "ok": False, "rows": 0},
            {"read_at": "2026-12-02T10:00:00+00:00", "venue": "hyperliquid", "ok": False, "rows": 0},
        ],
    )
    # Only 1 failed run so far -> no alert yet
    assert hl_status.venue_funding_run_lines(now, runs_dir)[1] == []

    # Second consecutive all-venue failure -> alerts!
    venue_recorder._append(
        run_file,
        [
            {"read_at": "2026-12-02T11:00:00+00:00", "venue": "binance", "ok": False, "rows": 0},
            {"read_at": "2026-12-02T11:00:00+00:00", "venue": "hyperliquid", "ok": False, "rows": 0},
        ],
    )
    _, run_bad = hl_status.venue_funding_run_lines(now, runs_dir)
    assert len(run_bad) == 1 and "2 consecutive runs" in run_bad[0]

    # (c) Telegram kill-switch heartbeat stale & consecutive failures
    hb_path = tmp_path / "state" / "paper" / "telegram_killswitch" / "heartbeat.json"
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    now_s = int(now.tz_localize("UTC").timestamp())

    # Healthy
    hb_path.write_text(
        json.dumps({"updated_at_s": now_s - 30, "last_poll_ok": True, "consecutive_failures": 0}),
        encoding="utf-8",
    )
    assert hl_status.telegram_heartbeat_lines(now, hb_path)[1] == []

    # 4 failures (below threshold 5) and fresh -> no alert
    hb_path.write_text(
        json.dumps({"updated_at_s": now_s - 30, "last_poll_ok": False, "consecutive_failures": 4}),
        encoding="utf-8",
    )
    assert hl_status.telegram_heartbeat_lines(now, hb_path)[1] == []

    # Stale + 5 consecutive failures -> alerts both
    hb_path.write_text(
        json.dumps({"updated_at_s": now_s - 600, "last_poll_ok": False, "consecutive_failures": 5}),
        encoding="utf-8",
    )
    _, hb_bad = hl_status.telegram_heartbeat_lines(now, hb_path)
    assert any("heartbeat is stale" in b for b in hb_bad)
    assert any("5 consecutive failures" in b for b in hb_bad)

    # End-to-end hl_status.check() does not crash with 0-byte wallet_book snap and surfaces new alerts
    (tmp_path / "state" / "gates" / "oi" / "2026-12-02" / "11.parquet").unlink()
    lines, bad = hl_status.check(now=now, commit_gb=64.0)
    assert any("Wallet book:" in ln for ln in lines)
    assert any("gate_recorder (oi) is stale" in b for b in bad)
    assert any("venue funding recorder: every venue failed for 2 consecutive runs" in b for b in bad)
    assert any("telegram kill-switch heartbeat is stale" in b for b in bad)
    assert any("telegram kill-switch poll failing" in b for b in bad)


# ---------------------------------------------------------------------------
# 10. Docs: GROUND_TRUTH.md + Lean-Pro & Zero-Cap runbook alignment
# ---------------------------------------------------------------------------
def test_13_docs_ground_truth_and_runbooks_aligned():
    gt = (ROOT / "docs" / "GROUND_TRUTH.md").read_text(encoding="utf-8")
    assert "PC receipt ms" in gt
    assert "receipt UTC hour" in gt
    assert "data_contracts.py" in gt

    lean = (ROOT / "docs" / "LEAN_PRO_GOLIVE_RUNBOOK.md").read_text(encoding="utf-8")
    assert "APEX_FLEET_LIVE_ARMED=1" in lean
    assert "buildChildEnv" in lean
    assert "--config /etc/apex/fleet.json" in lean
    assert '"allowLive": true' in lean
    assert (
        "node deploy/benchmark_solana_relay.mjs --mode live-shadow --region eu "
        "--duration-sec 1800 --emit-intel-snapshot state/intel/solana_speed_stack.json"
    ) in lean
    assert "sol_jito_bot/benchmark_solana_relay.mjs" not in lean

    zcap = (ROOT / "docs" / "ZERO_CAPITAL_FLEET_RUNBOOK.md").read_text(encoding="utf-8")
    assert "APEX_FLEET_LIVE_ARMED=1" in zcap
    assert "buildChildEnv" in zcap
    assert "--config /etc/apex/fleet.json" in zcap
    assert '"allowLive": true' in zcap
