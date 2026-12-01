"""Offline deterministic tests for APEX Institutional Investor DDQ & Verified Data-Room Packager.

Covers:
  - All 8 AIMA DDQ sections populated against both an empty temp dir and the real repo root
  - Strict NaN-free JSON serialization (`json.dumps(..., allow_nan=False)`)
  - Zero external `http://` / `https://` CDN URLs and zero `<script>` tags in rendered HTML
  - Validated APEX theme CSS custom properties (`licensing.render_theme_css`) and CSS injection defense
  - HTMLParser DOM XSS escaping audit on hostile `firm_name` / `tagline` / brand inputs
  - Poison-secret open-guard verification (planting `state/app/token`, `.env`, `state/mainnet/run.ps1`,
    `state/app/viewers.json`, `state/app/remote.json`, `*.key`) asserting ZERO reads and ZERO leakage
    into JSON, Markdown, or HTML
  - CLI `python -m apex.app.ddq_packager --root ... --format {json,md,html}` exit 0 & zero disk writes
"""
from __future__ import annotations

import builtins
import io
import json
import re
import socket
import subprocess
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Tuple

import pytest

from apex.app import ddq_packager as DDQ
from apex.app import licensing as LIC
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXED_UTC = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)

ADDR40_RE = re.compile(r"0[xX][0-9a-fA-F]{40}(?![0-9a-fA-F])")
HEX64_RE = re.compile(r"0[xX][0-9a-fA-F]{64}(?![0-9a-fA-F])")
HTTP_URL_RE = re.compile(r"https?://", re.IGNORECASE)
PROTO_REL_RE = re.compile(r"(?<![A-Za-z0-9:])//[A-Za-z0-9][A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class _DOMAuditParser(HTMLParser):
    """Strict HTML DOM collector to detect injected tags, event handlers, or executable URIs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.attrs: List[Tuple[str, str, str]] = []
        self.text_chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        t = tag.lower()
        self.tags.append(t)
        for k, v in attrs:
            self.attrs.append((t, k.lower(), "" if v is None else str(v)))

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        self.text_chunks.append(data)


@pytest.fixture(autouse=True)
def block_all_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hard guarantee: zero live network / socket calls are ever attempted."""

    def _blocked(*args, **kwargs):
        raise AssertionError("Live network/socket call attempted during offline DDQ packaging")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)


def test_all_8_sections_populated_against_empty_temp_dir(tmp_path: Path) -> None:
    payload = DDQ.build_ddq_payload(root=tmp_path, now_utc=FIXED_UTC)

    assert payload["schema_version"] == 1
    assert payload["tool"] == "apex.app.ddq_packager"
    assert payload["generated_at_utc"] == "2026-11-22T12:00:00+00:00"
    assert payload["section_count"] == 8
    assert payload["section_order"] == list(DDQ.DDQ_SECTION_ORDER)
    assert payload["data_room_guarantees"]["read_only"] is True
    assert payload["data_room_guarantees"]["offline_only"] is True
    assert payload["data_room_guarantees"]["zero_secret_file_reads"] is True
    assert payload["data_room_guarantees"]["zero_external_cdns"] is True
    assert payload["data_room_guarantees"]["owner_signoff_required"] is True

    sections = payload["sections"]
    assert list(sections.keys()) == list(DDQ.DDQ_SECTION_ORDER)
    for idx, sec_key in enumerate(DDQ.DDQ_SECTION_ORDER, 1):
        sec = sections[sec_key]
        assert sec["number"] == idx
        assert sec["id"] == sec_key
        assert isinstance(sec["title"], str) and sec["title"]
        assert sec["status"] in (DDQ.STATUS_VERIFIED, DDQ.STATUS_ATTENTION, DDQ.STATUS_INCOMPLETE)
        assert isinstance(sec["summary"], str) and sec["summary"]
        assert isinstance(sec["facts"], dict) and len(sec["facts"]) > 0
        assert isinstance(sec["qa"], list) and len(sec["qa"]) == 3
        for item in sec["qa"]:
            assert item["q_id"].startswith(f"{idx}.")
            assert item["question"]
            assert item["answer"]

    # Strict NaN-free JSON serialization
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded["section_count"] == 8

    # Clean Markdown & HTML rendering even on an empty temp dir
    md = DDQ.render_ddq_markdown(payload)
    html_doc = DDQ.render_ddq_html(payload)
    for sec_key in DDQ.DDQ_SECTION_ORDER:
        _, title = DDQ.SECTION_META[sec_key]
        assert title in md
        assert title.replace("&", "&amp;") in html_doc

    # Zero disk writes in tmp_path
    assert list(tmp_path.iterdir()) == []


