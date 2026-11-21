"""Audit Y03: one forward ledger, one writer. The server's hourly loop must not append to the hash-chained ledger before the PC hands over.

deploy/README.md has the owner copy state/ (the ledger included) to the server, start every service, and only "once the server's status
view reads healthy" run deploy/pc_handover.bat, which disables the PC's "APEX fund" task. In between, both scripts/fund_tick.py on the PC
and scripts/hl_tick.py on the server ran ledger.run() every hour on their own copy: two chains with one prefix, each line time-stamped by
DigiCert, Sectigo and OpenTimestamps, both verifying PASS. An outsider then holds two valid continuations of one forward record and cannot
tell which is the record (a fork is also a free choice of the better one). The server now writes the ledger only where it is the primary
machine: the same switch as the owner's messages, APEX_TICK_MESSAGES=1, set in the handover step (deploy/README.md, "Testnet")."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import hl_tick as tick  # noqa: E402


def test_the_server_does_not_write_the_ledger_before_the_handover(monkeypatch):
    called = []
    monkeypatch.setattr(tick, "limited", lambda code, limit_s=0: called.append(code) or "{}")
    monkeypatch.delenv("APEX_TICK_MESSAGES", raising=False)
    out = tick.ledger()
    assert called == [] and "off" in str(out)


def test_the_server_writes_the_ledger_once_it_is_the_primary(monkeypatch):
    called = []
    monkeypatch.setattr(tick, "limited", lambda code, limit_s=0: called.append(code) or "{}")
    monkeypatch.setenv("APEX_TICK_MESSAGES", "1")
    tick.ledger()
    assert len(called) == 1 and "ledger.run()" in called[0]
