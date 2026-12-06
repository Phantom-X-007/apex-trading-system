"""Negative-control & positive-control regression tests for Lane B security_audit hardening.

Proves each of the 4 closed Red-Team blind spots in ``apex/security_audit.py`` actually FAILS
the static audit when injected into a synthetic repo, while the real repository remains
100% green (7/7 PASS, 0 violations):
  1. mev_bot/ and contracts/ scanning (+ lockfile/build/test exclusions + public bytes32 allowlist)
  2. Bare 64-hex key assignments (without 0x) & hardcoded private RPC URL tokens
  3. AST verification of cookie attributes (HttpOnly, SameSite, Secure on remote/HTTPS) & headers
  4. Exhaustive API route classification & owner-only enforcement in apex/app/server.py
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apex import security_audit as sa

REPO_ROOT = Path(__file__).resolve().parents[1]

_DEFAULT_SERVER_PY = "\n".join([
    "import hmac",
    "COOKIE = 'apex_cc'",
    "OWNER_ONLY = ('/api/log', '/api/audit', '/api/admin/control-plane')",
    "def for_viewer(path, obj):",
    "    return obj",
    "def routes():",
    "    return {",
    "        '/api/ping': lambda q: {'ok': True},",
    "        '/api/overview': lambda q: {},",
    "        '/api/log': lambda q: {},",
    "        '/api/audit': lambda q: {},",
    "        '/api/admin/control-plane': lambda q: {},",
    "    }",
    "class Handler:",
    "    def _local(self):",
    "        return True",
    "    def _send(self, code, body, ctype, extra=None):",
    "        self.send_header('X-Content-Type-Options', 'nosniff')",
    "        self.send_header('X-Frame-Options', 'DENY')",
    "        self.send_header('Referrer-Policy', 'no-referrer')",
    "        self.send_header('Content-Security-Policy', \"default-src 'self'; script-src 'self'\")",
    "    def _ok(self, a, b):",
    "        return hmac.compare_digest(a, b)",
    "    def _get(self, url, t, hrole, q):",
    "        cookie = (",
    "            f'{COOKIE}={t}; Path=/; HttpOnly; SameSite=Strict'",
    "            if self._local()",
    "            else f'{COOKIE}={t}; Path=/; HttpOnly; SameSite=Lax; Secure'",
    "        )",
    "        if self._local():",
    "            return self._send(303, b'', 'text/plain', {'Set-Cookie': cookie})",
    "        if url.path == '/api/phone':",
    "            if hrole != 'owner':",
    "                return self._json(403, {'error': 'view-only'})",
    "            return self._json(200, {})",
    "        if url.path in OWNER_ONLY and hrole != 'owner':",
    "            return self._json(403, {'error': 'view-only'})",
    "        return for_viewer(url.path, {})",
    "    def _post(self, prole):",
    "        if prole != 'owner':",
    "            return self._json(403, {'ok': False})",
    "        return self._json(200, {'ok': True})",
]) + "\n"


def _make_clean_fixture(root: Path, server_src: str = _DEFAULT_SERVER_PY) -> None:
    for rel in (
        "apex/app/static/v2",
        "apex/desk",
        "apex/strategies",
        "scripts",
        "deploy",
        "mev_bot",
        "contracts",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "apex/app/server.py").write_text(server_src, encoding="utf-8")
    (root / "apex/app/licensing.py").write_text(
        "def resolve_workspace(cfg, role):\n"
        "    can_control = True\n"
        "    if role != 'owner':\n"
        "        can_control = False\n"
        "    return {'can_control': can_control}\n",
        encoding="utf-8",
    )
    (root / "apex/app/static/v2/index.html").write_text(
        '<!doctype html><html><head><script src="/v2/app.js"></script></head></html>\n',
        encoding="utf-8",
    )
    (root / "apex/app/static/v2/app.js").write_text("const OK = 1;\n", encoding="utf-8")
    # W66: an empty strategy_purity scan now fails, so the clean fixture carries one pure strategy module.
    (root / "apex/strategies/clean.py").write_text("def score(x):\n    return x\n", encoding="utf-8")
    (root / "contracts/Clean.sol").write_text("// SPDX-License-Identifier: MIT\npragma solidity ^0.8.24;\n", encoding="utf-8")
    (root / "mev_bot/clean.mjs").write_text("export const RPC = 'https://rpc.hyperliquid.xyz/evm';\n", encoding="utf-8")


# --------------------------------------------------------------------------- 0. Clean real repo baseline
def test_real_repo_passes_hardened_audit_and_scans_mev_and_contracts() -> None:
    report = sa.run_audit(REPO_ROOT)
    assert report["ok"] is True, f"Unexpected audit findings: {report['findings']}"
    assert len(report["checks"]) == 7
    assert all(info["passed"] and info["violations"] == 0 for info in report["checks"].values())
    scanned = {p.relative_to(REPO_ROOT).as_posix() for p in sa._iter_source_files(REPO_ROOT)}
    assert "contracts/ApexAtomicFlashExecutor.sol" in scanned
    assert "mev_bot/keeper_engine.mjs" in scanned
    assert "mev_bot/setup_tokyo_vps.sh" in scanned
    assert "mev_bot/package-lock.json" not in scanned
    assert not any(p.startswith(("mev_bot/node_modules/", "mev_bot/test/", "mev_bot/artifacts/", "mev_bot/cache/", "mev_bot/out/")) for p in scanned)


# --------------------------------------------------------------------------- 1. Blind spot #1: mev_bot/ & contracts/
@pytest.mark.parametrize(
    ("rel_path", "payload", "expected_id"),
    [
        ("contracts/Leak.sol", 'bytes32 constant K = 0x' + 'ab' * 32 + ';\n', "hardcoded_secrets.hex64_key"),
        ("mev_bot/keeper.mjs", 'const APEX_DEPLOYER_KEY = "' + 'cd' * 32 + '";\n', "hardcoded_secrets.bare_hex64_key"),
        ("mev_bot/helper.js", 'const KEY = "0x' + 'ef' * 32 + '";\n', "hardcoded_secrets.hex64_key"),
        ("mev_bot/deploy.sh", 'export APEX_OPERATOR_KEY=' + '12' * 32 + '\n', "hardcoded_secrets.bare_hex64_key"),
        ("mev_bot/run_bot.ps1", '$env:APEX_SEARCHER_KEY = "' + '34' * 32 + '"\n', "hardcoded_secrets.bare_hex64_key"),
        ("mev_bot/tool.py", 'PRIVATE_KEY = "' + '56' * 32 + '"\n', "hardcoded_secrets.bare_hex64_key"),
    ],
)
def test_blindspot1_detects_secrets_in_mev_bot_and_contracts(
    tmp_path: Path, rel_path: str, payload: str, expected_id: str
) -> None:
    _make_clean_fixture(tmp_path)
    (tmp_path / rel_path).write_text(payload, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    ids = {f["check_id"] for f in report["findings"]}
    assert expected_id in ids
    assert any(f["file"] == rel_path for f in report["findings"])


def test_blindspot1_excludes_build_test_lock_dirs_and_allows_launch_lock_hashes(tmp_path: Path) -> None:
    _make_clean_fixture(tmp_path)
    fake_hex = "0x" + "99" * 32
    for excluded in (
        "mev_bot/node_modules/pkg/index.js",
        "mev_bot/artifacts/Apex.json",
        "mev_bot/test/unit/fixture.mjs",
        "mev_bot/cache/solidity.json",
        "mev_bot/out/contract.json",
        "mev_bot/package-lock.json",
        "mev_bot/yarn.lock",
        "mev_bot/.env",
    ):
        p = tmp_path / excluded
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"PRIVATE_KEY={fake_hex}\n", encoding="utf-8")
    (tmp_path / "mev_bot/launch_lock.json").write_text(
        '{"expectedBytecodeSha256": "' + '77' * 32 + '", "files": {"a.mjs": "' + '88' * 32 + '"}}\n',
        encoding="utf-8",
    )
    assert sa.run_audit(tmp_path)["ok"] is True


def test_blindspot1_known_public_bytes32_still_flagged_if_assigned_to_key_var(tmp_path: Path) -> None:
    _make_clean_fixture(tmp_path)
    pub_topic = "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0"
    (tmp_path / "mev_bot/topic.mjs").write_text(f'const BORROW_TOPIC = "{pub_topic}";\n', encoding="utf-8")
    assert sa.run_audit(tmp_path)["ok"] is True

    (tmp_path / "mev_bot/topic.mjs").write_text(f'const PRIVATE_KEY = "{pub_topic}";\n', encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert "hardcoded_secrets.hex64_key" in {f["check_id"] for f in report["findings"]}


# --------------------------------------------------------------------------- 2. Blind spot #2: bare 64-hex & private RPC URLs
@pytest.mark.parametrize(
    "var_name",
    ["APEX_DEPLOYER_KEY", "APEX_OPERATOR_KEY", "APEX_SEARCHER_KEY", "HL_MAINNET_AGENT_KEY", "PRIVATE_KEY"],
)
def test_blindspot2_catches_bare_64hex_quoted_and_unquoted_key_assignments(tmp_path: Path, var_name: str) -> None:
    _make_clean_fixture(tmp_path)
    bare_hex = "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"
    (tmp_path / "scripts/unquoted.sh").write_text(f"{var_name}={bare_hex}\n", encoding="utf-8")
    rep1 = sa.run_audit(tmp_path)
    assert rep1["ok"] is False
    assert "hardcoded_secrets.bare_hex64_key" in {f["check_id"] for f in rep1["findings"]}

    (tmp_path / "scripts/unquoted.sh").unlink()
    (tmp_path / "apex/quoted.py").write_text(f'{var_name} = "{bare_hex}"\n', encoding="utf-8")
    rep2 = sa.run_audit(tmp_path)
    assert rep2["ok"] is False
    assert "hardcoded_secrets.bare_hex64_key" in {f["check_id"] for f in rep2["findings"]}


@pytest.mark.parametrize(
    "rpc_url",
    [
        "https://hyper-node.quiknode.pro/a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2/",
        "https://quiknode.pro/a1b2c3d4e5f6a1b2c3d4/",
        "wss://eth-mainnet.g.alchemy.com/v2/AlchLiveToken9876543210",
        "https://alchemy.com/v2/AlchLiveToken987654",
        "https://mainnet.infura.io/v3/0123456789abcdef0123456789abcdef",
        "https://nd-111-222-333.p2pify.com/abcdef0123456789abcdef0123456789",
        "https://mainnet.helius-rpc.com/?api-key=12345678-1234-1234-1234-123456789abc",
    ],
)
def test_blindspot2_catches_hardcoded_private_rpc_urls(tmp_path: Path, rpc_url: str) -> None:
    _make_clean_fixture(tmp_path)
    (tmp_path / "mev_bot/rpc.mjs").write_text(f'const RPC = "{rpc_url}";\n', encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert "hardcoded_secrets.private_rpc_url" in {f["check_id"] for f in report["findings"]}


def test_blindspot2_allows_rpc_placeholders_and_sha256_digests(tmp_path: Path) -> None:
    _make_clean_fixture(tmp_path)
    (tmp_path / "mev_bot/env.example").write_text(
        "APEX_HYPEREVM_RPC_URL=https://my-node.quiknode.pro/YOUR_QUICKNODE_TOKEN/\n"
        "ALT_RPC=https://eth-mainnet.g.alchemy.com/v2/REPLACE_ME_API_KEY\n"
        "TEMPLATE_RPC=https://my-node.quiknode.pro/<TOKEN>\n",
        encoding="utf-8",
    )
    (tmp_path / "apex/checksum.py").write_text(
        'PREFIX_SHA256 = "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"\n',
        encoding="utf-8",
    )
    assert sa.run_audit(tmp_path)["ok"] is True

    # Real token pasted into env.example MUST still be caught!
    (tmp_path / "mev_bot/env.example").write_text(
        "APEX_HYPEREVM_RPC_URL=https://my-node.quiknode.pro/a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4/\n",
        encoding="utf-8",
    )
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert "hardcoded_secrets.private_rpc_url" in {f["check_id"] for f in report["findings"]}


# --------------------------------------------------------------------------- 3. Blind spot #3: AST cookie & header checks
def test_blindspot3_comment_and_docstring_spoofs_do_not_pass_server_headers(tmp_path: Path) -> None:
    spoof_server = "\n".join([
        '"""Content-Security-Policy X-Frame-Options X-Content-Type-Options Referrer-Policy HttpOnly SameSite=Strict Secure hmac.compare_digest"""',
        "# Content-Security-Policy: default-src 'self'",
        "# X-Frame-Options: DENY",
        "# X-Content-Type-Options: nosniff",
        "# Referrer-Policy: no-referrer",
        "# Set-Cookie: apex=t; HttpOnly; SameSite=Strict; Secure",
        "# hmac.compare_digest(a, b)",
        "OWNER_ONLY = ('/api/log', '/api/audit')",
        "DEAD_COOKIE = 'apex=t; HttpOnly; SameSite=Strict; Secure'",
        "def for_viewer(p, o): return o",
        "def use(p, o): return for_viewer(p, o)",
    ]) + "\n"
    _make_clean_fixture(tmp_path, server_src=spoof_server)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    ids = {f["check_id"] for f in report["findings"]}
    assert {
        "server_security_headers.content_security_policy",
        "server_security_headers.x_frame_options",
        "server_security_headers.x_content_type_options",
        "server_security_headers.referrer_policy",
        "server_security_headers.httponly",
        "server_security_headers.samesite",
        "server_security_headers.secure",
        "server_security_headers.hmac_compare_digest",
    }.issubset(ids)


def test_blindspot3_missing_secure_on_remote_cookie_or_missing_samesite_fails(tmp_path: Path) -> None:
    # Drop Secure from the remote (else) branch of cookie
    no_secure_remote = _DEFAULT_SERVER_PY.replace("; SameSite=Lax; Secure", "; SameSite=Lax")
    _make_clean_fixture(tmp_path, server_src=no_secure_remote)
    rep1 = sa.run_audit(tmp_path)
    assert rep1["ok"] is False
    assert "server_security_headers.secure" in {f["check_id"] for f in rep1["findings"]}

    # Drop SameSite from local branch
    no_samesite = _DEFAULT_SERVER_PY.replace("; SameSite=Strict", "")
    _make_clean_fixture(tmp_path, server_src=no_samesite)
    rep2 = sa.run_audit(tmp_path)
    assert rep2["ok"] is False
    assert "server_security_headers.samesite" in {f["check_id"] for f in rep2["findings"]}

    # Unsafe CSP in AST header value
    unsafe_csp = _DEFAULT_SERVER_PY.replace("script-src 'self'", "script-src 'self' 'unsafe-inline' 'unsafe-eval'")
    _make_clean_fixture(tmp_path, server_src=unsafe_csp)
    rep3 = sa.run_audit(tmp_path)
    assert rep3["ok"] is False
    ids3 = {f["check_id"] for f in rep3["findings"]}
    assert "server_security_headers.csp_unsafe_eval" in ids3
    assert "server_security_headers.csp_script_unsafe_inline" in ids3


# --------------------------------------------------------------------------- 4. Blind spot #4: viewer isolation route audit
def test_blindspot4_unclassified_route_in_routes_dict_fails(tmp_path: Path) -> None:
    bad_server = _DEFAULT_SERVER_PY.replace(
        "        '/api/overview': lambda q: {},",
        "        '/api/overview': lambda q: {},\n        '/api/unreviewed_secret_dump': lambda q: {},",
    )
    _make_clean_fixture(tmp_path, server_src=bad_server)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    unclassified = [f for f in report["findings"] if f["check_id"] == "viewer_isolation.unclassified_route"]
    assert len(unclassified) == 1
    assert "/api/unreviewed_secret_dump" in unclassified[0]["message"]


def test_blindspot4_removing_owner_only_route_or_adding_unguarded_inline_get_route_fails(tmp_path: Path) -> None:
    # Removing /api/admin/control-plane from OWNER_ONLY leaves it unclassified in routes()
    dropped_owner = _DEFAULT_SERVER_PY.replace(", '/api/admin/control-plane'", "")
    _make_clean_fixture(tmp_path, server_src=dropped_owner)
    rep1 = sa.run_audit(tmp_path)
    assert rep1["ok"] is False
    assert any(
        f["check_id"] == "viewer_isolation.unclassified_route" and "/api/admin/control-plane" in f["message"]
        for f in rep1["findings"]
    )

    # Removing the inline hrole != 'owner' 403 check on /api/phone exposes it
    unguarded_phone = _DEFAULT_SERVER_PY.replace(
        "        if url.path == '/api/phone':\n"
        "            if hrole != 'owner':\n"
        "                return self._json(403, {'error': 'view-only'})\n",
        "        if url.path == '/api/phone':\n",
    )
    _make_clean_fixture(tmp_path, server_src=unguarded_phone)
    rep2 = sa.run_audit(tmp_path)
    assert rep2["ok"] is False
    assert any(
        f["check_id"] == "viewer_isolation.unclassified_route" and "/api/phone" in f["message"]
        for f in rep2["findings"]
    )

    # Removing OWNER_ONLY enforcement or POST owner-only guard fails
    no_guards = _DEFAULT_SERVER_PY.replace(
        "        if url.path in OWNER_ONLY and hrole != 'owner':\n"
        "            return self._json(403, {'error': 'view-only'})\n",
        "",
    ).replace(
        "        if prole != 'owner':\n"
        "            return self._json(403, {'ok': False})\n",
        "",
    )
    _make_clean_fixture(tmp_path, server_src=no_guards)
    rep3 = sa.run_audit(tmp_path)
    assert rep3["ok"] is False
    ids3 = {f["check_id"] for f in rep3["findings"]}
    assert "viewer_isolation.owner_only_enforcement" in ids3
    assert "viewer_isolation.post_owner_only" in ids3


def test_blindspot4_new_route_classified_in_owner_only_passes(tmp_path: Path) -> None:
    good_server = _DEFAULT_SERVER_PY.replace(
        "OWNER_ONLY = ('/api/log', '/api/audit', '/api/admin/control-plane')",
        "OWNER_ONLY = ('/api/log', '/api/audit', '/api/admin/control-plane', '/api/new_owner_diag')",
    ).replace(
        "        '/api/admin/control-plane': lambda q: {},",
        "        '/api/admin/control-plane': lambda q: {},\n        '/api/new_owner_diag': lambda q: {},",
    )
    _make_clean_fixture(tmp_path, server_src=good_server)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is True, report["findings"]


# --------------------------------------------------------------------------- 5. Cross-model review hardening checks
def test_review_fix1_dead_code_and_if_false_cannot_spoof_headers_cookies_or_hmac(tmp_path: Path) -> None:
    dead_spoof_server = "\n".join([
        "import hmac",
        "OWNER_ONLY = ('/api/log', '/api/audit')",
        "MODULE_FAKE = {",
        "    'Content-Security-Policy': \"default-src 'self'; script-src 'self'\",",
        "    'X-Frame-Options': 'DENY',",
        "    'X-Content-Type-Options': 'nosniff',",
        "    'Referrer-Policy': 'no-referrer',",
        "    'Set-Cookie': 'apex=t; HttpOnly; SameSite=Strict; Secure',",
        "}",
        "def for_viewer(path, obj):",
        "    return obj",
        "def _dead():",
        "    hmac.compare_digest(b'a', b'b')",
        "    return MODULE_FAKE",
        "class Handler:",
        "    def _dead_method(self):",
        "        self.send_header('X-Frame-Options', 'DENY')",
        "        return hmac.compare_digest(b'a', b'b')",
        "    def _send(self, code, body, ctype, extra=None):",
        "        if False:",
        "            self.send_header('Content-Security-Policy', \"default-src 'self'; script-src 'self'\")",
        "            self.send_header('X-Frame-Options', 'DENY')",
        "            self.send_header('X-Content-Type-Options', 'nosniff')",
        "            self.send_header('Referrer-Policy', 'no-referrer')",
        "        return None",
        "        self.send_header('X-Frame-Options', 'DENY')",
        "    def _ok(self, a, b):",
        "        if False:",
        "            return hmac.compare_digest(a, b)",
        "        return False and hmac.compare_digest(a, b)",
        "    def _get(self, url, hrole):",
        "        if False:",
        "            return self._send(200, b'', 'text/plain', {'Set-Cookie': 'a=b; HttpOnly; SameSite=Strict; Secure'})",
        "        if url.path in OWNER_ONLY and hrole != 'owner':",
        "            return self._json(403, {'error': 'view-only'})",
        "        return for_viewer(url.path, {})",
        "    def _post(self, prole):",
        "        if prole != 'owner':",
        "            return self._json(403, {'ok': False})",
        "        return self._json(200, {'ok': True})",
    ]) + "\n"
    _make_clean_fixture(tmp_path, server_src=dead_spoof_server)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    ids = {f["check_id"] for f in report["findings"]}
    assert {
        "server_security_headers.content_security_policy",
        "server_security_headers.x_frame_options",
        "server_security_headers.x_content_type_options",
        "server_security_headers.referrer_policy",
        "server_security_headers.httponly",
        "server_security_headers.samesite",
        "server_security_headers.secure",
        "server_security_headers.hmac_compare_digest",
    }.issubset(ids)


def test_review_fix2_nested_or_late_post_owner_guard_fails(tmp_path: Path) -> None:
    nested_post = _DEFAULT_SERVER_PY.replace(
        "    def _post(self, prole):\n"
        "        if prole != 'owner':\n"
        "            return self._json(403, {'ok': False})\n"
        "        return self._json(200, {'ok': True})",
        "    def _post(self, prole, flag=False):\n"
        "        if flag:\n"
        "            if prole != 'owner':\n"
        "                return self._json(403, {'ok': False})\n"
        "        return self._json(200, {'ok': True})",
    )
    _make_clean_fixture(tmp_path, server_src=nested_post)
    rep1 = sa.run_audit(tmp_path)
    assert rep1["ok"] is False
    assert "viewer_isolation.post_owner_only" in {f["check_id"] for f in rep1["findings"]}

    late_post = _DEFAULT_SERVER_PY.replace(
        "    def _post(self, prole):\n"
        "        if prole != 'owner':\n"
        "            return self._json(403, {'ok': False})\n"
        "        return self._json(200, {'ok': True})",
        "    def _post(self, prole, url):\n"
        "        if url.path == '/api/control':\n"
        "            C.execute('halt', {})\n"
        "        if prole != 'owner':\n"
        "            return self._json(403, {'ok': False})\n"
        "        return self._json(200, {'ok': True})",
    )
    _make_clean_fixture(tmp_path, server_src=late_post)
    rep2 = sa.run_audit(tmp_path)
    assert rep2["ok"] is False
    assert "viewer_isolation.post_owner_only" in {f["check_id"] for f in rep2["findings"]}


@pytest.mark.parametrize(
    ("rel_path", "line"),
    [
        ("apex/compound.py", 'DEPLOYER_PRIVATE_KEY = "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"\n'),
        ("mev_bot/keeper_new.mjs", 'const APEX_KEEPER_KEY = "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318";\n'),
        ("mev_bot/fallback_or.mjs", 'const k = process.env.APEX_DEPLOYER_KEY || "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318";\n'),
        ("mev_bot/fallback_nullish.mjs", "const k = process.env.APEX_OPERATOR_KEY ?? '4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318';\n"),
        ("apex/py_fallback.py", 'k = os.environ.get("HL_MAINNET_AGENT_KEY") or "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"\n'),
    ],
)
def test_review_fix3_compound_key_names_and_js_fallbacks_are_caught(
    tmp_path: Path, rel_path: str, line: str
) -> None:
    _make_clean_fixture(tmp_path)
    (tmp_path / rel_path).write_text(line, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert "hardcoded_secrets.bare_hex64_key" in {f["check_id"] for f in report["findings"]}


@pytest.mark.parametrize(
    "rel_path",
    ["apex/cache/leak.py", "apex/test/leak.py", "scripts/out/leak.py", "deploy/artifacts/leak.py"],
)
def test_review_fix4_mev_exclusions_do_not_hide_leaks_under_apex_scripts_or_deploy(
    tmp_path: Path, rel_path: str
) -> None:
    _make_clean_fixture(tmp_path)
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('LEAK = "0x' + 'ab' * 32 + '"\n', encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(f["check_id"] == "hardcoded_secrets.hex64_key" and f["file"] == rel_path for f in report["findings"])