def test_all_8_sections_populated_against_real_repo_root() -> None:
    payload = DDQ.build_ddq_payload(root=REPO_ROOT, now_utc=FIXED_UTC)

    assert payload["section_count"] == 8
    # On a clean checkout without live ledger/data/readiness.json, go-live honestly reports BLOCKED -> INCOMPLETE
    assert payload["overall_status"] in (DDQ.STATUS_VERIFIED, DDQ.STATUS_ATTENTION, DDQ.STATUS_INCOMPLETE)
    assert payload["section_counts"]["incomplete"] <= 2

    secs = payload["sections"]
    assert list(secs.keys()) == list(DDQ.DDQ_SECTION_ORDER)

    # Section 1: Firm & Architecture
    s1 = secs["firm_and_architecture"]
    assert s1["status"] == DDQ.STATUS_VERIFIED
    assert s1["facts"]["owner_signoff_required"] is True
    assert s1["facts"]["intafaced_adapter_decoupled"] is True

    # Section 2: Strategy & Research Discipline
    s2 = secs["strategy_and_research_discipline"]
    assert s2["status"] == DDQ.STATUS_VERIFIED
    assert s2["facts"]["registry_trials"] == REGISTRY_TRIALS
    assert s2["facts"]["trials_file_present_in_root"] is True
    assert s2["facts"]["strategy_engine_count"] >= 15
    assert s2["facts"]["strategy_purity_audit_passed"] is True
    assert s2["facts"]["orchestrator_live_authorized_defaults"] == 0

    # Section 3: Risk Management & Hard Caps
    s3 = secs["risk_management_and_hard_caps"]
    assert s3["status"] == DDQ.STATUS_VERIFIED
    assert s3["facts"]["pilot_hard_cap_usd"] == 250000.0
    assert s3["facts"]["pilot_max_gross_leverage"] == 2.0
    assert s3["facts"]["pilot_max_coin_fraction"] == 0.05
    assert s3["facts"]["fail_closed_risk_guard"] is True
    assert s3["facts"]["explicit_arm_gate"] is True

    # Section 4: Execution & Multi-Venue OMS
    # The owner's 2026-12-01 launch sign-off ships 19 of 21 OMS switches ON. ops_go_live gate 2 compares the file with that signed posture
    # (tuesday_golive_preflight.LAUNCH_POSTURE_ON), so the shipped posture is VERIFIED and only drift from it would read ATTENTION
    s4 = secs["execution_and_multi_venue_oms"]
    assert s4["facts"]["oms_safety_gate_status"] == "PASS" and s4["facts"]["multi_venue_gate_status"] == "PASS"
    assert s4["facts"]["oms_launch_posture_match"] is True
    assert s4["status"] == DDQ.STATUS_VERIFIED
    assert s4["facts"]["ccxt_total_venues"] == 110
    assert s4["facts"]["ccxt_active_vertical_count"] == 5
    assert s4["facts"]["intafaced_adapter_ready"] is True
    on = s4["facts"]["oms_switches_default_on"]
    assert len(on) == 19 and on == sorted(on) and not {"STAGGER_FULL_PASS", "TESTNET_HALT_PER_ORDER"} & set(on)

    # Section 5: Custody & Key Security
    s5 = secs["custody_and_key_security"]
    assert s5["status"] == DDQ.STATUS_VERIFIED
    assert s5["facts"]["static_security_audit_ok"] is True
    assert s5["facts"]["critical_violations"] == 0
    assert s5["facts"]["total_files_scanned"] > 0

    # Section 6: Operational Resilience & Failover (ATTENTION/INCOMPLETE when empty checkout lacks readiness/ledger)
    s6 = secs["operational_resilience_and_failover"]
    assert s6["status"] in (DDQ.STATUS_VERIFIED, DDQ.STATUS_ATTENTION, DDQ.STATUS_INCOMPLETE)
    assert s6["facts"]["recovery_create_verify_restore"] is True
    assert s6["facts"]["recovery_excludes_secrets_and_armed"] is True
    assert s6["facts"]["image_pins_verifier_guards"] is True

    # Section 7: Independent Cryptographic Verification (INCOMPLETE on clean checkout without state/ledger/ledger.jsonl)
    s7 = secs["independent_cryptographic_verification"]
    assert s7["status"] in (DDQ.STATUS_VERIFIED, DDQ.STATUS_ATTENTION, DDQ.STATUS_INCOMPLETE)
    assert s7["facts"]["ledger_code_present"] is True
    assert s7["facts"]["fund_admin_accounting_present"] is True

    # Section 8: Commercial Licensing Tiers
    s8 = secs["commercial_licensing_tiers"]
    assert s8["status"] == DDQ.STATUS_VERIFIED
    assert s8["facts"]["tier_count"] == len(LIC.TIERS)
    assert s8["facts"]["all_tiers_lp_viewer_locked_readonly"] is True
    assert len(s8["facts"]["tier_matrix"]) == len(LIC.TIERS)
    assert all(row["lp_viewer_hard_locked_readonly"] is True for row in s8["facts"]["tier_matrix"])

    # Strict allow_nan=False JSON serialization
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    assert f'"registry_trials": {REGISTRY_TRIALS}' in encoded


