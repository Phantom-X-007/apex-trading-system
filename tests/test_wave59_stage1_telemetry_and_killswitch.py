"""Wave 59 PR-A1 (Pure Lane A): Stage 1 live-fleet telemetry, Wave 58 kill-switch coverage and phone surgical halts.

Covers, offline and read-only:
  1. apex/app/kill_status.py: the Wave 58 HALT files (mev_bot/felix_HALT, mev_bot_v3/HALT, mev_bot_atom/HALT) on the mev_bot
     row (fail-closed `unknown` on a non-regular flag), the `stage1_runtime` block (14 sleeves: halt state, arm state,
     exact-Decimal gas float vs the fleet supervisor's floors, masked signer locks with PID liveness, pre-send journal
     counts) and the label fix for meme_jito_bot.
  2. apex/telegram_killswitch_bot.py: surgical /halt mev_bot_felix | mev_bot_v3 | mev_bot_atom, /halt all writing them before
     GLOBAL_HALT, and the allowlisted Stage 1 line in /status. MANAGED_HALT_TARGETS stays 21 (10 desks + 11 fleet bots).
  3. apex/app/war_room_data.py: `stage1_live_fleet` (3 contracts verified from source, launch lock 18/18, 14 sleeves,
     summary) and the audit fingerprint covering all 8 promoted live-signing bot folders.
  4. apex/app/cockpit_data.py: the pure `stage1_fleet_summary` attached to the 5-second brief.
  5. Wave 59 PR-A4: apex/app/apex2_data.py `cockpit()` wires the live `stage1_live_fleet` into that brief (failing closed), and
     apex/ops/telegram_kill_bridge.py writes the Wave 58 v3 / Felix / Atom HALT files on fleet-wide and mev_bot halts.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import pandas as pd
import pytest

from apex import telegram_killswitch_bot as tg
from apex.app import apex2_data as A2
from apex.app import cockpit_data as CD
from apex.app import kill_status as KS
from apex.app import war_room_data as WR
from apex.ops import telegram_kill_bridge as TKB

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_lane_guard as LG  # noqa: E402

NODE = shutil.which("node")
WAR_ROOM_JS = ROOT / "apex" / "app" / "static" / "v2" / "war_room_viz.js"

NOW = pd.Timestamp("2026-12-03 12:00:00")
NOW_MS = int(NOW.tz_localize("UTC").timestamp() * 1000)
NOW_S = NOW_MS // 1000
OWNER = 900_123_456
STRANGER = 555_000_111

EVM_ADDR = "0x" + "ab12" * 10                    # a full 40-hex address: it must never leave any payload unmasked
SUI_ADDR = "0x" + "cd34" * 16                    # a full 64-hex Sui address
SOL_KEY = "So1anaPubKey" + "x" * 20              # a base58-looking Solana public key (32 chars)
STAGE1_IDS = (
    "mev_bot", "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot",
    "pga_gas_optimizer", "sol_jito_bot", "stablecoin_depeg_bot", "hypercore_evm_arb", "meme_jito_bot",
    "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom",
)
LIVE_SIGNING_DIRS = (
    "sui_mev_bot", "keepers_evm", "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot",
    "stablecoin_depeg_bot", "sol_jito_bot", "meme_jito_bot",
)


def _paper(root: Path) -> Path:
    return root / "state" / "paper"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_json(path: Path, doc: Mapping[str, Any]) -> Path:
    return _write(path, json.dumps(doc))


def _rows(s1: Mapping[str, Any]) -> dict:
    return {row["id"]: row for row in s1["sleeves"]}


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


# =====================================================================================================================
# 1. kill_status.py
# =====================================================================================================================
def test_meme_jito_label_is_live_ready_and_the_11_fleet_ids_are_unchanged():
    labels = {spec["id"]: spec["label"] for spec in KS.ZERO_CAP_BOT_SPECS}
    assert labels["meme_jito_bot"] == "Solana Meme-Launch Jito Live-Ready"
    assert not any("Shadow" in label for label in labels.values())
    assert KS.ZERO_CAP_BOT_IDS == tuple(tg.ZERO_CAP_BOTS)
    assert len(KS.ZERO_CAP_BOT_IDS) == 11
    assert tuple(spec["id"] for spec in KS.STAGE1_RUNTIME_SPECS) == STAGE1_IDS


def test_wave58_halt_files_are_reported_on_the_mev_bot_row_without_claiming_the_whole_row_halted(tmp_path):
    paper = _paper(tmp_path)
    _write(paper / "mev_bot" / "felix_HALT", "BREAKER: felix revert gas\n")
    _write(paper / "mev_bot_v3" / "HALT", "owner\n")
    _write(paper / "mev_bot_atom" / "HALT", "owner\n")
    zc = KS.snapshot(tmp_path, now=NOW)["zero_cap_bots"]
    mev = zc["bots"]["mev_bot"]
    assert mev["felix_halt_active"] is True
    assert mev["atom_halt_active"] is True
    assert mev["v3_halt_active"] is True and mev["v3_state_dir_halt_active"] is True and mev["v3_legacy_halt_active"] is False
    # a sub-sleeve HALT stops that sleeve only: the v2.5 keeper still runs, so the row must not read HALTED
    assert mev["own_halt_active"] is False and mev["halt_active"] is False and mev["state"] != "halted"
    assert mev["fail_closed_unknown"] is False
    for other in ("sui_mev_bot", "meme_jito_bot"):
        row = zc["bots"][other]
        assert row["felix_halt_active"] is None and row["atom_halt_active"] is None and row["v3_halt_active"] is None


def test_legacy_v3_halt_still_marks_the_mev_bot_row_halted(tmp_path):
    _write(_paper(tmp_path) / "mev_bot" / "v3" / "HALT", "legacy\n")
    mev = KS.snapshot(tmp_path, now=NOW)["zero_cap_bots"]["bots"]["mev_bot"]
    assert mev["v3_legacy_halt_active"] is True and mev["v3_halt_active"] is True
    assert mev["halt_active"] is True and mev["state"] == "halted"


@pytest.mark.parametrize(
    ("rel", "code"),
    [
        ("mev_bot/felix_HALT", "FELIX_HALT"),
        ("mev_bot_v3/HALT", "V3_STATE_DIR_HALT"),
        ("mev_bot_atom/HALT", "ATOM_HALT"),
    ],
)
def test_a_non_regular_wave58_halt_flag_fails_closed_unknown(tmp_path, rel, code):
    (_paper(tmp_path) / rel).mkdir(parents=True)          # a directory where a HALT file belongs: unreadable as a flag
    snap = KS.snapshot(tmp_path, now=NOW)
    mev = snap["zero_cap_bots"]["bots"]["mev_bot"]
    assert mev["state"] == "unknown" and mev["fail_closed_unknown"] is True
    assert f"{code}:NON_REGULAR_FLAG" in mev["errors"]
    assert "bot:mev_bot" in snap["unified"]["unknown_targets"]
    assert snap["unified"]["fail_closed_unknown"] is True


def test_a_symlinked_wave58_halt_flag_fails_closed_unknown(tmp_path):
    target = _write(tmp_path / "elsewhere" / "HALT", "x")
    link = _paper(tmp_path) / "mev_bot_atom" / "HALT"
    link.parent.mkdir(parents=True)
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need extra privileges on this host")
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    assert rows["mev_bot_atom"]["halt_state"] == "unknown"
    assert "OWN:SYMLINK_FORBIDDEN" in rows["mev_bot_atom"]["halt_errors"]


def test_stage1_runtime_defaults_on_an_empty_root_are_honest_and_json_safe(tmp_path):
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    assert s1["schema"] == KS.STAGE1_RUNTIME_SCHEMA and s1["available"] is True and s1["viewer_safe"] is True
    assert [r["id"] for r in s1["sleeves"]] == list(STAGE1_IDS)
    for row in s1["sleeves"]:
        assert row["halt_state"] == "clear"
        assert row["arm_state"] == "unreported" and row["armed"] is False
        assert row["gas_status"] == "unreported" and row["gas_balance"] is None
        assert row["pending_journal_count"] == 0 and row["signer_lock_active"] is False
    summary = s1["summary"]
    assert summary["total_sleeves"] == 14 and summary["halted_count"] == 0 and summary["armed_count"] == 0
    assert summary["gas"] == {"ok": 0, "breached": 0, "stale": 0, "unreported": 14}
    assert summary["fail_closed_unknown"] is False
    json.dumps(s1, allow_nan=False)
    assert not (tmp_path / "state").exists(), "stage1_runtime must never create state"


def test_stage1_halt_states_follow_what_each_sleeves_code_obeys(tmp_path):
    paper = _paper(tmp_path)
    _write(paper / "mev_bot" / "HALT", "owner\n")
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    # state/paper/mev_bot/HALT is read by v2.5, v3, v3 Felix, Atom, the PGA calibrator and the shared EVM live signer
    for sid in ("mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "pga_gas_optimizer", "keepers_evm",
                "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot"):
        assert rows[sid]["halt_state"] == "halted", sid
    for sid in ("sui_mev_bot", "sol_jito_bot", "meme_jito_bot", "hypercore_evm_arb"):
        assert rows[sid]["halt_state"] == "clear", sid
    assert rows["mev_bot_v3"]["halt_sources"] == ["MEV_FAMILY"]

    _write(paper / "GLOBAL_HALT", json.dumps({"source": "telegram_killswitch_bot"}))
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    assert {r["halt_state"] for r in s1["sleeves"]} == {"global_halt"}
    assert s1["global_halt_active"] is True and s1["summary"]["halted_count"] == 14


def test_stage1_v3_sleeves_ignore_the_legacy_path_their_code_never_reads(tmp_path):
    _write(_paper(tmp_path) / "mev_bot" / "v3" / "HALT", "legacy\n")
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    assert rows["mev_bot_v3"]["halt_state"] == "clear" and rows["mev_bot_felix_v3"]["halt_state"] == "clear"
    _write(_paper(tmp_path) / "mev_bot_v3" / "HALT", "owner\n")
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    assert rows["mev_bot_v3"]["halt_state"] == "halted" and rows["mev_bot_felix_v3"]["halt_state"] == "halted"
    assert rows["mev_bot_atom"]["halt_state"] == "clear" and rows["mev_bot"]["halt_state"] == "clear"


def test_gas_floor_mirror_is_exactly_the_fleet_supervisors():
    src = (ROOT / "deploy" / "fleet_supervisor.mjs").read_text(encoding="utf-8")
    specs = dict(
        (m.group(1), (int(m.group(2)), m.group(3)))
        for m in re.finditer(r'(\w+): Object\.freeze\(\{ asset: "\w+", decimals: (\d+), minBalance: "([0-9.]+)"', src)
    )
    assert specs == {k: (d, f) for k, (d, f) in KS.STAGE1_GAS_FLOOR_SPECS.items()}
    assert "GAS_OBSERVATION_MAX_AGE_MS = 180_000" in src and KS.GAS_OBSERVATION_MAX_AGE_S == 180.0


def test_fleet_arm_keys_and_gas_assets_match_the_supervisor_table():
    src = (ROOT / "deploy" / "fleet_supervisor.mjs").read_text(encoding="utf-8")
    table = {
        m.group(1): (re.search(r'liveArmedKey: "(\w+)"', m.group(0)).group(1), re.search(r'gasAsset: "(\w+)"', m.group(0)).group(1))
        for m in re.finditer(r'botSpec\(\{ id: "([a-z0-9_]+)".*?\}\),', src)
    }
    assert len(table) == 11
    runtime = {s["id"]: s for s in KS.STAGE1_RUNTIME_SPECS}
    catalog = {b["id"]: b for b in WR.STAGE1_FLEET_CATALOG}
    for bot_id, (arm_key, gas_asset) in table.items():
        assert runtime[bot_id]["gas_asset"] == gas_asset == catalog[bot_id]["gas_asset"], bot_id
        assert catalog[bot_id]["arm_env_key"] == arm_key, bot_id
        assert runtime[bot_id]["fleet_bot"] is True
    for sid in ("mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"):
        assert runtime[sid]["fleet_bot"] is False and runtime[sid]["gas_asset"] == catalog[sid]["gas_asset"] == "HYPE"


def test_gas_float_is_exact_decimal_against_the_floor(tmp_path):
    paper = _paper(tmp_path)
    fresh = NOW_MS - 30_000
    _write_json(paper / "mev_bot_v3" / "v3_keeper_status.json", {
        "gasAsset": "HYPE", "operatorAddress": EVM_ADDR, "gas_balance_base_units": "750000000000000001",
        "gasObservedAtMs": fresh, "mode": "DRY_RUN_WS_KEEPER",
    })
    _write_json(paper / "sui_mev_bot" / "keeper_status.json", {"gas_balance_base_units": "1999999999", "gasObservedAtMs": fresh})
    _write_json(paper / "keepers_evm" / "keeper_status.json", {"gas_balance_base_units": 60_000_000_000_000_000, "gasObservedAtMs": NOW_MS - 600_000})
    _write_json(paper / "sol_jito_bot" / "keeper_status.json", {"gas_balance_base_units": "12.5", "gasObservedAtMs": fresh})
    _write_json(paper / "meme_jito_bot" / "keeper_status.json", {"gas_balance_base_units": "900000000", "gasObservedAtMs": NOW_MS + 3_600_000})
    _write(paper / "hypercore_evm_arb" / "keeper_status.json", '{"gas_balance_base_units": NaN}')
    _write_json(paper / "univ4_fluid_bot" / "keeper_status.json", {"gas_balance_base_units": None, "gasObservedAtMs": None})
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    rows = _rows(s1)

    v3 = rows["mev_bot_v3"]
    assert v3["gas_status"] == "ok" and v3["gas_balance"] == "0.750000000000000001" and v3["gas_floor"] == "0.5"
    assert Decimal(v3["gas_balance"]) > Decimal(v3["gas_floor"]) and v3["gas_observed_age_s"] == 30.0
    assert rows["sui_mev_bot"]["gas_status"] == "breached" and rows["sui_mev_bot"]["gas_balance"] == "1.999999999"
    assert rows["sui_mev_bot"]["gas_error"] == "BELOW_FLOOR"
    assert rows["keepers_evm"]["gas_status"] == "stale" and rows["keepers_evm"]["gas_balance"] == "0.06"
    assert rows["sol_jito_bot"]["gas_status"] == "breached" and rows["sol_jito_bot"]["gas_error"] == "INVALID_TELEMETRY"
    assert rows["meme_jito_bot"]["gas_status"] == "breached" and rows["meme_jito_bot"]["gas_error"] == "INVALID_OBSERVED_AT"
    assert rows["hypercore_evm_arb"]["gas_status"] == "breached" and rows["hypercore_evm_arb"]["gas_error"] == "STATUS_CORRUPT"
    assert rows["univ4_fluid_bot"]["gas_status"] == "unreported"
    assert s1["summary"]["gas"] == {"ok": 1, "breached": 4, "stale": 1, "unreported": 8}
    blob = json.dumps(s1, allow_nan=False)
    assert EVM_ADDR not in blob and EVM_ADDR.lower() not in blob


def test_an_armed_sleeve_without_fresh_base_unit_gas_fails_closed_like_the_supervisor(tmp_path):
    paper = _paper(tmp_path)
    _write_json(paper / "fleet_supervisor_status.json", {
        "schema": "apex.fleet_supervisor.status.v1",
        "supervisor": {"fleet_live_armed": True},
        "bots": {"sui_mev_bot": {"live_armed_effective": "1"}, "keepers_evm": {"live_armed_effective": "1"},
                 "sol_jito_bot": {"live_armed_effective": "1"}, "meme_jito_bot": {"live_armed_effective": "0"}},
    })
    _write_json(paper / "keepers_evm" / "keeper_status.json", {"gas_balance_base_units": "90000000000000000", "gasObservedAtMs": NOW_MS - 600_000})
    _write_json(paper / "sol_jito_bot" / "keeper_status.json", {"gas_balance": "3.0"})
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    assert rows["sui_mev_bot"]["armed"] is True and rows["sui_mev_bot"]["arm_state"] == "armed"
    assert rows["sui_mev_bot"]["gas_status"] == "breached" and rows["sui_mev_bot"]["gas_error"] == "MISSING_TELEMETRY"
    assert rows["keepers_evm"]["gas_status"] == "breached" and rows["keepers_evm"]["gas_error"] == "STALE_TELEMETRY"
    assert rows["sol_jito_bot"]["gas_status"] == "breached" and rows["sol_jito_bot"]["gas_error"] == "ARMED_NEEDS_BASE_UNITS"
    assert rows["meme_jito_bot"]["arm_state"] == "disarmed" and rows["meme_jito_bot"]["armed"] is False


def test_arm_state_reads_the_supervisor_and_the_sleeves_own_mode_and_fails_closed(tmp_path):
    paper = _paper(tmp_path)
    _write_json(paper / "mev_bot_atom" / "atom_status.json", {"mode": "LIVE_ARMED_ATOM_OEV", "gasAsset": "HYPE"})
    _write_json(paper / "mev_bot_v3" / "felix_v3_keeper_status.json", {"mode": "DRY_RUN_WS_KEEPER"})
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    assert rows["mev_bot_atom"]["armed"] is True and rows["mev_bot_atom"]["arm_sources"] == ["STATUS_MODE"]
    assert rows["mev_bot_felix_v3"]["arm_state"] == "disarmed"
    assert rows["sui_mev_bot"]["arm_state"] == "unreported"

    _write(paper / "fleet_supervisor_status.json", '{"schema": "apex.fleet_supervisor.status.v1", "bots": {}, "bots": {}}')
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    rows = _rows(s1)
    assert rows["sui_mev_bot"]["arm_state"] == "unknown" and rows["sui_mev_bot"]["armed"] is False
    assert rows["mev_bot_atom"]["arm_state"] == "armed"             # an armed reading is never hidden by another source
    assert rows["mev_bot_felix_v3"]["arm_state"] == "disarmed"      # not supervised: the supervisor file does not apply
    assert s1["summary"]["fail_closed_unknown"] is True


def test_signer_locks_are_counted_masked_and_checked_for_liveness(tmp_path, monkeypatch):
    paper = _paper(tmp_path)
    live_pid, dead_pid = os.getpid(), _dead_pid()
    _write_json(paper / f".signer_lock_999_{EVM_ADDR}.lock", {"pid": live_pid, "chainId": 999, "address": EVM_ADDR,
                                                               "acquiredAtUtc": "2026-12-03T11:59:00.000Z"})
    _write_json(paper / f".signer_lock_sui_{SUI_ADDR}.lock", {"pid": dead_pid, "address": SUI_ADDR})
    _write(paper / f".signer_lock_sol_{SOL_KEY}.lock", "not json")
    _write(paper / f".signer_lock_8453_{EVM_ADDR}.lock.reap", json.dumps({"pid": live_pid}))      # reaper side files are not locks
    _write(paper / f".signer_lock_8453_{EVM_ADDR}.lock.{live_pid}.tmp", "{}")
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    locks = s1["signer_locks"]
    assert locks["count"] == 3 and locks["truncated"] is False
    by_chain = {row["chain"]: row for row in locks["locks"]}
    evm, sui, sol = by_chain["999"], by_chain["sui"], by_chain["sol"]
    assert evm["family"] == "evm" and evm["pid_alive"] is True and evm["state"] == "held" and evm["age_s"] == 60.0
    assert evm["address_masked"] == EVM_ADDR[:6] + "…" + EVM_ADDR[-4:]
    assert sui["state"] == "stale" and sui["pid_alive"] is False and sui["bot_id"] == "sui_mev_bot"
    assert sol["state"] == "corrupt" and sol["address_masked"] == SOL_KEY[:4] + "…" + SOL_KEY[-4:]
    assert evm["bot_id"] is None and sol["bot_id"] is None          # 999 / sol are shared by several sleeves
    assert locks["held"] == 1 and locks["stale"] == 1 and locks["corrupt"] == 1 and locks["unattributed"] == 2
    blob = json.dumps(s1, allow_nan=False)
    for raw in (EVM_ADDR, SUI_ADDR, SOL_KEY, f'"pid": {live_pid}', f'"pid": {dead_pid}'):
        assert raw not in blob, raw
    assert all("pid" not in row for row in locks["locks"])


def test_a_signer_lock_is_attributed_by_the_supervisors_pid_table(tmp_path, monkeypatch):
    paper = _paper(tmp_path)
    _write_json(paper / "fleet_supervisor_status.json", {
        "schema": "apex.fleet_supervisor.status.v1", "supervisor": {"fleet_live_armed": False},
        "bots": {"keepers_evm": {"pid": 4242, "live_armed_effective": "0"}, "sol_jito_bot": {"pid": 5151, "live_armed_effective": "0"}},
    })
    _write_json(paper / f".signer_lock_8453_{EVM_ADDR}.lock", {"pid": 4242})
    _write_json(paper / f".signer_lock_sol_{SOL_KEY}.lock", {"pid": 5151})
    monkeypatch.setattr(KS, "_pid_alive", lambda pid: True)
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    rows = _rows(s1)
    assert rows["keepers_evm"]["signer_lock_active"] is True and rows["sol_jito_bot"]["signer_lock_active"] is True
    assert rows["meme_jito_bot"]["signer_lock_active"] is False and rows["univ4_fluid_bot"]["signer_lock_active"] is False
    assert s1["signer_locks"]["unattributed"] == 0


def test_pending_journals_are_counts_and_ages_only(tmp_path):
    paper = _paper(tmp_path)
    tx_hash = "0x" + "ef" * 32
    _write_json(paper / "mev_bot_v3" / "v3_pending_tx.json", {"schema": "x", "hash": tx_hash, "nonce": 7, "from": EVM_ADDR})
    _write(paper / "mev_bot_v3" / "felix_pending_tx.json", "{corrupt")
    _write_json(paper / "mev_bot" / "felix_pending_tx.json", {"hash": tx_hash})
    _write_json(paper / "keepers_evm" / f"live_pending_tx_8453_{EVM_ADDR}.json", {"hash": tx_hash})
    _write_json(paper / "keepers_evm" / f"live_pending_tx_1_{EVM_ADDR}.json.4242.tmp", {"hash": tx_hash})   # an interrupted write
    _write(paper / "sui_mev_bot" / "submission_pending", json.dumps({"txDigest": "Dig3st", "schema": "apex.sui_mev_bot.presend_journal.v1"}))
    sig = "5" * 88
    jdir = paper / "sol_jito_bot" / "live_journal"
    _write_json(jdir / f"{sig}.json", {"state": "SENT", "txSignature": sig, "txBase64": "AAAA", "createdAtMs": NOW_MS - 90_000})
    _write_json(jdir / f"{'6' * 88}.json", {"state": "LANDED", "txSignature": "6" * 88, "createdAtMs": NOW_MS - 10_000})
    _write(jdir / f"{'7' * 88}.json", "[1, 2")
    _write_json(paper / "meme_jito_bot" / "live_positions.json", {"schema": "apex.meme_jito_bot.live_positions.v1", "positions": {
        "a": {"status": "OPEN", "mint": SOL_KEY}, "b": {"status": "PENDING_EXIT"}, "c": {"status": "CLOSED"}}})
    _write_json(paper / "mev_bot_atom" / "atom_bid_journal.json", {"day": 20425, "spentWei": "0", "bidIds": ["b1", "b2", "b3"]})
    s1 = KS.stage1_runtime(tmp_path, now=NOW)
    rows = _rows(s1)
    assert rows["mev_bot_v3"]["pending_journal_count"] == 1 and rows["mev_bot_v3"]["pending_journal_corrupt"] == 0
    assert rows["mev_bot_felix_v3"]["pending_journal_count"] == 1 and rows["mev_bot_felix_v3"]["pending_journal_corrupt"] == 1
    assert rows["mev_bot"]["pending_journal_count"] == 1
    assert rows["keepers_evm"]["pending_journal_count"] == 1
    assert rows["sui_mev_bot"]["pending_journal_count"] == 1
    assert rows["sol_jito_bot"]["pending_journal_count"] == 2 and rows["sol_jito_bot"]["pending_journal_corrupt"] == 1
    assert rows["sol_jito_bot"]["oldest_pending_age_s"] == 90.0
    assert rows["meme_jito_bot"]["open_positions"] == 2 and rows["meme_jito_bot"]["pending_journal_count"] == 0
    assert rows["mev_bot_atom"]["bid_ledger_entries"] == 3 and rows["mev_bot_atom"]["pending_journal_count"] == 0
    assert s1["summary"]["pending_journal_total"] == 7 and s1["summary"]["pending_journal_corrupt"] == 2
    blob = json.dumps(s1, allow_nan=False)
    for raw in (tx_hash, EVM_ADDR, sig, "AAAA", "Dig3st", SOL_KEY):
        assert raw not in blob, raw


def test_snapshot_carries_stage1_runtime_and_the_unified_subsystem(tmp_path):
    _write(_paper(tmp_path) / "mev_bot_atom" / "HALT", "owner\n")
    snap = KS.snapshot(tmp_path, now=NOW)
    assert snap["stage1_runtime"]["summary"]["halted_count"] == 1
    sub = snap["unified"]["subsystems"]["stage1_runtime"]
    assert sub["total"] == 14 and sub["halted"] == 1 and sub["armed"] == 0 and sub["gas_breached"] == 0
    assert snap["unified"]["zero_cap_bots_total"] == 11
    json.dumps(snap, allow_nan=False, default=str)


def test_a_stage1_failure_never_takes_the_kill_status_snapshot_down(tmp_path, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(KS, "_stage1_sleeve_rows", _boom)
    snap = KS.snapshot(tmp_path, now=NOW)
    s1 = snap["stage1_runtime"]
    assert s1["available"] is False and s1["fail_closed_unknown"] is True and s1["error"] == "STAGE1_RUNTIME_ERROR"
    assert snap["zero_cap_bots"]["total"] == 11 and snap["mainnet"]["severity"] == "ok"
    assert snap["unified"]["subsystems"]["stage1_runtime"]["available"] is False


# =====================================================================================================================
# 2. telegram_killswitch_bot.py
# =====================================================================================================================
def _bot(root: Path) -> tg.TelegramKillSwitchBot:
    return tg.TelegramKillSwitchBot(tg.KillSwitchConfig(root=root, owner_chat_id=OWNER))


def _upd(uid: int, text: str, *, chat: Any = OWNER, date: int = NOW_S) -> dict:
    return {"update_id": uid, "message": {"chat": {"id": chat}, "date": date, "text": text}}


def test_managed_targets_stay_21_and_surgical_targets_merge_into_the_lookup():
    assert len(tg.APEX_DESKS) == 10 and len(tg.ZERO_CAP_BOTS) == 11 and len(tg.MANAGED_HALT_TARGETS) == 21
    assert dict(tg.SURGICAL_MEV_TARGETS) == {
        "mev_bot_felix": "mev_bot/felix_HALT",
        "mev_bot_v3": "mev_bot_v3/HALT",
        "mev_bot_atom": "mev_bot_atom/HALT",
    }
    assert len(tg.HALT_TARGET_LOOKUP) == 24
    assert not set(tg.SURGICAL_MEV_TARGETS) & set(tg.MANAGED_HALT_TARGETS)
    assert not set(tg.SURGICAL_MEV_TARGETS.values()) & set(tg.MANAGED_HALT_TARGETS.values())
    summary = tg.KillSwitchConfig(root=ROOT, owner_chat_id=OWNER).sanitized_summary()
    assert summary["managed_bot_count"] == 11 and summary["managed_desk_count"] == 10
    assert summary["surgical_mev_target_count"] == 3


@pytest.mark.parametrize(("target", "rel"), sorted(tg.SURGICAL_MEV_TARGETS.items()))
def test_surgical_halt_writes_only_that_sleeves_halt_file(tmp_path, target, rel):
    res = _bot(tmp_path).handle_update(_upd(1, f"/halt {target.upper()}"), now_s=NOW_S)
    assert res.ok is True and res.code == "DESK_HALT_WRITTEN" and res.halted_paths == (f"state/paper/{rel}",)
    body = json.loads((_paper(tmp_path) / rel).read_text(encoding="utf-8"))
    assert body["scope"] == f"TARGET:{target}" and body["marker"] == tg.HALT_MARKER
    assert not (_paper(tmp_path) / "GLOBAL_HALT").exists() and not (_paper(tmp_path) / "mev_bot" / "HALT").exists()
    written = sorted(p.relative_to(_paper(tmp_path)).as_posix() for p in _paper(tmp_path).rglob("*") if p.is_file()
                     and "telegram_killswitch" not in p.parts)
    assert written == [rel]
    assert not (tmp_path / "state" / "mainnet").exists()


def test_a_surgical_halt_keeps_a_trip_the_keeper_wrote_itself(tmp_path):
    trip = _write(_paper(tmp_path) / "mev_bot" / "felix_HALT", "BREAKER: Felix revert gas over budget\n")
    res = _bot(tmp_path).handle_update(_upd(1, "/halt mev_bot_felix"), now_s=NOW_S)
    assert res.ok is True and res.code == "DESK_HALT_ALREADY_PRESENT"
    assert trip.read_text(encoding="utf-8") == "BREAKER: Felix revert gas over budget\n"


@pytest.mark.parametrize("target", [
    "mev_bot_v3/../../mainnet", "mev_bot_felix_HALT", "felix_HALT", "mev_bot_v3/HALT", "mev_bot_atom..", "mev_bot_v4",
    "mev_bot_felix_v3", "ARMED", "mev-bot-atom",
])
def test_surgical_lookalikes_and_traversal_are_rejected(tmp_path, target):
    res = _bot(tmp_path).handle_update(_upd(1, f"/halt {target}"), now_s=NOW_S)
    assert res.ok is False and res.code == "INVALID_DESK_ID" and res.halted_paths == ()
    assert not (tmp_path / "state" / "paper").exists() or not [
        p for p in _paper(tmp_path).rglob("*HALT*") if p.is_file()
    ]


def test_halt_all_writes_surgical_halts_before_global_and_reports_them(tmp_path, monkeypatch):
    paper = _paper(tmp_path)
    present_at_global: list[bool] = []
    real_atomic = tg._atomic_write_json

    def spy(path: Path, payload: Mapping[str, Any]) -> None:
        if path.name == "GLOBAL_HALT":
            present_at_global.extend((paper / rel).is_file() for rel in tg.HALT_TARGET_LOOKUP.values())
        real_atomic(path, payload)

    monkeypatch.setattr(tg, "_atomic_write_json", spy)
    res = _bot(tmp_path).handle_update(_upd(1, "/halt all"), now_s=NOW_S)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN"
    assert len(present_at_global) == 24 and all(present_at_global)
    for rel in tg.SURGICAL_MEV_TARGETS.values():
        assert (paper / rel).is_file() and f"state/paper/{rel}" in res.halted_paths
    assert "Surgical MEV sleeves halted: 3/3" in res.reply_text
    assert "Zero-cap bots halted: 11/11" in res.reply_text and "Desks halted: 10/10" in res.reply_text
    assert res.details["surgical_halted"] == 3 and res.details["surgical_total"] == 3
    assert res.details["bots_halted"] == 11 and res.details["desks_halted"] == 10
    snap = KS.snapshot(tmp_path, now=pd.Timestamp(NOW_S, unit="s"))
    assert snap["zero_cap_bots"]["halted_count"] == 11
    assert {r["halt_state"] for r in snap["stage1_runtime"]["sleeves"]} == {"global_halt"}


def test_halt_all_is_partial_when_a_surgical_target_is_blocked(tmp_path):
    (_paper(tmp_path) / "mev_bot_atom" / "HALT").mkdir(parents=True)
    res = _bot(tmp_path).handle_update(_upd(1, "/halt all"), now_s=NOW_S)
    assert res.ok is False and res.code == "GLOBAL_HALT_PARTIAL"
    assert (_paper(tmp_path) / "GLOBAL_HALT").is_file()                 # risk reduction is never blocked
    assert res.details["failed_targets"] == ["mev_bot_atom"] and res.details["surgical_halted"] == 2
    assert "FAILED: mev_bot_atom" in res.reply_text and "Surgical MEV sleeves halted: 2/3" in res.reply_text


def test_status_shows_an_allowlisted_stage1_line(tmp_path):
    paper = _paper(tmp_path)
    _write(paper / "mev_bot_v3" / "HALT", "owner\n")
    _write_json(paper / "mev_bot_v3" / "v3_keeper_status.json", {
        "operatorAddress": EVM_ADDR, "gas_balance_base_units": "100000000000000000", "gasObservedAtMs": NOW_MS - 5_000,
        "lastError": f"rpc https://hyperevm.quiknode.pro/SECRETKEY123456/ {EVM_ADDR}",
    })
    _write_json(paper / "mev_bot_v3" / "v3_pending_tx.json", {"hash": "0x" + "aa" * 32})
    bot = _bot(tmp_path)
    res = bot.handle_update(_upd(1, "/status"), now_s=NOW_S)
    assert res.ok is True and res.code == "STATUS_OK"
    line = next(ln for ln in res.reply_text.splitlines() if ln.startswith("Stage 1:"))
    assert "v3 HALTED" in line and "felix CLEAR" in line and "atom CLEAR" in line
    assert "gas ok 0 / breached 1 / stale 0 / unreported 13" in line and "pending tx 1" in line
    st = res.details["stage1"]
    assert st["v3"] == "HALTED" and st["felix"] == "CLEAR" and st["atom"] == "CLEAR"
    assert st["gas"] == {"ok": 0, "breached": 1, "stale": 0, "unreported": 13} and st["pending_tx"] == 1
    for leak in (EVM_ADDR, "SECRETKEY123456", "quiknode", "0x" + "aa" * 32):
        assert leak not in res.reply_text and leak not in json.dumps(res.to_dict())


def test_status_stage1_halt_flags_fail_closed_to_unknown(tmp_path):
    (_paper(tmp_path) / "mev_bot_atom" / "HALT").mkdir(parents=True)
    res = _bot(tmp_path).handle_update(_upd(1, "/status"), now_s=NOW_S)
    assert "atom UNKNOWN" in res.reply_text and res.details["stage1"]["atom"] == "UNKNOWN"


def test_status_stage1_gas_reads_unavailable_when_kill_status_cannot_load(tmp_path, monkeypatch):
    real = tg.importlib.import_module

    def _fail(name: str, *a: Any, **k: Any):
        if name == "apex.app.kill_status":
            raise ImportError("synthetic")
        return real(name, *a, **k)

    monkeypatch.setattr(tg.importlib, "import_module", _fail)
    res = _bot(tmp_path).handle_update(_upd(1, "/status"), now_s=NOW_S)
    assert res.ok is True
    line = next(ln for ln in res.reply_text.splitlines() if ln.startswith("Stage 1:"))
    assert "v3 CLEAR" in line and "gas UNAVAILABLE (failed closed)" in line
    assert res.details["stage1"]["gas"] is None


def test_strangers_cannot_reach_surgical_targets(tmp_path):
    bot = _bot(tmp_path)
    for uid, target in enumerate(tg.SURGICAL_MEV_TARGETS, start=1):
        res = bot.handle_update(_upd(uid, f"/halt {target}", chat=STRANGER), now_s=NOW_S)
        assert res.code == "AUTH_DENIED" and res.reply_text is None
    assert not (tmp_path / "state" / "paper").exists() or not list(_paper(tmp_path).rglob("*HALT*"))


def test_dry_run_simulation_halts_every_surgical_target_too():
    out = tg.run_dry_run_simulation()
    assert out["all_managed_targets_halted"] is True and out["all_surgical_targets_halted"] is True
    assert out["mainnet_armed_touched"] is False


# =====================================================================================================================
# 3. war_room_data.py
# =====================================================================================================================
def test_audit_fingerprint_scope_covers_every_live_signing_folder(tmp_path, monkeypatch):
    for d in LIVE_SIGNING_DIRS:
        assert d in WR._AUDIT_SOURCE_DIRS_DEFAULT
        assert d in WR.STAGE1_LIVE_SIGNING_DIRS
    for d in ("apex", "scripts", "deploy", "mev_bot", "contracts"):
        assert d in WR._AUDIT_SOURCE_DIRS_DEFAULT
    fake_sec = type(sys)("apex.security_audit")
    fake_sec.SOURCE_DIRS = ("apex", "scripts", "deploy", "mev_bot", "contracts")
    fake_sec.EXCLUDED_DIR_NAMES = frozenset({"node_modules", "tests"})
    monkeypatch.setitem(sys.modules, "apex.security_audit", fake_sec)
    src_dirs, _excluded = WR._audit_scan_config()
    assert src_dirs[:5] == fake_sec.SOURCE_DIRS and set(LIVE_SIGNING_DIRS) <= set(src_dirs)

    _write(tmp_path / "apex" / "a.py", "A = 1\n")
    fp0 = WR.source_tree_fingerprint(tmp_path)
    _write(tmp_path / "sol_jito_bot" / "jito_bundle_broadcaster.mjs", "export const X = 1;\n")
    fp1 = WR.source_tree_fingerprint(tmp_path)
    assert fp1 != fp0, "an edit to live-signing bot code must invalidate the memoized audit"
    _write(tmp_path / "sol_jito_bot" / "node_modules" / "dep.js", "noise")
    assert WR.source_tree_fingerprint(tmp_path) == fp1


def test_stage1_contracts_are_verified_from_the_real_sources():
    fleet = WR.build_stage1_live_fleet(root=ROOT, now_utc=NOW.to_pydatetime())
    contracts = {c["id"]: c for c in fleet["contracts"]}
    assert list(contracts) == ["v25_sealed", "v3_executor", "redstone_atom"]   # the War-Room panel's canonical ids

    v25 = contracts["v25_sealed"]
    assert v25["file"] == "ApexAtomicFlashExecutor.sol" and v25["name"] == "ApexAtomicFlashExecutor" and v25["present"] is True
    lock = v25["launch_lock"]
    assert lock["schema"] == "APEX_MEV_LAUNCH_LOCK_V2" and lock["locked_file_count"] == 18
    assert lock["files_listed"] == 18 and lock["verified_files"] == 18 and lock["sealed"] is True
    assert lock["checked_files"] == 18 and lock["verified"] is True and lock["status"] == "VERIFIED"
    assert fleet["launch_lock"] == lock and v25["status"] == "18/18 SEALED" and v25["tone"] is None
    expected = json.loads((ROOT / "mev_bot" / "launch_lock.json").read_text(encoding="utf-8"))["expectedBytecodeSha256"]
    assert lock["expected_bytecode_sha256_prefix"] == expected[:12] and expected not in json.dumps(fleet)

    v3 = contracts["v3_executor"]
    assert v3["present"] is True and v3["evm_version"] == "paris" and v3["forbidden_approval_selectors"] == 10
    assert v3["entry_paths"] == ["executeUniV4Unlock", "executeFlashSteps", "executeMorphoPreLiq", "executeBatchSteps"]
    assert v3["flash_providers"] == ["MORPHO", "BALANCER", "AAVE", "EULER"]
    assert v3["status"] == "4 PATHS · 10 FORBIDDEN SELECTORS · PARIS" and v3["tone"] is None

    atom = contracts["redstone_atom"]
    assert atom["present"] is True and atom["eip191_operator_signed_callback"] is True
    assert atom["min_profit_per_hype_floor"] is True and atom["bayes_nash_bid_share"] is True
    assert atom["bid_share_band_bps"] == {"floor": 7800, "ceil": 8600} and atom["bid_share_band_label"] == "78-86%"
    assert atom["status"] == "EIP-191 SIGNED · OEV 78-86%" and atom["tone"] is None
    assert fleet["drift_blocked"] is True and fleet["m2_active"] is True
    assert fleet["armed"] is False and fleet["global_halt_active"] is False


def test_stage1_fleet_catalog_rails_tags_and_summary():
    fleet = WR.build_stage1_live_fleet(root=ROOT, now_utc=NOW.to_pydatetime())
    bots = {b["id"]: b for b in fleet["bots"]}
    assert [b["id"] for b in fleet["bots"]] == list(STAGE1_IDS)
    rails = {
        "mev_bot": "SEALED_V25", "mev_bot_v3": "FAST_V3", "mev_bot_felix_v3": "FAST_V3", "mev_bot_atom": "REDSTONE_ATOM_OEV",
        "sui_mev_bot": "SUI_ED25519_BCS_SHIO", "sol_jito_bot": "SOLANA_ED25519_JITO", "meme_jito_bot": "SOLANA_ED25519_JITO",
        "keepers_evm": "EVM_EOA_PRIVATE_BUILDER", "evm_hidden_edges_bot": "EVM_EXECUTOR_V3_PRIVATE",
        "univ4_fluid_bot": "EVM_EXECUTOR_V3_PRIVATE", "oracle_rebase_bot": "EVM_EXECUTOR_V3_PRIVATE",
        "stablecoin_depeg_bot": "EVM_EXECUTOR_V3_PRIVATE", "hypercore_evm_arb": "READ_ONLY_SCANNER",
        "pga_gas_optimizer": "READ_ONLY_SCANNER",
    }
    assert {k: b["execution_rail"] for k, b in bots.items()} == rails
    assert set(rails.values()) == set(WR.STAGE1_EXECUTION_RAILS)
    assert {k for k, b in bots.items() if not b["live_signer_ready"]} == {"hypercore_evm_arb", "pga_gas_optimizer"}
    assert "M2_ACTIVE" in bots["meme_jito_bot"]["safety_tags"]
    for sid in ("sol_jito_bot", "meme_jito_bot"):
        assert "DRIFT_PERMANENTLY_BLOCKED" in bots[sid]["safety_tags"] and bots[sid]["host_profile"] == "solana"
    for sid in ("mev_bot", "mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom", "sui_mev_bot", "sol_jito_bot", "keepers_evm",
                "evm_hidden_edges_bot", "univ4_fluid_bot", "oracle_rebase_bot", "stablecoin_depeg_bot"):
        assert "ZERO_COLLATERAL_ATOMIC" in bots[sid]["safety_tags"], sid
    assert "ZERO_COLLATERAL_ATOMIC" not in bots["hypercore_evm_arb"]["safety_tags"]
    assert bots["mev_bot_v3"]["arm_env_key"] == "APEX_MEV_V3_LIVE_ARMED"
    assert bots["mev_bot_felix_v3"]["arm_env_keys_required"] == ["APEX_FELIX_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"]
    assert bots["mev_bot_atom"]["arm_env_keys_required"] == ["APEX_ATOM_OEV_LIVE_ARMED", "APEX_MEV_V3_LIVE_ARMED"]
    for row in fleet["bots"]:
        assert row["armed"] is False and row["halt_state"] in ("clear", "halted", "global_halt", "unknown")
        assert row["gas_status"] in ("ok", "breached", "stale", "unreported")
        assert isinstance(row["pending_journal_count"], int) and isinstance(row["signer_lock_active"], bool)
        assert row["gas_floor"] == {"HYPE": "0.5", "SUI": "2.0", "ETH": "0.05", "SOL": "0.5"}[row["gas_asset"]]
    summary = fleet["summary"]
    assert summary["total_sleeves"] == 14 and summary["live_signer_ready_count"] == 12
    assert summary["launch_lock_verified_files"] == 18 and summary["launch_lock_locked_file_count"] == 18
    assert summary["drift_blocked"] is True and summary["m2_preserved"] is True and summary["viewer_safe"] is True
    assert summary["armed_count"] == 0 and fleet["viewer_safe"] is True and fleet["read_only"] is True


def test_stage1_runtime_flows_into_the_fleet_rows(tmp_path):
    paper = _paper(tmp_path)
    _write(paper / "mev_bot_v3" / "HALT", "owner\n")
    _write_json(paper / "sui_mev_bot" / "keeper_status.json", {"gas_balance_base_units": "2500000000", "gasObservedAtMs": NOW_MS - 1_000})
    _write_json(paper / f".signer_lock_sui_{SUI_ADDR}.lock", {"pid": os.getpid()})
    _write(paper / "sui_mev_bot" / "submission_pending", "{}")
    fleet = WR.build_stage1_live_fleet(root=tmp_path, now_utc=NOW.to_pydatetime())
    bots = {b["id"]: b for b in fleet["bots"]}
    assert bots["mev_bot_v3"]["halt_state"] == "halted" and bots["mev_bot_felix_v3"]["halt_state"] == "halted"
    assert bots["mev_bot"]["halt_state"] == "clear"
    sui = bots["sui_mev_bot"]
    assert sui["gas_status"] == "ok" and sui["gas_balance"] == "2.5" and sui["gas_floor"] == "2.0"
    assert sui["signer_lock_active"] is True and sui["pending_journal_count"] == 1
    summary = fleet["summary"]
    assert summary["halted_count"] == 2 and summary["global_halt_active"] is False and summary["runtime_available"] is True
    assert summary["signer_locks_active"] == 1 and summary["pending_journal_total"] == 1
    # a bare root has no sources: nothing is claimed verified there
    assert summary["launch_lock_verified_files"] == 0 and summary["drift_blocked"] is False
    assert fleet["contracts"][0]["present"] is False and fleet["contracts"][0]["launch_lock"]["sealed"] is False
    assert fleet["launch_lock"]["verified"] is False and fleet["launch_lock"]["status"] == "UNVERIFIED"
    assert [c["tone"] for c in fleet["contracts"]] == ["bad", "bad", "bad"]
    assert fleet["drift_blocked"] is False and fleet["m2_active"] is False and fleet["global_halt_active"] is False


def test_stage1_fleet_fails_closed_when_the_runtime_cannot_load(tmp_path, monkeypatch):
    real = WR.importlib.import_module

    def _fail(name: str, *a: Any, **k: Any):
        if name == "apex.app.kill_status":
            raise ImportError("synthetic")
        return real(name, *a, **k)

    monkeypatch.delitem(sys.modules, "apex.app.kill_status", raising=False)
    monkeypatch.setattr(WR.importlib, "import_module", _fail)
    fleet = WR.build_stage1_live_fleet(root=tmp_path, now_utc=NOW.to_pydatetime())
    assert fleet["summary"]["runtime_available"] is False
    for row in fleet["bots"]:
        assert row["halt_state"] == "unknown" and row["arm_state"] == "unknown" and row["armed"] is False
        assert row["gas_status"] == "unreported" and row["gas_balance"] is None
    assert fleet["summary"]["unknown_count"] == 14


def test_war_room_snapshot_attaches_stage1_read_only_and_viewer_safe(tmp_path):
    paper = _paper(tmp_path)
    _write_json(paper / f".signer_lock_999_{EVM_ADDR}.lock", {"pid": os.getpid(), "address": EVM_ADDR})
    _write_json(paper / "mev_bot_v3" / "v3_keeper_status.json", {"operatorAddress": EVM_ADDR, "gas_balance_base_units": "1"})
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    snap = WR.build_war_room_snapshot(root=tmp_path)
    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert before == after
    fleet = snap["stage1_live_fleet"]
    assert fleet["schema"] == WR.STAGE1_FLEET_SCHEMA and len(fleet["bots"]) == 14
    blob = json.dumps(snap, allow_nan=False)
    assert EVM_ADDR not in blob
    fleet_blob = json.dumps(fleet, allow_nan=False, ensure_ascii=False)
    assert EVM_ADDR[:6] + "…" + EVM_ADDR[-4:] in fleet_blob
    for leak in ("state/paper", "state\\\\paper", str(tmp_path), tmp_path.as_posix(), '"pid"'):
        assert leak not in fleet_blob, leak


def test_a_tampered_launch_lock_reads_tampered_and_never_sealed(tmp_path):
    good = _write(tmp_path / "mev_bot" / "chains.mjs", "export const A = 1;\n")
    _write(tmp_path / "mev_bot" / "keeper_engine.mjs", "export const B = 2;\n")
    _write_json(tmp_path / "mev_bot" / "launch_lock.json", {
        "schema": "APEX_MEV_LAUNCH_LOCK_V2", "lockedFileCount": 3, "expectedBytecodeSha256": "ab" * 32,
        "files": {
            "mev_bot/chains.mjs": hashlib.sha256(good.read_bytes()).hexdigest(),
            "mev_bot/keeper_engine.mjs": "00" * 32,            # edited after the seal
            "mev_bot/../../escape.mjs": "11" * 32,             # traversal is never followed
        },
    })
    fleet = WR.build_stage1_live_fleet(root=tmp_path, now_utc=NOW.to_pydatetime())
    lock = fleet["launch_lock"]
    assert lock["files_listed"] == 3 and lock["verified_files"] == 1 and lock["mismatched_files"] == 2
    assert lock["sealed"] is False and lock["verified"] is False and lock["status"] == "TAMPERED"
    assert lock["expected_bytecode_sha256_prefix"] == "ab" * 6
    v25 = fleet["contracts"][0]
    assert v25["status"] == "LOCK TAMPERED (1/3)" and v25["tone"] == "bad"
    assert fleet["summary"]["launch_lock_sealed"] is False and fleet["summary"]["launch_lock_verified_files"] == 1


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_merged_war_room_panel_reads_this_backend_payload(tmp_path):
    """End to end with Wave 59 PR-A2's panel (war_room_viz.js normalizeStage1Fleet / renderStage1FleetCommand)."""
    real = WR.build_stage1_live_fleet(root=ROOT, now_utc=NOW.to_pydatetime())
    _write(_paper(tmp_path) / "GLOBAL_HALT", "{}")
    halted = WR.build_stage1_live_fleet(root=tmp_path, now_utc=NOW.to_pydatetime())
    script = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8"));
