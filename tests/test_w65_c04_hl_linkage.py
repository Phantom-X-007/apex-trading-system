"""W65 R-103 (audit ISO-4): Stage 2 C04 reads the APEX master's public Hyperliquid linkage before it can PASS (Pure Lane A).

Before: C04 compared two address strings. A builder made as an APEX sub-account, an agent of the APEX master, or a builder
the APEX master had approved all passed, because the strings differ (audit probe r4_linkage_blind: "L and U are treated the
same"). Now C04 reads userRole / subAccounts / extraAgents / approvedBuilders of the APEX master and userRole of the builder
through an injected reader (the CLI builds it from a captured file). Every reader here is a mock: no network. Missing or unreadable facts stay UNVERIFIED.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from apex import live_funding_readiness_verifier as v
from tests.test_wave36c_live_funding_readiness_verifier import (NOW_MS, WALLET_A, WALLET_B, _build, _check, _good, _plane,
                                                                 clean_linkage_capture, clean_linkage_reader)
from tests.test_wave36c_live_funding_readiness_verifier import green  # noqa: F401  (pytest fixture)

AGENT = "0x" + "c" * 40
OTHER = "0x" + "d" * 40
LINK_KEYS = ("apex_master_plain_user", "apex_no_approved_builder", "apex_no_unexpected_sub_account", "apex_no_extra_agent",
             "builder_independent_user")


def reader_with(**answers):
    """A clean master with some answers replaced. A value that is an Exception is raised (an unreadable endpoint)."""
    calls = []

    def read(body):
        calls.append(dict(body))
        key = body["type"] + (":builder" if body.get("user") == WALLET_B else "")
        if key in answers or body["type"] in answers:
            value = answers.get(key, answers.get(body["type"]))
            if isinstance(value, Exception):
                raise value
            return value
        return clean_linkage_reader(body)

    read.calls = calls
    return read


def c04(root, reader, **ev):
    return _check(_build(root, _good(**ev), linkage_reader=reader), "C04")


def test_clean_linkage_passes_and_reads_only_apex_own_linkage(green):
    reader = reader_with()
    row = c04(green, reader)
    assert row["status"] == v.PASS and row["reason_codes"] == []
    assert all(row["evidence"]["linkage"][k] is True for k in LINK_KEYS)
    assert row["evidence"]["linkage"]["approved_builder_count"] == 0
    asked = {(b["type"], b["user"]) for b in reader.calls}
    assert asked == {("userRole", WALLET_A), ("subAccounts", WALLET_A), ("extraAgents", WALLET_A),
                     ("approvedBuilders", WALLET_A), ("userRole", WALLET_B)}
    assert not any(b["type"] in ("maxBuilderFee", "referral") for b in reader.calls)   # never builder attribution


def test_linked_builder_no_longer_passes_c04(green):
    # the audit's scenario: the builder is a sub-account of the APEX master (strings differ, entity is one)
    as_sub = reader_with(**{"userRole:builder": {"role": "subAccount", "data": {"master": WALLET_A}},
                            "subAccounts": [{"name": "fees", "subAccountUser": WALLET_B, "master": WALLET_A}]})
    row = c04(green, as_sub)
    assert row["status"] == v.FAIL and "LINKAGE_VIOLATED" in row["reason_codes"]
    assert row["evidence"]["linkage"]["builder_independent_user"] is False
    assert row["evidence"]["linkage"]["apex_no_unexpected_sub_account"] is False
    # the APEX master approved the builder (an approvedBuilders entry)
    approved = c04(green, reader_with(approvedBuilders=[WALLET_B]))
    assert approved["status"] == v.FAIL and approved["evidence"]["linkage"]["apex_no_approved_builder"] is False
    # any approved builder at all: APEX never pays a builder fee
    assert c04(green, reader_with(approvedBuilders=[OTHER]))["status"] == v.FAIL
    # the builder is an agent signing for the APEX master
    agent = c04(green, reader_with(**{"userRole:builder": {"role": "agent", "data": {"user": WALLET_A}}}))
    assert agent["status"] == v.FAIL and agent["evidence"]["linkage"]["builder_independent_user"] is False
    # the builder is a vault, or a sub-account of someone else: not an independent user either
    assert c04(green, reader_with(**{"userRole:builder": {"role": "vault"}}))["status"] == v.FAIL
    assert c04(green, reader_with(**{"userRole:builder": {"role": "subAccount", "data": {"master": OTHER}}}))["status"] == v.FAIL


@pytest.mark.parametrize("answers, key", [
    ({"userRole": {"role": "subAccount", "data": {"master": OTHER}}}, "apex_master_plain_user"),
    ({"userRole": {"role": "vault"}}, "apex_master_plain_user"),
    ({"userRole": {"role": "agent", "data": {"user": OTHER}}}, "apex_master_plain_user"),
    ({"subAccounts": [{"name": "x", "subAccountUser": OTHER, "master": WALLET_A}]}, "apex_no_unexpected_sub_account"),
    ({"extraAgents": [{"address": OTHER, "name": "bot", "validUntil": 1}]}, "apex_no_extra_agent"),
    ({"extraAgents": [{"address": WALLET_B, "name": "fees", "validUntil": 1}]}, "apex_no_extra_agent"),
])
def test_unexpected_master_linkage_turns_c04_red(green, answers, key):
    row = c04(green, reader_with(**answers))
    assert row["status"] == v.FAIL and "LINKAGE_VIOLATED" in row["reason_codes"]
    assert row["evidence"]["linkage"][key] is False


def test_configured_agent_and_listed_sub_account_are_expected(green):
    agents = reader_with(extraAgents=[{"address": AGENT, "name": "apex", "validUntil": 1}],
                         subAccounts=[{"name": "hedge", "subAccountUser": OTHER, "master": WALLET_A}])
    ev_config = {**_good()["mainnet_config"], "agent_address": AGENT}
    row = c04(green, agents, mainnet_config=ev_config, three_plane=_plane(expected_sub_accounts=[OTHER]))
    assert row["status"] == v.PASS, row["reason_codes"]
    # the builder can never be an "expected" sub-account
    sub_b = reader_with(subAccounts=[{"name": "fees", "subAccountUser": WALLET_B, "master": WALLET_A}])
    assert c04(green, sub_b, three_plane=_plane(expected_sub_accounts=[WALLET_B]))["status"] == v.FAIL


def test_missing_linkage_is_unverified_never_pass(green):
    none = c04(green, None)                                   # no reader: the library never opens a socket itself
    assert none["status"] == v.UNVERIFIED and "LINKAGE_UNVERIFIED" in none["reason_codes"]
    assert none["evidence"]["linkage"]["linkage_read"] is False
    assert all(none["evidence"]["linkage"][k] is None for k in LINK_KEYS)
    # the default (string-only) build used by the app refresh can no longer PASS C04
    assert _check(v.build_live_funding_readiness_snapshot(green, green.parent / "no_state", now_ms=NOW_MS,
                                                          evidence=_good()), "C04")["status"] == v.UNVERIFIED


@pytest.mark.parametrize("answers", [
    {"userRole": OSError("down")},
    {"subAccounts": TimeoutError("slow")},
    {"extraAgents": ValueError("bad json")},
    {"approvedBuilders": RuntimeError("429")},
    {"userRole:builder": OSError("down")},
    {"userRole": {"role": "owner"}},                                      # not a Hyperliquid role
    {"userRole": {"role": "subAccount", "data": {}}},                     # sub-account without its master
    {"userRole": "user"},
    {"subAccounts": {"not": "a list"}},
    {"extraAgents": [{"name": "no address"}]},
    {"approvedBuilders": ["not an address"]},
    {"userRole:builder": {"role": "missing"}},                            # builder account does not exist yet
])
def test_unreadable_or_malformed_answers_stay_unverified(green, answers):
    row = c04(green, reader_with(**answers))
    assert row["status"] == v.UNVERIFIED and "LINKAGE_UNVERIFIED" in row["reason_codes"]
    assert "LINKAGE_VIOLATED" not in row["reason_codes"]


def test_red_beats_unverified_and_string_checks_still_apply(green):
    mixed = c04(green, reader_with(approvedBuilders=[OTHER], subAccounts=OSError("down")))
    assert mixed["status"] == v.FAIL and {"LINKAGE_VIOLATED", "LINKAGE_UNVERIFIED"} <= set(mixed["reason_codes"])
    same = c04(green, reader_with(), three_plane=_plane(builder_address=WALLET_A))
    assert same["status"] == v.FAIL and "ADDRESSES_IDENTICAL" in same["reason_codes"]
    no_builder = c04(green, reader_with(), three_plane=_plane(builder_address=None))
    assert no_builder["status"] == v.UNVERIFIED and no_builder["evidence"]["linkage"]["builder_independent_user"] is None


def test_report_never_prints_an_address(green):
    reader = reader_with(**{"userRole:builder": {"role": "subAccount", "data": {"master": WALLET_A}}},
                         extraAgents=[{"address": OTHER, "name": "x", "validUntil": 1}])
    snap = _build(green, _good(), linkage_reader=reader)
    blob = json.dumps(snap, sort_keys=True, default=str).lower()
    for addr in (WALLET_A, WALLET_B, OTHER):
        assert addr not in blob and addr[2:] not in blob
    assert not re.search(r"0x[0-9a-f]{40}", blob)
    assert all(isinstance(x, (bool, int, type(None))) for x in _check(snap, "C04")["evidence"]["linkage"].values())


def test_linkage_red_blocks_stage_2_and_3(green):
    snap = _build(green, _good(), linkage_reader=reader_with(approvedBuilders=[WALLET_B]))
    assert "C04_THREE_PLANE_ACCOUNT_ISOLATION" in snap["overall"]["failed_check_ids"]
    assert snap["overall"]["funded_stage_3_first_dollar_verdict"] == v.BLOCKED


def test_cli_reads_a_fresh_capture_through_the_evidence_reader(green, tmp_path, capsys):
    ev = tmp_path / "evidence.json"
    ev.write_text(json.dumps(_good()), encoding="utf-8")

    def run(capture):
        cap = tmp_path / "linkage.json"
        cap.write_text(json.dumps(capture), encoding="utf-8")
        v.main(["--repo-root", str(green), "--state-dir", str(tmp_path / "none"), "--now-ms", str(NOW_MS), "--evidence", str(ev),
                "--hl-linkage", str(cap), "--json"])
        return _check(json.loads(capsys.readouterr().out), "C04")

    assert run(clean_linkage_capture())["status"] == v.PASS
    linked = clean_linkage_capture()
    linked["answers"][WALLET_A]["approvedBuilders"] = [WALLET_B.upper().replace("0X", "0x")]
    assert run(linked)["status"] == v.FAIL
    stale = clean_linkage_capture(observed_at_ms=NOW_MS - 25 * 3_600_000)
    assert run(stale)["status"] == v.UNVERIFIED                            # older than 24 hours: not arm-time evidence
    assert run(clean_linkage_capture(observed_at_ms=NOW_MS + 3_600_000))["status"] == v.UNVERIFIED
    assert run({**clean_linkage_capture(), "schema": "other"})["status"] == v.UNVERIFIED
    partial = clean_linkage_capture()
    del partial["answers"][WALLET_A]["extraAgents"]
    row = run(partial)
    assert row["status"] == v.UNVERIFIED and row["evidence"]["linkage"]["apex_no_extra_agent"] is None


def test_capture_reader_unit():
    assert v.linkage_reader_from_capture(None, NOW_MS) is None
    assert v.linkage_reader_from_capture({**clean_linkage_capture(), "observed_at_ms": True}, NOW_MS) is None
    read = v.linkage_reader_from_capture(clean_linkage_capture(), NOW_MS)
    assert read({"type": "userRole", "user": WALLET_A.upper().replace("0X", "0x")}) == {"role": "user"}
    with pytest.raises(KeyError):
        read({"type": "approvedBuilders", "user": WALLET_B})


def test_module_never_opens_a_socket():
    src = (Path(v.__file__)).read_text(encoding="utf-8")
    for needle in ("urllib", "requests", "socket", "http.client", "aiohttp", "websocket"):
        assert f"import {needle}" not in src and f"from {needle}" not in src
