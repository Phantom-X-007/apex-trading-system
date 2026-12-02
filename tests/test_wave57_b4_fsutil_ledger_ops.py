"""Wave 57 Batch B4 (lane-b) regression tests:
- Durable I/O (apex/fsutil.py): .bak preservation on PermissionError, read_json_safe retry + .bak fallback on missing file,
  write_parquet_atomic fsync before replace, read_parquet_or_aside handling of pyarrow 23+ OSError(errno=None).
- Tamper-evident ledger durability & verification (apex/fund/ledger.py, apex/fund/ledger_verify.py):
  unique per-call temp filenames + os.fsync + fsutil.replace_retry, fail-closed genesis.json OSError handling,
  truncated .tsr anchor failure without crash, CMS SignedData.encapContentInfo.eContent (id-ct-TSTInfo) parsing,
  and negative/inverted byte offset rejection in fills_problems.
- Windows ops safety (scripts/keepalive.ps1, scripts/install_all_tasks.ps1):
  PID identity verification before Stop-Process on RESTART and nonzero exit code on FAILED install summary items.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import pytest

from apex import fsutil
from apex.fund import ledger as L
from apex.fund import ledger_verify as lv

ROOT = Path(__file__).resolve().parents[1]
T0 = pd.Timestamp("2026-11-08 10:06:30", tz="UTC")


def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 128:
        ln = bytes([n])
    else:
        nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
        ln = bytes([0x80 | len(nb)]) + nb
    return bytes([tag]) + ln + body


def _cms_tsr(
    digest: bytes,
    when_iso: str,
    *,
    status_extra: bytes = b"",
    digest_alg_extra: bytes = b"",
    extra_after_encap: bytes = b"",
    econtent_oid: bytes = bytes.fromhex("2a864886f70d0109100104"),
    gen_time_raw: bytes | None = None,
) -> bytes:
    alg = _der(0x30, _der(0x06, bytes.fromhex("608648016503040201")) + b"\x05\x00")
    policy = _der(0x06, bytes.fromhex("2a030401"))
    gt = gen_time_raw if gen_time_raw is not None else when_iso.encode("ascii")
    tst = _der(
        0x30,
        _der(0x02, b"\x01")
        + policy
        + _der(0x30, alg + _der(0x04, digest))
        + _der(0x02, b"\x07")
        + _der(0x18, gt),
    )
    encap = _der(0x30, _der(0x06, econtent_oid) + _der(0xA0, _der(0x04, tst)))
    signed_data = _der(
        0x30,
        _der(0x02, b"\x03")
        + _der(0x31, alg + digest_alg_extra)
        + encap
        + extra_after_encap
        + _der(0x31, b""),
    )
    content_info = _der(0x30, _der(0x06, bytes.fromhex("2a864886f70d010702")) + _der(0xA0, signed_data))
    pki_status = _der(0x30, _der(0x02, b"\x00") + status_extra)
    return _der(0x30, pki_status + content_info)


def _write_minimal_genesis(folder: Path, equity: float = 10_000.0) -> tuple[dict, str]:
    folder.mkdir(parents=True, exist_ok=True)
    e = {
        "seq": 0,
        "prev": lv.FIRST_PREV,
        "t": "2026-11-08T10:06:30Z",
        "kind": "genesis",
        "registry": {"equity": equity, "books": {}},
    }
    raw = lv.dumps(e)
    (folder / "ledger.jsonl").write_bytes(raw + b"\n")
    return e, lv.line_hash(raw)


# ------------------------------------------------------------------------------------------------ 1. write_durable .bak safety
def test_b4_1_write_durable_permission_error_preserves_prior_good_bak(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    bak = tmp_path / "state.json.bak"
    fsutil.write_durable(p, {"peak": 100.0, "version": 1})
    assert json.loads(p.read_text(encoding="utf-8")) == {"peak": 100.0, "version": 1}
    assert json.loads(bak.read_text(encoding="utf-8")) == {"peak": 100.0, "version": 1}

    real_replace = fsutil.os.replace
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)

    # Case A: final replace on main path fails with Windows WinError 5 / PermissionError
    def block_main(src, dst):
        if Path(dst) == p:
            raise PermissionError(13, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", block_main)
    with pytest.raises(PermissionError):
        fsutil.write_durable(p, {"peak": 999.0, "version": 2})
    assert json.loads(p.read_text(encoding="utf-8")) == {"peak": 100.0, "version": 1}
    assert json.loads(bak.read_text(encoding="utf-8")) == {"peak": 100.0, "version": 1}
    assert not list(tmp_path.glob("*.tmp"))

    # Case B: normal write commits p and does NOT raise when .bak replace fails (best-effort .bak keeps prior good copy)
    def block_bak(src, dst):
        if Path(dst) == bak:
            raise PermissionError(13, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", block_bak)
    fsutil.write_durable(p, {"peak": 200.0, "version": 3})
    assert json.loads(p.read_text(encoding="utf-8")) == {"peak": 200.0, "version": 3}
    assert json.loads(bak.read_text(encoding="utf-8")) == {"peak": 100.0, "version": 1}
    assert not list(tmp_path.glob("*.tmp"))

    # Case C: untripped risk.json write failing on main also preserves existing tripped .bak
    risk = tmp_path / "risk.json"
    risk_bak = tmp_path / "risk.json.bak"
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    fsutil.write_durable(risk, {"peak": 500.0, "tripped": "drawdown 10%"})
    monkeypatch.setattr(fsutil.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError(13, "locked")) if Path(d) == risk else real_replace(s, d))
    with pytest.raises(PermissionError):
        fsutil.write_durable(risk, {"peak": 500.0, "tripped": ""})
    assert json.loads(risk_bak.read_text(encoding="utf-8"))["tripped"] == "drawdown 10%"

    # Case D: sticky risk trip still durably commits risk.json even when risk.json.bak raises PermissionError (then propagates bak_err)
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    fsutil.write_durable(risk, {"peak": 500.0, "tripped": ""})
    monkeypatch.setattr(fsutil.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError(13, "bak locked")) if Path(d) == risk_bak else real_replace(s, d))
    with pytest.raises(PermissionError, match="bak locked"):
        fsutil.write_durable(risk, {"peak": 500.0, "tripped": "daily loss 3.2%"})
    assert json.loads(risk.read_text(encoding="utf-8"))["tripped"] == "daily loss 3.2%"

    # Case E: sensitive/ephemeral markers NEVER write a .bak file
    monkeypatch.setattr(fsutil.os, "replace", real_replace)
    for marker in ("ARMED", "ARMED.host", "server_key.json", "HALT", "FLATTEN", "RESUME", "RESTART"):
        mp = tmp_path / marker
        fsutil.write_durable(mp, {"flag": marker} if marker.endswith(".json") else "1")
        assert mp.exists() and not tmp_path.joinpath(marker + ".bak").exists(), marker


# ------------------------------------------------------------------------------------------------ 2. read_json_safe retry & .bak fallback
def test_b4_2_read_json_safe_retries_permission_error_and_raises_persistent(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    fsutil.write_durable(p, {"ok": 7})
    real_read_bytes = Path.read_bytes
    calls = {"n": 0}
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)

    def flaky_read(self):
        if self == p:
            calls["n"] += 1
            if calls["n"] < 4:
                raise PermissionError(13, "sharing violation")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_read)
    st: dict = {}
    assert fsutil.read_json_safe(p, default={}, status=st) == {"ok": 7}
    assert st["source"] == "main" and calls["n"] == 4

    calls["n"] = 0

    def always_denied(self):
        if self == p:
            calls["n"] += 1
            raise PermissionError(13, "locked")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", always_denied)
    with pytest.raises(PermissionError):
        fsutil.read_json_safe(p, default={})
    assert calls["n"] == 4


def test_b4_2_read_json_safe_missing_file_is_opt_in_and_never_swallows_bak_permission_error(tmp_path, monkeypatch):
    # Default recover_missing=False: unlinked files NEVER resurrect from stale .bak
    for name in ("testnet_status.json", "leverage_cache.json", "server_key.json", "returning.json"):
        fp = tmp_path / name
        fsutil.write_durable(fp, {"ok": True})
        if not tmp_path.joinpath(name + ".bak").exists():
            tmp_path.joinpath(name + ".bak").write_text('{"ok": true}', encoding="utf-8")
        fp.unlink()
        st: dict = {}
        assert fsutil.read_json_safe(fp, default={"absent": True}, strict=True, status=st) == {"absent": True}
        assert st["source"] == "default", name

    p = tmp_path / "risk.json"
    bak = tmp_path / "risk.json.bak"

    # Neither file exists with recover_missing=True -> default silently, even with strict=True
    st = {}
    told: list[str] = []
    assert fsutil.read_json_safe(p, default={"empty": True}, strict=True, notify=told.append, status=st, recover_missing=True) == {"empty": True}
    assert st["source"] == "default" and told == []

    # Opt-in recover_missing=True: missing main falls back to .bak, retrying transient PermissionError on .bak
    fsutil.write_durable(p, {"tripped": "dd 10%"})
    p.unlink()
    assert not p.exists() and bak.exists()

    real_read_bytes = Path.read_bytes
    bak_tries = {"n": 0}
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)

    def flaky_bak(self):
        if self == bak:
            bak_tries["n"] += 1
            if bak_tries["n"] == 1:
                raise PermissionError(13, "scanner")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_bak)
    st = {}
    assert fsutil.read_json_safe(p, default={}, notify=told.append, status=st, recover_missing=True) == {"tripped": "dd 10%"}
    assert st["source"] == "bak" and bak_tries["n"] == 2 and len(told) == 1

    # Persistent PermissionError on .bak when main is missing and recover_missing=True MUST re-raise (not silently swallowed)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(PermissionError(13, "bak denied")) if self == bak else real_read_bytes(self),
    )
    with pytest.raises(PermissionError, match="bak denied"):
        fsutil.read_json_safe(p, default={}, recover_missing=True)

    # Missing main and corrupt .bak with recover_missing=True -> source="unreadable", raises CorruptFile when strict=True
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    bak.write_bytes(b"{broken")
    st = {}
    with pytest.raises(fsutil.CorruptFile):
        fsutil.read_json_safe(p, default={"d": 1}, strict=True, notify=told.append, status=st, recover_missing=True)
    assert st["source"] == "unreadable"
    assert fsutil.read_json_safe(p, default={"d": 1}, strict=False, notify=told.append, status=st, recover_missing=True) == {"d": 1}


# ------------------------------------------------------------------------------------------------ 3. write_parquet_atomic fsync
def test_b4_3_write_parquet_atomic_fsyncs_before_replace(tmp_path, monkeypatch):
    p = tmp_path / "sub" / "snap.parquet"
    events: list[str] = []
    real_fsync = fsutil.os.fsync
    real_replace = fsutil.os.replace
    attempts = {"n": 0}
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)

    def tracked_fsync(fd):
        events.append("fsync")
        return real_fsync(fd)

    def tracked_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise PermissionError(13, "transient")
        events.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "fsync", tracked_fsync)
    monkeypatch.setattr(fsutil.os, "replace", tracked_replace)

    df = pd.DataFrame({"coin": ["BTC", "ETH"], "px": [100.0, 50.0]})
    fsutil.write_parquet_atomic(df, p, index=False)

    assert "fsync" in events and "replace" in events
    assert events.index("fsync") < events.index("replace")
    assert attempts["n"] == 2
    assert pd.read_parquet(p)["coin"].tolist() == ["BTC", "ETH"]
    assert not list(p.parent.glob("*.tmp"))


# ------------------------------------------------------------------------------------------------ 4. read_parquet_or_aside pyarrow 23+
def test_b4_4_read_parquet_or_aside_handles_pyarrow_errno_none_corruption_and_preserves_os_errors(tmp_path, monkeypatch):
    p = tmp_path / "BTC_1h.parquet"
    pd.DataFrame({"close": [100.0, 101.0, 102.0]}).to_parquet(p)

    # Real pyarrow 23+ thrift corruption (OSError with errno is None)
    corrupt = bytearray(p.read_bytes())
    corrupt[-20:-10] = b"\xff" * 10
    p.write_bytes(corrupt)
    with pytest.raises(OSError) as ei:
        pd.read_parquet(p)
    assert ei.value.errno is None

    notes: list[str] = []
    assert fsutil.read_parquet_or_aside(p, notes=notes, retry_s=0) is None
    assert not p.exists()
    assert len(list(tmp_path.glob("BTC_1h.parquet.bad-*"))) == 1
    assert notes and "moved aside" in notes[0]

    # Transient OSError(errno=None) on try 1 succeeds on try 2 without moving aside
    good = tmp_path / "ETH_1h.parquet"
    pd.DataFrame({"close": [50.0, 51.0]}).to_parquet(good)
    real_read = pd.read_parquet
    seen = {"n": 0}

    def transient_corrupt(path, *a, **k):
        seen["n"] += 1
        if seen["n"] == 1:
            raise OSError("Couldn't deserialize thrift: mid-write")
        return real_read(path, *a, **k)

    monkeypatch.setattr(pd, "read_parquet", transient_corrupt)
    df = fsutil.read_parquet_or_aside(good, retry_s=0)
    assert df is not None and df["close"].tolist() == [50.0, 51.0] and good.exists()

    # PermissionError, FileNotFoundError, and OSError with real non-None errno MUST still raise
    for exc in (
        PermissionError(13, "Access is denied"),
        PermissionError("in use"),
        FileNotFoundError(2, "missing"),
        FileNotFoundError("missing"),
        OSError(errno.EIO, "disk fault"),
    ):
        monkeypatch.setattr(pd, "read_parquet", lambda *_a, _e=exc, **_k: (_ for _ in ()).throw(_e))
        with pytest.raises(type(exc)):
            fsutil.read_parquet_or_aside(good, retry_s=0)
        assert good.exists()


# ------------------------------------------------------------------------------------------------ 5. ledger & ledger_verify durable writes
def test_b4_5_ledger_write_whole_upgrade_and_pin_genesis_unique_tmp_fsync_replace_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(fsutil.time, "sleep", lambda _s: None)
    pid_s, tid_s = str(os.getpid()), str(threading.get_ident())

    def run_and_capture(fn, target: Path):
        events: list[tuple[str, str]] = []
        tmp_names: list[str] = []
        real_fsync = os.fsync
        real_replace = os.replace
        refused = {"done": False}

        def spy_fsync(fd):
            events.append(("fsync", ""))
            return real_fsync(fd)

        def spy_replace(src, dst):
            name = Path(src).name
            if Path(dst) == target:
                tmp_names.append(name)
                if not refused["done"]:
                    refused["done"] = True
                    raise PermissionError(13, "sharing violation")
                events.append(("replace", name))
            return real_replace(src, dst)

        monkeypatch.setattr(os, "fsync", spy_fsync)
        monkeypatch.setattr(os, "replace", spy_replace)
        fn()
        assert refused["done"] is True
        assert any(k == "fsync" for k, _ in events) and any(k == "replace" for k, _ in events)
        assert [k for k, _ in events].index("fsync") < [k for k, _ in events].index("replace")
        assert tmp_names
        for nm in tmp_names:
            assert nm.startswith(f".{target.name}.{pid_s}.{tid_s}.") and nm.endswith(".tmp"), nm
        assert not list(target.parent.glob("*.tmp")) and not list(target.parent.glob("*.part"))
        return tmp_names[0]

    # 1) ledger.write_whole: unique per-call tmp names across calls
    blob = tmp_path / "anchor.tsr"
    n1 = run_and_capture(lambda: L.write_whole(blob, b"v1"), blob)
    n2 = run_and_capture(lambda: L.write_whole(blob, b"v2"), blob)
    assert n1 != n2 and blob.read_bytes() == b"v2"

    # 2) ledger.upgrade: uses write_whole (unique tmp, fsync, replace_retry)
    folder = tmp_path / "ledger"
    (folder / "anchors").mkdir(parents=True)
    digest = hashlib.sha256(b"line0").digest()
    uri = b"https://a.pool.opentimestamps.org"
    p_payload = lv.ots_varuint(len(uri)) + uri
    pending_proof = lv.ots_proof(digest, b"\xf0\x04abcd\x08\x00" + lv.OTS_PENDING + lv.ots_varuint(len(p_payload)) + p_payload)
    ots = folder / "anchors" / "000000.alice.ots"
    ots.write_bytes(pending_proof)
    hp = lv.ots_varuint(900_000)
    btc_more = b"\x08\x00" + lv.OTS_BITCOIN + lv.ots_varuint(len(hp)) + hp
    later = time.time() + L.UPGRADE_AFTER_H * 3600 + 60
    run_and_capture(
        lambda: L.upgrade(folder, {0: digest.hex()}, later, send=lambda *_a: btc_more),
        ots,
    )
    assert any(a["kind"] == lv.OTS_BITCOIN for a in lv.ots_attestations(ots.read_bytes(), digest))

    # 3) ledger_verify.pin_genesis: unique tmp, fsync, replace_retry
    g_folder = tmp_path / "g_ledger"
    entry, h0 = _write_minimal_genesis(g_folder)
    g_path = g_folder / lv.GENESIS
    run_and_capture(lambda: lv.pin_genesis(g_folder, [h0], [entry]), g_path)
    assert json.loads(g_path.read_text(encoding="utf-8"))["hash"] == h0

    # 4) Standalone CLI execution (no parent apex package -> stdlib fallback in _replace_retry)
    standalone = tmp_path / "standalone_ledger"
    _write_minimal_genesis(standalone)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "apex" / "fund" / "ledger_verify.py"), str(standalone)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (standalone / lv.GENESIS).is_file()


# ------------------------------------------------------------------------------------------------ 6a. replay() genesis OSError handling
def test_b4_6a_replay_fails_closed_on_unreadable_or_dir_genesis_and_skips_readonly_absent(tmp_path, monkeypatch):
    # Case 1: genesis.json is a directory -> MUST record verification problem
    d1 = tmp_path / "dir_genesis"
    _write_minimal_genesis(d1)
    (d1 / lv.GENESIS).mkdir()
    r1 = lv.replay(d1)
    assert any(lv.GENESIS in p for p in r1["problems"]), r1["problems"]

    # Case 2: genesis.json exists but reading raises PermissionError -> MUST record verification problem
    d2 = tmp_path / "locked_genesis"
    _write_minimal_genesis(d2)
    g2 = d2 / lv.GENESIS
    g2.write_text('{"hash":"x"}', encoding="utf-8")
    real_read_text = Path.read_text
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda self, *a, **k: (_ for _ in ()).throw(PermissionError(13, "locked")) if self == g2 else real_read_text(self, *a, **k),
    )
    r2 = lv.replay(d2)
    assert any(lv.GENESIS in p for p in r2["problems"]), r2["problems"]
    monkeypatch.setattr(Path, "read_text", real_read_text)

    # Case 3: genesis.json is non-dict valid JSON -> MUST record verification problem
    d3 = tmp_path / "bad_json_genesis"
    _write_minimal_genesis(d3)
    (d3 / lv.GENESIS).write_text("[]", encoding="utf-8")
    r3 = lv.replay(d3)
    assert any(lv.GENESIS in p for p in r3["problems"]), r3["problems"]

    # Case 4: genesis.json genuinely absent on read-only copy -> skips pinning without problem
    d4 = tmp_path / "ro_absent"
    _write_minimal_genesis(d4)
    monkeypatch.setattr(lv, "_write_whole", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError(errno.EACCES, "read-only")))
    r4 = lv.replay(d4)
    assert r4["problems"] == [] and not (d4 / lv.GENESIS).exists()

    # Case 5: genesis.json genuinely absent, non-read-only OSError (ENOSPC) -> MUST record problem
    d5 = tmp_path / "enospc"
    _write_minimal_genesis(d5)
    monkeypatch.setattr(lv, "_write_whole", lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left")))
    r5 = lv.replay(d5)
    assert any(lv.GENESIS in p for p in r5["problems"]), r5["problems"]


# ------------------------------------------------------------------------------------------------ 6b. anchors() truncated .tsr handling
def test_b4_6b_anchors_records_problem_on_truncated_tsr_instead_of_crashing(tmp_path, monkeypatch):
    folder = tmp_path / "ledger"
    _, h0 = _write_minimal_genesis(folder)
    anc = folder / "anchors"
    anc.mkdir()
    good_tok = _cms_tsr(bytes.fromhex(h0), "20261108100635Z")
    bad_samples = {
        "000000.empty.tsr": b"",
        "000000.onebyte.tsr": b"\x30",
        "000000.badlen.tsr": b"\x30\x82",
        "000000.indef.tsr": b"\x30\x80\x00\x00",
        "000000.half.tsr": good_tok[: len(good_tok) // 2],
    }
    for name, raw in bad_samples.items():
        (anc / name).write_bytes(raw)
    monkeypatch.setattr(lv, "tsa_signed", lambda *_a: True)

    res = lv.anchors(folder, [h0])
    assert res["covered"] == [None]
    for name in bad_samples:
        assert any(name in p for p in res["problems"]), (name, res["problems"])


# ------------------------------------------------------------------------------------------------ 6c. tsa_time() CMS id-ct-TSTInfo
def test_b4_6c_tsa_time_parses_cms_tstinfo_and_ignores_spoofed_unauthenticated_bytes(tmp_path):
    digest = hashlib.sha256(b"ledger-line-0").digest()
    real_iso = "20261108100635Z"
    real_ts = pd.Timestamp("2026-11-08 10:06:35", tz="UTC").timestamp()

    # Build a spoofed TSTInfo-looking blob claiming year 2020
    alg = _der(0x30, _der(0x06, bytes.fromhex("608648016503040201")) + b"\x05\x00")
    spoof_tst = _der(
        0x30,
        _der(0x02, b"\x01")
        + _der(0x06, bytes.fromhex("2a030401"))
        + _der(0x30, alg + _der(0x04, digest))
        + _der(0x02, b"\x09")
        + _der(0x18, b"20200101000000Z"),
    )
    spoof_encap = _der(0x30, _der(0x06, bytes.fromhex("2a864886f70d0109100104")) + _der(0xA0, _der(0x04, spoof_tst)))

    # Inject spoofed blob BEFORE ContentInfo (in PKIStatusInfo.statusString), inside digestAlgorithms, AND in certificates [0]
    spoofed_tok = _cms_tsr(
        digest,
        real_iso,
        status_extra=_der(0x30, _der(0x0C, spoof_encap)),
        digest_alg_extra=_der(0x30, _der(0x06, bytes.fromhex("2a030409")) + _der(0x04, spoof_encap)),
        extra_after_encap=_der(0xA0, spoof_encap),
    )
    assert lv.tsa_time(spoofed_tok, digest) == pytest.approx(real_ts)

    # Fractional seconds in UTC GeneralizedTime are supported; non-UTC / malformed are rejected
    frac_tok = _cms_tsr(digest, real_iso, gen_time_raw=b"20261108100635.25Z")
    assert lv.tsa_time(frac_tok, digest) == pytest.approx(real_ts + 0.25)
    assert lv.tsa_time(_cms_tsr(digest, real_iso, gen_time_raw=b"20261108100635+0000"), digest) is None
    assert lv.tsa_time(_cms_tsr(digest, real_iso, gen_time_raw=b"20261108100635.Z"), digest) is None

    # Wrong eContentType (id-data instead of id-ct-TSTInfo), empty 02 00 status INTEGER, or bare non-CMS TSTInfo MUST be rejected
    wrong_oid_tok = _cms_tsr(digest, real_iso, econtent_oid=bytes.fromhex("2a864886f70d010701"))
    assert lv.tsa_time(wrong_oid_tok, digest) is None
    empty_status_tok = _der(0x30, _der(0x30, b"\x02\x00") + _cms_tsr(digest, real_iso)[2:])
    assert lv.tsa_time(empty_status_tok, digest) is None
    bare_tok = _der(0x30, _der(0x30, _der(0x02, b"\x00")) + spoof_tst)
    assert lv.tsa_time(bare_tok, digest) is None

    # End-to-end cryptographic check with real openssl ts -reply + spoofed PKIStatusInfo.statusString
    exe = lv.openssl_path()
    if exe:
        cfg = tmp_path / "ts.cnf"
        cfg.write_text(
            "[tsa]\ndefault_tsa = tsa_config1\n[tsa_config1]\ndir = .\nserial = tsaserial\n"
            "crypto_device = builtin\nsigner_cert = tsa.crt\ncerts = tsa.crt\nsigner_key = tsa.key\n"
            "signer_digest = sha256\ndefault_policy = 1.2.3.4.1\ndigests = sha256\naccuracy = secs:1\n"
            "ordering = no\ness_cert_id_chain = no\n[req]\ndistinguished_name = dn\n[dn]\nCN = Test TSA\n"
            "[v3_tsa]\nbasicConstraints = CA:FALSE\nkeyUsage = digitalSignature\nextendedKeyUsage = critical,timeStamping\n",
            encoding="utf-8",
        )
        (tmp_path / "tsaserial").write_text("01\n", encoding="utf-8")
        env = lv.openssl_env()
        subprocess.run(
            [exe, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp_path / "tsa.key"),
             "-out", str(tmp_path / "tsa.crt"), "-days", "1", "-subj", "/CN=Test TSA",
             "-config", str(cfg), "-extensions", "v3_tsa"],
            check=True, cwd=str(tmp_path), env=env, capture_output=True,
        )
        (tmp_path / "req.tsq").write_bytes(L.tsa_request(digest, b"\x02" * 8))
        subprocess.run(
            [exe, "ts", "-reply", "-config", str(cfg), "-queryfile", str(tmp_path / "req.tsq"), "-out", str(tmp_path / "resp.tsr")],
            check=True, cwd=str(tmp_path), env=env, capture_output=True,
        )
        orig = (tmp_path / "resp.tsr").read_bytes()
        t_orig = lv.tsa_time(orig, digest)
        assert t_orig is not None and t_orig > 1_700_000_000
        # Splice spoofed UTF8String statusString into PKIStatusInfo while keeping signed ContentInfo byte-identical
        _, s0, e0 = lv._tlv(orig, 0)
        _, pki_s, pki_e = lv._tlv(orig, s0, e0)
        new_pki = _der(0x30, orig[pki_s:pki_e] + _der(0x30, _der(0x0C, spoof_encap)))
        tampered = _der(0x30, new_pki + orig[pki_e:e0])
        tampered_path = tmp_path / "tampered.tsr"
        tampered_path.write_bytes(tampered)
        assert lv.tsa_signed(tampered_path, digest.hex(), [str(tmp_path / "tsa.crt")]) is True
        assert lv.tsa_time(tampered, digest) == pytest.approx(t_orig)


# ------------------------------------------------------------------------------------------------ 6d. fills_problems negative offsets
def test_b4_6d_fills_problems_rejects_negative_and_inverted_byte_offsets():
    base = {"seq": 2, "t": "2026-11-08T12:00:00Z", "code": {"f": "a"}}
    pin_hash = "a" * 64

    # Negative pin offsets (previously bypassed to - from == 0)
    sources: dict = {}
    p_neg_pin = lv.fills_problems({**base, "sources": {"j": {"file": "j.jsonl", "from": -10, "to": -10, "text": "", "pin": pin_hash}}}, sources)
    assert p_neg_pin and "j" not in sources

    # Negative start with positive end
    p_neg_span = lv.fills_problems({**base, "sources": {"j": {"file": "j.jsonl", "from": -2, "to": 2, "text": "abc\n"}}}, {})
    assert p_neg_span

    # Inverted range (from > to)
    p_inv = lv.fills_problems({**base, "sources": {"j": {"file": "j.jsonl", "from": 10, "to": 5, "text": ""}}}, {})
    assert p_inv

    # Booleans must not sneak past isinstance(..., int)
    p_bool = lv.fills_problems({**base, "sources": {"j": {"file": "j.jsonl", "from": False, "to": True, "text": "\n"}}}, {})
    assert p_bool

    # Valid pin + continuation still pass cleanly
    valid_sources: dict = {}
    assert lv.fills_problems({**base, "sources": {"j": {"file": "j.jsonl", "from": 0, "to": 0, "text": "", "pin": pin_hash}}}, valid_sources) == []
    assert lv.fills_problems({**base, "seq": 3, "sources": {"j": {"file": "j.jsonl", "from": 0, "to": 4, "text": "abc\n"}}}, valid_sources) == []


# ------------------------------------------------------------------------------------------------ 7. keepalive.ps1 PID identity check
def test_b4_7_keepalive_restart_verifies_pid_identity_and_rejects_reused_or_foreign_pid(tmp_path):
    ka = (ROOT / "scripts" / "keepalive.ps1").read_text(encoding="utf-8")
    assert "function Get-ApexLockState(" in ka and "function Test-ManagedApexProcess(" in ka
    restart_block = ka[ka.index("$restartFlag = "):ka.index("# Paper limits work without keys")]
    assert "Test-ManagedApexProcess $root $python $n $procId $pidFile" in restart_block
    assert restart_block.index("Test-ManagedApexProcess") < restart_block.index("Stop-Process")
    assert "Get-ApexLockState $root $python $n" in restart_block and "if ($lockState -ne 1)" in restart_block

    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell or os.name != "nt":
        pytest.skip("Windows PowerShell required for live Test-ManagedApexProcess behavioral check")

    fn_src = ka[ka.index("function Get-ApexLockState("):ka.index("\n# A restart the owner asked for:")]

    # Build an isolated fake checkout root with a controllable apex.singleton module
    fake_root = tmp_path / "checkout_a"
    other_root = tmp_path / "checkout_b"
    (fake_root / "apex").mkdir(parents=True)
    (other_root).mkdir(parents=True)
    (fake_root / "apex" / "__init__.py").write_text("", encoding="utf-8")
    held_flag = fake_root / "HELD_FLAG"
    (fake_root / "apex" / "singleton.py").write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path(__file__).resolve().parents[1] / 'HELD_FLAG'\n"
        "sys.exit(0 if p.exists() else 1)\n",
        encoding="utf-8",
    )
    pid_file = fake_root / "stack_testnet.pid"

    def run_check(pid: int, loop_name: str = "stack_testnet") -> str:
        cmd = (
            f"{fn_src}\n"
            f"Test-ManagedApexProcess '{fake_root}' '{sys.executable}' '{loop_name}' {pid} '{pid_file}'"
        )
        r = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True, timeout=20)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout.strip()

    procs: list[subprocess.Popen] = []
    try:
        # 1) Unrelated python process (reused PID) -> MUST return False even when lock held and pidfile fresh
        held_flag.write_text("1", encoding="utf-8")
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=str(fake_root))
        procs.append(unrelated)
        pid_file.write_text(f"{unrelated.pid}\n", encoding="utf-8")
        assert run_check(unrelated.pid) == "False"

        # 2) Managed-looking command line running inside fake_root -> True when lock held + fresh pidfile
        managed = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "apex.live.stack_testnet", "--loop"],
            cwd=str(fake_root),
        )
        procs.append(managed)
        time.sleep(0.2)
        pid_file.write_text(f"{managed.pid}\n", encoding="utf-8")
        assert run_check(managed.pid, "stack_testnet") == "True"
        assert run_check(managed.pid, "fast_watch") == "False"  # wrong module for loop name

        # 3) Lock released (free) -> MUST return False
        held_flag.unlink()
        assert run_check(managed.pid, "stack_testnet") == "False"
        held_flag.write_text("1", encoding="utf-8")

        # 4) PID created AFTER pidfile (reused PID timestamp) -> MUST return False
        old_ts = time.time() - 120
        os.utime(pid_file, (old_ts, old_ts))
        assert run_check(managed.pid, "stack_testnet") == "False"

        # 5) Foreign checkout CWD MUST return False directly WITHOUT falling through even if CommandLine mentions fake_root
        foreign = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "apex.live.stack_testnet", str(fake_root)],
            cwd=str(other_root),
        )
        procs.append(foreign)
        time.sleep(0.2)
        pid_file.write_text(f"{foreign.pid}\n", encoding="utf-8")
        assert run_check(foreign.pid, "stack_testnet") == "False"

        # 6) Cross-session RESTART deferral: held singleton lock with failed identity check preserves RESTART flag
        (fake_root / "state" / "testnet").mkdir(parents=True, exist_ok=True)
        (fake_root / "state" / "locks").mkdir(parents=True, exist_ok=True)
        (fake_root / "state" / "hl_core_exec").mkdir(parents=True, exist_ok=True)
        restart_flag = fake_root / "state" / "testnet" / "RESTART"
        restart_flag.write_text("owner", encoding="utf-8")
        (fake_root / "state" / "locks" / "stack_testnet.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
        held_flag.write_text("1", encoding="utf-8")
        restart_loop = ka[ka.index("$restartFlag = "):ka.index("\n# One machine per account")]
        ops_path = ROOT / "scripts" / "apex_ops.ps1"
        ps_cmd = (
            f"$root = '{fake_root}'\n"
            f"$python = '{sys.executable}'\n"
            f"$log = '{fake_root / 'state' / 'testnet' / 'keepalive.log'}'\n"
            f"function Note($t) {{ Add-Content -Path $log -Value $t }}\n"
            f". '{ops_path}'\n"
            f"{fn_src}\n"
            f"{restart_loop}\n"
        )
        r_defer = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", ps_cmd], capture_output=True, text=True, timeout=20)
        assert r_defer.returncode == 0, r_defer.stdout + r_defer.stderr
        assert restart_flag.exists(), "RESTART flag must stay when singleton lock is still held in another session"
        assert unrelated.poll() is None, "unrelated python process must not be killed"

        # When singleton lock is free (exit 1), stale PID is skipped without killing unrelated proc and RESTART is cleared
        held_flag.unlink()
        r_clear = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", ps_cmd], capture_output=True, text=True, timeout=20)
        assert r_clear.returncode == 0, r_clear.stdout + r_clear.stderr
        assert not restart_flag.exists(), "RESTART flag should clear once all loop locks are free"
        assert unrelated.poll() is None
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


# ------------------------------------------------------------------------------------------------ 8. install_all_tasks.ps1 nonzero exit
def test_b4_8_install_all_tasks_exits_nonzero_when_any_item_failed(tmp_path):
    src = (ROOT / "scripts" / "install_all_tasks.ps1").read_text(encoding="utf-8")
    assert "if ($code -eq 0) { $code = 1 }" in src
    assert "Finish 0" not in src
    assert "$failedCount = @($rows | Where-Object { $_.Result -like \"FAILED*\" }).Count" in src

    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell required for live Finish exit-code behavioral check")

    helper_src = src[src.index("$rows = New-Object"):src.index("$admin = (")]
    tail_src = src[src.index("$failedCount ="):]

    def run_summary(rows_cmd: str, call_tail: bool) -> subprocess.CompletedProcess:
        body = (
            f"$root = '{tmp_path}'\n"
            f"$User = 'TEST\\\\user'\n"
            f"$NoPause = $true\n"
            f"{helper_src}\n"
            f"{rows_cmd}\n"
            + (tail_src if call_tail else "Finish 0\n")
        )
        return subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", body], capture_output=True, text=True, timeout=20)

    # All tasks OK -> exit 0
    ok_res = run_summary('Row "APEX keepalive" "installed (new, runs as S4U)"', call_tail=True)
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr

    # Any FAILED item -> exit 1 (both via tail and via direct Finish 0)
    bad_rows = 'Row "APEX keepalive" "installed (new, runs as S4U)"\nRow "APEX fund" "FAILED: Access is denied"'
    fail_tail = run_summary(bad_rows, call_tail=True)
    assert fail_tail.returncode == 1, fail_tail.stdout + fail_tail.stderr
    fail_direct = run_summary(bad_rows, call_tail=False)
    assert fail_direct.returncode == 1, fail_direct.stdout + fail_direct.stderr
    assert "FAILED: Access is denied" in (tmp_path / "logs" / "install_tasks.txt").read_text(encoding="utf-8")