def test_html_zero_cdn_urls_zero_scripts_and_validated_theme_css(tmp_path: Path) -> None:
    payload = DDQ.build_ddq_payload(
        root=tmp_path,
        brand_cfg={
            "firm_name": "Meridian Institutional Partners",
            "tagline": "Market-Neutral Quantitative Desk",
            "theme": "institutional-slate",
            "css_vars": {
                "--accent": "#d4af37",
                "--bg": "red; background: url(https://evil.example/a.css)",  # hostile CSS must be ignored
                "--injected": "#ffffff",  # unknown var must be ignored
            },
        },
        now_utc=FIXED_UTC,
    )
    html_doc = DDQ.render_ddq_html(payload)

    assert html_doc.lstrip().startswith("<!DOCTYPE html>")
    assert "@page" in html_doc
    assert "@media print" in html_doc

    # Theme CSS custom properties from licensing.render_theme_css must be embedded
    expected_root_css = LIC.render_theme_css("institutional-slate", overrides={"--accent": "#d4af37"})
    assert expected_root_css in html_doc
    assert "--injected" not in html_doc
    assert "url(" not in html_doc.lower()

    # Zero external CDN / HTTP(S) URLs and zero <script> tags
    assert not HTTP_URL_RE.search(html_doc), "External http(s):// URL found in DDQ HTML"
    assert not PROTO_REL_RE.search(html_doc), "Protocol-relative external URL found in DDQ HTML"
    assert "<script" not in html_doc.lower(), "<script tag found in DDQ HTML"

    parser = _DOMAuditParser()
    parser.feed(html_doc)
    assert "script" not in parser.tags
    assert "iframe" not in parser.tags
    assert "link" not in parser.tags


def test_htmlparser_xss_escaping_on_hostile_brand_inputs(tmp_path: Path) -> None:
    hostile_firm = '<script>alert("firm_xss")</script>"><img src=x onerror=alert(1)>Hostile Firm'
    hostile_tagline = (
        '<svg/onload=alert("tag_xss")> '
        'Click https://evil.example/cdn.js javascript:alert(2) '
        f'wallet 0x{"ab12cd34" * 5}'
    )
    hostile_prepared = '"><iframe src="https://attacker.invalid/frame"></iframe>Allocators'

    payload = DDQ.build_ddq_payload(
        root=tmp_path,
        brand_cfg={
            "firm_name": hostile_firm,
            "tagline": hostile_tagline,
            "prepared_for": hostile_prepared,
            "classification": '<b onmouseover="alert(3)">CLASS</b>',
            "theme": "bloomberg-amber",
        },
        now_utc=FIXED_UTC,
    )
    html_doc = DDQ.render_ddq_html(payload)
    md_doc = DDQ.render_ddq_markdown(payload)
    json_doc = json.dumps(payload, allow_nan=False, sort_keys=True)

    # Parse HTML with stdlib HTMLParser and verify zero executable / injected elements or handlers
    parser = _DOMAuditParser()
    parser.feed(html_doc)

    forbidden_tags = {"script", "img", "svg", "iframe", "object", "embed", "applet", "form"}
    present_forbidden = sorted(forbidden_tags.intersection(parser.tags))
    assert present_forbidden == [], f"Injected HTML tags found in parsed DOM: {present_forbidden}"

    for tag, attr_name, attr_val in parser.attrs:
        assert not attr_name.startswith("on"), f"Inline event handler {attr_name} found on <{tag}>"
        assert "javascript:" not in attr_val.lower(), f"javascript: URI found in {tag}.{attr_name}"
        assert not HTTP_URL_RE.search(attr_val), f"External HTTP(S) URL found in {tag}.{attr_name}"

    # Verify raw angle brackets from hostile strings were escaped cleanly and text survived safely
    assert "&lt;script&gt;alert(&quot;firm_xss&quot;)&lt;/script&gt;" in html_doc
    assert "Hostile Firm" in "".join(parser.text_chunks)
    assert "evil.example" not in html_doc
    assert "attacker.invalid" not in html_doc
    assert not HTTP_URL_RE.search(html_doc)
    assert not HTTP_URL_RE.search(md_doc)
    assert not HTTP_URL_RE.search(json_doc)
    assert not ADDR40_RE.search(html_doc)
    assert not ADDR40_RE.search(md_doc)
    assert not ADDR40_RE.search(json_doc)