const ctx = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, RegExp, WeakMap, isFinite, isNaN };
ctx.window = ctx; ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const WR = ctx.window.ApexWarRoom;
const pick = (m) => ({
  sleeves: m.sleeves.length, lockOk: m.lockOk, lockChecked: m.lockChecked, lockTotal: m.lockTotal,
  driftBlocked: m.driftBlocked, m2Active: m.m2Active, globalHalt: m.globalHalt, fleetArmed: m.fleetArmed,
  signerReadyCount: m.signerReadyCount, haltedCount: m.haltedCount,
  contracts: m.contracts.map((c) => [c.id, c.statusLabel, c.tone]),
});
process.stdout.write(JSON.stringify({
  real: pick(WR.normalizeStage1Fleet(data.real)),
  halted: pick(WR.normalizeStage1Fleet(data.halted)),
  haltedHtml: WR.renderStage1FleetCommand(data.halted, {}),
}));
"""
    res = subprocess.run([NODE, "-e", script, str(WAR_ROOM_JS)], input=json.dumps({"real": real, "halted": halted}),
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    real_view = out["real"]
    assert real_view["sleeves"] == 14 and real_view["signerReadyCount"] == 12 and real_view["fleetArmed"] is False
    assert real_view["lockOk"] is True and real_view["lockChecked"] == 18 and real_view["lockTotal"] == 18
    assert real_view["driftBlocked"] is True and real_view["m2Active"] is True
    assert real_view["globalHalt"] is False and real_view["haltedCount"] == 0
    assert real_view["contracts"] == [
        ["v25_sealed", "18/18 SEALED", "ok"],
        ["v3_executor", "4 PATHS · 10 FORBIDDEN SELECTORS · PARIS", "info"],
        ["redstone_atom", "EIP-191 SIGNED · OEV 78-86%", "warn"],
    ]
    halted_view = out["halted"]
    assert halted_view["globalHalt"] is True and halted_view["haltedCount"] == 14 and halted_view["lockOk"] is False
    assert 'data-stage1-global-halt-banner="1"' in out["haltedHtml"]


def test_stage1_ids_match_across_kill_status_war_room_and_cockpit():
    assert tuple(b["id"] for b in WR.STAGE1_FLEET_CATALOG) == STAGE1_IDS
    assert tuple(s["id"] for s in KS.STAGE1_RUNTIME_SPECS) == STAGE1_IDS
    assert CD.STAGE1_CATALOG_TOTAL_SLEEVES == len(WR.STAGE1_FLEET_CATALOG)
    assert CD.STAGE1_CATALOG_LIVE_SIGNER_READY == sum(1 for b in WR.STAGE1_FLEET_CATALOG if b["live_signer_ready"])


# =====================================================================================================================
# 4. cockpit_data.py
# =====================================================================================================================
def test_cockpit_stage1_summary_reuses_the_war_room_summary(tmp_path):
    _write(_paper(tmp_path) / "GLOBAL_HALT", "{}")
    fleet = WR.build_stage1_live_fleet(root=tmp_path, now_utc=NOW.to_pydatetime())
    out = CD.build_stage1_fleet_summary(fleet)
    assert out["schema"] == CD.STAGE1_FLEET_SUMMARY_SCHEMA and out["available"] is True and out["viewer_safe"] is True
    assert out["total_sleeves"] == 14 and out["live_signer_ready_count"] == 12
    assert out["halted_count"] == 14 and out["global_halt_active"] is True and out["armed_count"] == 0
    assert out["status_tone"] == "warn" and "GLOBAL HALT" in out["headline"]
    assert CD.build_stage1_fleet_summary(fleet["summary"]) == out          # the bare summary works too
    json.dumps(out, allow_nan=False)


def test_cockpit_stage1_summary_without_runtime_is_honest():
    out = CD.build_stage1_fleet_summary(None)
    assert out["available"] is False and out["source"] == "NOT_LOADED"
    assert out["total_sleeves"] == 14 and out["live_signer_ready_count"] == 12
    for key in ("armed_count", "halted_count", "global_halt_active", "gas_breached_count", "pending_journal_total"):
        assert out[key] is None, key


def test_cockpit_stage1_summary_rejects_hostile_values():
    hostile = {
        "summary": {
            "total_sleeves": True, "live_signer_ready_count": -3, "armed_count": float("nan"), "halted_count": "7",
            "global_halt_active": "yes", "gas_breached_count": 10**9, "pending_journal_total": 2.5,
            "drift_blocked": 1, "m2_preserved": None, "runtime_available": True,
            "label": '<script>alert(1)</script>', "address": EVM_ADDR,
        }
    }
    out = CD.build_stage1_fleet_summary(hostile)
    assert out["total_sleeves"] == 14 and out["live_signer_ready_count"] == 12      # bad values fall back to the catalog
    assert out["armed_count"] is None and out["halted_count"] is None and out["pending_journal_total"] is None
    assert out["global_halt_active"] is None and out["drift_blocked"] is None and out["gas_breached_count"] is None
    blob = json.dumps(out, allow_nan=False)
    assert "<script>" not in blob and EVM_ADDR not in blob


def test_the_5_second_brief_embeds_the_stage1_summary():
    fleet = WR.build_stage1_live_fleet(root=ROOT, now_utc=NOW.to_pydatetime())
    brief = CD.explain_portfolio_plain_english({"gross": 0.0, "net": 0.0, "stage1_live_fleet": fleet})
    s1 = brief["stage1_fleet_summary"]
    assert s1["available"] is True and s1["live_signer_ready_count"] == 12 and s1["drift_blocked"] is True
    plain = CD.explain_portfolio_plain_english({"gross": 0.0, "net": 0.0})
    assert plain["stage1_fleet_summary"]["available"] is False
    assert plain["health_grade"] == brief["health_grade"]                      # Stage 1 never moves the book grade


# =====================================================================================================================
# 4b. Wave 59 PR-A4: live cockpit() wiring of stage1_live_fleet
# =====================================================================================================================
@pytest.fixture
def quiet_cockpit(monkeypatch):
    """Stub only the two heavy offline suites cockpit() pulls in; everything Stage 1 runs for real."""
    monkeypatch.setattr(A2, "_build_flashloan_mev_suite", lambda *a, **k: {"available": False, "live_order_capable": False})
    monkeypatch.setattr(A2, "_load_total_system_12pillar_suite", lambda *a, **k: {"available": False, "live_order_capable": False})
    A2._cache.clear()
    yield
    A2._cache.clear()


@pytest.mark.parametrize("role", ["owner", "viewer"])
def test_live_cockpit_brief_carries_the_stage1_fleet_summary(tmp_path, quiet_cockpit, role):
    _write(_paper(tmp_path) / "GLOBAL_HALT", json.dumps({"source": "telegram_killswitch_bot"}))
    res = A2.cockpit(tmp_path, role=role, ttl_s=0.0, total_system_wait_s=0.0)
    s1 = res["brief"]["stage1_fleet_summary"]
    assert s1["available"] is True and s1["source"] == "war_room.stage1_live_fleet" and s1["viewer_safe"] is True
    assert s1["total_sleeves"] == 14 and s1["live_signer_ready_count"] == 12
    assert s1["runtime_available"] is True and s1["global_halt_active"] is True
    assert s1["halted_count"] == 14 and s1["armed_count"] == 0 and s1["unknown_count"] == 0
    assert s1["status_tone"] == "warn" and "GLOBAL HALT" in s1["headline"]
    # The cockpit reuses exactly the War-Room payload's summary (same root, no drift between panels)
    expected = CD.build_stage1_fleet_summary(WR.build_stage1_live_fleet(root=tmp_path))
    assert s1 == expected
    assert "stage1_live_fleet" not in res and "stage1_live_fleet" not in res["brief"]  # only the compact summary is emitted
    blob = json.dumps(res["brief"], allow_nan=False)
    assert '"execution_rails"' not in blob and '"signer_locks"' not in blob and '"bots"' not in blob


def test_live_cockpit_stage1_counts_on_this_checkout(quiet_cockpit):
    fleet = A2._cockpit_stage1_live_fleet(ROOT)
    assert isinstance(fleet, dict) and fleet["summary"]["total_sleeves"] == 14
    s1 = CD.build_stage1_fleet_summary(fleet)
    assert s1["available"] is True and s1["live_signer_ready_count"] == 12
    assert s1["launch_lock_verified_files"] == s1["launch_lock_locked_file_count"] and s1["launch_lock_verified_files"] > 0
    assert s1["drift_blocked"] is True and isinstance(s1["gas_breached_count"], int)


def test_live_cockpit_fails_closed_when_the_stage1_fleet_raises(tmp_path, quiet_cockpit, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("stage1 fleet exploded")

    monkeypatch.setattr(WR, "build_stage1_live_fleet", boom)
    res = A2.cockpit(tmp_path, role="owner", ttl_s=0.0, total_system_wait_s=0.0)
    s1 = res["brief"]["stage1_fleet_summary"]
    assert s1["available"] is True and s1["runtime_available"] is False           # WR's STAGE1_FLEET_ERROR payload
    assert s1["status_tone"] == "bad" and "failed closed" in s1["headline"]
    assert s1["armed_count"] is None and s1["halted_count"] is None
    assert "exploded" not in json.dumps(res, default=str)

    monkeypatch.setattr(WR, "_stage1_unavailable", boom)
    A2._cache.clear()
    res2 = A2.cockpit(tmp_path, role="viewer", ttl_s=0.0, total_system_wait_s=0.0)
    s1b = res2["brief"]["stage1_fleet_summary"]
    assert s1b["available"] is False and s1b["source"] == "NOT_LOADED"
    assert res2["brief"]["health_grade"] == res["brief"]["health_grade"]          # Stage 1 never moves the book grade


# =====================================================================================================================
# 4c. Wave 59 PR-A4: apex/ops/telegram_kill_bridge.py writes the Wave 58 v3 / Felix / Atom HALT files
# =====================================================================================================================
WAVE58_HALT_RELS = ("mev_bot_v3/HALT", "mev_bot/felix_HALT", "mev_bot_atom/HALT")


def _kill_bridge(root: Path) -> TKB.TelegramKillBridge:
    return TKB.TelegramKillBridge(
        TKB.BridgeConfig(root=root, owner_chat_id=OWNER, bot_token="unit-test-bridge-token"),
        transport=lambda _m, _p, _t: {"ok": True, "result": {"message_id": 1}},
    )


def test_bridge_mev_family_targets_are_the_ones_the_wave58_keepers_read():
    assert set(TKB.MEV_FAMILY_HALT_TARGETS.values()) == {"mev_bot/v3/HALT", *WAVE58_HALT_RELS}
    # Same three files as the phone bot's surgical targets (one source of truth for what the keepers obey)
    assert set(WAVE58_HALT_RELS) == set(tg.SURGICAL_MEV_TARGETS.values())
    assert len(TKB.MANAGED_HALT_TARGETS) == 22                                      # carry_exec + 10 desks + 11 bots


@pytest.mark.parametrize("command,code", [("/halt all", "GLOBAL_HALT_WRITTEN"), ("/kill_bots all", "BOTS_KILLED")])
def test_bridge_fleet_wide_halt_writes_v3_felix_and_atom_halts(tmp_path, command, code):
    paper = _paper(tmp_path)
    res = _kill_bridge(tmp_path).handle_update(_upd(1, command), now_s=NOW_S)
    assert res.ok is True and res.code == code
    for rel in ("GLOBAL_HALT", "mev_bot/HALT", "mev_bot/v3/HALT", *WAVE58_HALT_RELS):
        assert (paper / rel).is_file(), rel
        assert f"state/paper/{rel}" in res.written_paths, rel
        doc = json.loads((paper / rel).read_text(encoding="utf-8"))
        assert doc["marker"] == TKB.HALT_MARKER
    assert len(res.written_paths) == len(set(res.written_paths))
    assert res.details["wrote"] == len(res.written_paths) and res.details["preserved"] == 0
    assert "Felix/Atom" in (res.reply_text or "")
    assert not (tmp_path / "state" / "mainnet" / "ARMED").exists()

    # Each Wave 58 sleeve is halted by its OWN file, not only by GLOBAL_HALT / mev_bot/HALT
    (paper / "GLOBAL_HALT").unlink()
    (paper / "mev_bot" / "HALT").unlink()
    rows = _rows(KS.stage1_runtime(tmp_path, now=NOW))
    for sid in ("mev_bot_v3", "mev_bot_felix_v3", "mev_bot_atom"):
        assert rows[sid]["halt_state"] == "halted", sid


def test_bridge_halt_all_preserves_a_trip_the_felix_keeper_wrote_itself(tmp_path):
    paper = _paper(tmp_path)
    _write(paper / "mev_bot" / "felix_HALT", "BREAKER: felix revert gas\n")
    res = _kill_bridge(tmp_path).handle_update(_upd(1, "/halt all"), now_s=NOW_S)
    assert res.ok is True and res.code == "GLOBAL_HALT_WRITTEN"
    assert (paper / "mev_bot" / "felix_HALT").read_text(encoding="utf-8") == "BREAKER: felix revert gas\n"
    assert res.details["preserved"] == 1
    assert (paper / "mev_bot_v3" / "HALT").is_file() and (paper / "mev_bot_atom" / "HALT").is_file()


@pytest.mark.parametrize("command", ["/halt mev_bot", "/kill_bots mev_bot"])
def test_bridge_mev_bot_target_halts_the_whole_mev_family(tmp_path, command):
    paper = _paper(tmp_path)
    res = _kill_bridge(tmp_path).handle_update(_upd(1, command), now_s=NOW_S)
    assert res.ok is True
    for rel in ("mev_bot/HALT", "mev_bot/v3/HALT", *WAVE58_HALT_RELS):
        assert (paper / rel).is_file(), rel
        assert f"state/paper/{rel}" in res.written_paths, rel
    assert not (paper / "GLOBAL_HALT").exists()                                     # a target halt is not a global halt
    assert not (paper / "sui_mev_bot" / "HALT").exists()


def test_bridge_non_mev_target_halt_writes_no_mev_family_file(tmp_path):
    paper = _paper(tmp_path)
    res = _kill_bridge(tmp_path).handle_update(_upd(1, "/halt sui_mev_bot"), now_s=NOW_S)
    assert res.ok is True and res.written_paths == ("state/paper/sui_mev_bot/HALT",)
    for rel in ("mev_bot/v3/HALT", *WAVE58_HALT_RELS):
        assert not (paper / rel).exists(), rel


def test_strangers_cannot_reach_the_bridge_mev_family_halts(tmp_path):
    res = _kill_bridge(tmp_path).handle_update(_upd(1, "/halt all", chat=STRANGER), now_s=NOW_S)
    assert res.ok is False and res.code == "AUTH_DENIED"
    assert not _paper(tmp_path).exists() or not any((_paper(tmp_path) / rel).exists() for rel in WAVE58_HALT_RELS)


# =====================================================================================================================
# 5. lane
# =====================================================================================================================
def test_wave59_a4_is_pure_lane_a():
    files = [
        "apex/app/apex2_data.py",
        "apex/ops/telegram_kill_bridge.py",
        "tests/test_wave59_full_app_readiness_doctor.py",
        "tests/test_wave57_truth_preflight_perf.py",
        "tests/test_wave59_stage1_telemetry_and_killswitch.py",
    ]
    res = LG.evaluate_paths(files, pr_labels=[], require_lane_b_label=True)
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_A" and res["lane_b_files"] == []


def test_wave59_a1_is_pure_lane_a():
    files = [
        "apex/app/kill_status.py",
        "apex/telegram_killswitch_bot.py",
        "apex/app/war_room_data.py",
        "apex/app/cockpit_data.py",
        "tests/test_wave59_stage1_telemetry_and_killswitch.py",
    ]
    res = LG.evaluate_paths(files, pr_labels=[], require_lane_b_label=True)
    assert res["ok"] is True and res["verdict"] == "PASS_LANE_A" and res["lane_b_files"] == []