def test_poison_secret_open_guard_zero_reads_and_zero_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinels = {
        "token": "POISON_APP_TOKEN_987654321",
        "token_bak": "POISON_APP_TOKEN_BAK_123123",
        "dotenv": "POISON_DOTENV_SECRET_456789",
        "run_ps1": "POISON_MAINNET_RUNPS1_777888",
        "viewers": "POISON_VIEWERS_TOKEN_222333",
        "remote": "POISON_REMOTE_TAILNET_444555",
        "alerts": "POISON_ALERTS_HOOK_666777",
        "keyfile": "POISON_PRIVATE_KEYFILE_999000",
        "server_key": "POISON_SERVER_KEY_111222",
    }
    addr_1 = "0x" + "a1b2c3d4" * 5  # 40 hex chars
    addr_2 = "0x" + "f0e1d2c3" * 5  # 40 hex chars
    key_64 = "0x" + "deadbeef" * 8  # 64 hex chars

    # Plant forbidden secret files across standard APEX locations
    app_dir = tmp_path / "state" / "app"
    app_dir.mkdir(parents=True)
    mainnet_dir = tmp_path / "state" / "mainnet"
    mainnet_dir.mkdir(parents=True)
    ledger_dir = tmp_path / "state" / "ledger"
    ledger_dir.mkdir(parents=True)

    planted_secret_files = [
        (tmp_path / ".env", f"HL_MAINNET_AGENT_KEY={sentinels['dotenv']}\nWALLET={addr_1}\n"),
        (app_dir / "token", f"Bearer {sentinels['token']}\n"),
        (app_dir / "token.bak", f"{sentinels['token_bak']}\n"),
        (app_dir / "viewers.json", json.dumps({"viewers": [{"name": "LP", "token": sentinels["viewers"]}]})),
        (app_dir / "remote.json", json.dumps({"on": True, "hosts": [f"{sentinels['remote']}.ts.net"]})),
        (app_dir / "alerts.json", json.dumps({"alert_url": f"https://hook.invalid/{sentinels['alerts']}"})),
        (app_dir / "abliteration.key", f"-----BEGIN PRIVATE KEY-----\n{sentinels['keyfile']}\n-----END PRIVATE KEY-----\n"),
        (mainnet_dir / "run.ps1", f"$env:HL_MAINNET_AGENT_KEY='{sentinels['run_ps1']}'\n$k='{key_64}'\n"),
        (mainnet_dir / "server_key.json", json.dumps({"secret": sentinels["server_key"], "key": key_64})),
    ]
    for path, content in planted_secret_files:
        path.write_text(content, encoding="utf-8")

    # Also plant non-secret operational files with embedded 0x addresses to confirm active scrubbing
    (mainnet_dir / "config.json").write_text(
        json.dumps({
            "address": addr_1,
            "agent_address": addr_2,
            "cap_usd": 5000,
            "max_dd": 0.10,
            "max_day": 0.03,
            "exch_stops": True,
        }),
        encoding="utf-8",
    )
    (ledger_dir / "ledger.jsonl").write_text(
        json.dumps({
            "seq": 0,
            "t": "2026-11-22T00:00:00Z",
            "kind": "genesis",
            "registry": {"books": {f"pilot_{addr_1}": {}}},
        }) + "\n",
        encoding="utf-8",
    )

    forbidden_resolved = {p.resolve() for p, _ in planted_secret_files}
    opened_forbidden: List[str] = []

    real_builtins_open = builtins.open
    real_io_open = io.open
    real_path_open = Path.open

    def _check_target(target) -> None:
        try:
            res = Path(target).resolve()
        except Exception:
            return
        if res in forbidden_resolved:
            opened_forbidden.append(res.as_posix())
            raise AssertionError(f"DDQ packager attempted to open forbidden secret file: {res}")

    def _guarded_builtins_open(file, *args, **kwargs):
        _check_target(file)
        return real_builtins_open(file, *args, **kwargs)

    def _guarded_io_open(file, *args, **kwargs):
        _check_target(file)
        return real_io_open(file, *args, **kwargs)

    def _guarded_path_open(self, *args, **kwargs):
        _check_target(self)
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _guarded_builtins_open)
    monkeypatch.setattr(io, "open", _guarded_io_open)
    monkeypatch.setattr(Path, "open", _guarded_path_open)

    # Confirm is_secret_path flags every planted file directly
    for p, _ in planted_secret_files:
        assert DDQ.is_secret_path(p, tmp_path) is True, f"is_secret_path missed {p}"

    payload = DDQ.build_ddq_payload(root=tmp_path, now_utc=FIXED_UTC)
    json_blob = json.dumps(payload, indent=2, allow_nan=False, sort_keys=True)
    md_blob = DDQ.render_ddq_markdown(payload)
    html_blob = DDQ.render_ddq_html(payload)

    assert opened_forbidden == [], f"Forbidden secret files were opened: {opened_forbidden}"

    for fmt_name, blob in (("json", json_blob), ("markdown", md_blob), ("html", html_blob)):
        assert not ADDR40_RE.search(blob), f"0x[40hex] address leaked in {fmt_name}"
        assert not HEX64_RE.search(blob), f"0x[64hex] key leaked in {fmt_name}"
        assert not HTTP_URL_RE.search(blob), f"External http(s):// URL leaked in {fmt_name}"
        for label, sentinel in sentinels.items():
            assert sentinel not in blob, f"Poison secret '{label}' leaked in {fmt_name}"


def test_renderers_scrub_directly_injected_secrets_urls_and_nans() -> None:
    poisoned_payload = {
        "schema_version": 1,
        "standard": DDQ.DDQ_STANDARD,
        "generated_at_utc": "2026-11-22T12:00:00+00:00",
        "section_order": ["firm_and_architecture"],
        "overall_status": DDQ.STATUS_ATTENTION,
        "section_counts": {"verified": 0, "attention": 1, "incomplete": 0, "total": 1},
        "executive_summary": (
            f"Wallet 0x{'11223344' * 5} key 0x{'55667788' * 8} "
            "Bearer topSecretBearer999999 sk-live-abcdefghijklmnop "
            "https://leak.example/secret"
        ),
        "metadata": {
            "firm_name": "Clean Firm",
            "product_name": "APEX",
            "tagline": "Test",
            "theme": "unknown-theme-name",
            "api_key": "SHOULD_BE_DROPPED_KEY_12345",
        },
        "sections": {
            "firm_and_architecture": {
                "number": 1,
                "id": "firm_and_architecture",
                "title": "Firm & Architecture",
                "status": DDQ.STATUS_ATTENTION,
                "summary": "Safe summary",
                "facts": {
                    "nan_metric": float("nan"),
                    "inf_metric": float("inf"),
                    "wallet_address": "0x" + "99887766" * 5,
                },
                "qa": [],
            }
        },
    }
    md = DDQ.render_ddq_markdown(poisoned_payload)
    html_doc = DDQ.render_ddq_html(poisoned_payload)

    for blob in (md, html_doc):
        assert not ADDR40_RE.search(blob)
        assert not HEX64_RE.search(blob)
        assert not HTTP_URL_RE.search(blob)
        assert "topSecretBearer999999" not in blob
        assert "sk-live-abcdefghijklmnop" not in blob
        assert "SHOULD_BE_DROPPED_KEY_12345" not in blob
        assert "leak.example" not in blob


@pytest.mark.parametrize("fmt", ("json", "md", "html"))
def test_cli_formats_exit_zero_and_zero_disk_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fmt: str
) -> None:
    before_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    rc = DDQ.main(["--root", str(tmp_path), "--format", fmt])
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    assert captured.out.strip() != ""

    if fmt == "json":
        parsed = json.loads(captured.out)
        assert parsed["section_count"] == 8
        assert parsed["section_order"] == list(DDQ.DDQ_SECTION_ORDER)
        json.dumps(parsed, allow_nan=False)
    elif fmt == "md":
        assert "Institutional Investor Due-Diligence Questionnaire (DDQ)" in captured.out
        assert "## 1. Firm & Architecture" in captured.out
        assert "## 8. Commercial Licensing Tiers" in captured.out
    else:
        assert "<!DOCTYPE html>" in captured.out
        assert "<script" not in captured.out.lower()
        assert not HTTP_URL_RE.search(captured.out)

    after_files = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after_files == before_files, "CLI performed unexpected disk writes"


def test_cli_module_subprocess_smoke(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "apex.app.ddq_packager", "--root", str(tmp_path), "--format", "json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed["section_count"] == 8
    assert list(tmp_path.iterdir()) == []
