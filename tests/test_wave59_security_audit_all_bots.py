"""Wave 59 PR-B2 regression tests: static security audit covers ALL 10 Stage 1 bot folders.

Verifies:
1. ``apex.security_audit.SOURCE_DIRS`` covers all 15 directories (5 core + 8 Lane B live-signing
   bot folders + 2 read-only/advisory Stage 1 bot folders).
2. Injected hardcoded secrets inside ``sui_mev_bot/``, ``sol_jito_bot/``, ``keepers_evm/``,
   ``meme_jito_bot/``, and every other Stage 1 bot folder are caught and fail the audit.
3. New detectors catch Sui Bech32 private keys (``suiprivkey1...``), Telegram bot tokens
   (standalone and inside ``api.telegram.org/bot...`` URLs), Solana Base58 & JSON byte-array
   private keys, JS BigInt ``0x<64-hex>n`` keys, ``APEX_ATOM_SOLVER_KEY``, ``APEX_TELEGRAM_BOT_TOKEN``,
   and Triton ``rpcpool.com`` private RPC URLs.
4. Reviewed secp256k1 public curve parameters (``KNOWN_PUBLIC_CRYPTO_CONSTANTS``) pass in benign
   math code, still fail if assigned to a key variable, and never mask a real secret later on the
   same line.
5. Build/test/env exclusions apply to the 10 standalone bot folders without weakening coverage
   under ``apex/``, ``scripts/``, or ``deploy/``.
6. The real repository passes ``7/7 PASS, 0 violations`` across all 15 ``SOURCE_DIRS``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apex import security_audit as sa

REPO_ROOT = Path(__file__).resolve().parents[1]

LANE_B_BOT_DIRS = (
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "stablecoin_depeg_bot",
    "sol_jito_bot",
    "meme_jito_bot",
)

ADVISORY_BOT_DIRS = (
    "hypercore_evm_arb",
    "pga_gas_optimizer",
)

ALL_15_EXPECTED_DIRS = (
    "apex",
    "scripts",
    "deploy",
    "mev_bot",
    "contracts",
    *LANE_B_BOT_DIRS,
    *ADVISORY_BOT_DIRS,
)

_CLEAN_SERVER_PY = "\n".join([
    "import hmac",
    "COOKIE = 'apex_cc'",
    "OWNER_ONLY = ('/api/log', '/api/audit')",
    "def for_viewer(path, obj):",
    "    return obj",
    "def routes():",
    "    return {'/api/ping': lambda q: {'ok': True}, '/api/log': lambda q: {}, '/api/audit': lambda q: {}}",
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
    "    def _get(self, url, t, hrole):",
    "        cookie = (",
    "            f'{COOKIE}={t}; Path=/; HttpOnly; SameSite=Strict'",
    "            if self._local()",
    "            else f'{COOKIE}={t}; Path=/; HttpOnly; SameSite=Lax; Secure'",
    "        )",
    "        if self._local():",
    "            return self._send(303, b'', 'text/plain', {'Set-Cookie': cookie})",
    "        if url.path in OWNER_ONLY and hrole != 'owner':",
    "            return self._json(403, {'error': 'view-only'})",
    "        return for_viewer(url.path, {})",
    "    def _post(self, prole):",
    "        if prole != 'owner':",
    "            return self._json(403, {'ok': False})",
    "        return self._json(200, {'ok': True})",
]) + "\n"


def _make_clean_repo(root: Path) -> None:
    for rel in (
        "apex/app/static/v2",
        "apex/desk",
        "apex/strategies",
        "scripts",
        "deploy",
        "mev_bot",
        "contracts",
        *LANE_B_BOT_DIRS,
        *ADVISORY_BOT_DIRS,
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "apex/app/server.py").write_text(_CLEAN_SERVER_PY, encoding="utf-8")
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


# --------------------------------------------------------------------------- 1. SOURCE_DIRS & real repo baseline
def test_source_dirs_covers_all_15_core_and_stage1_bot_folders() -> None:
    assert set(ALL_15_EXPECTED_DIRS).issubset(set(sa.SOURCE_DIRS))
    assert len(sa.SOURCE_DIRS) == 15
    assert set(sa.STAGE1_BOT_DIRS) == set(LANE_B_BOT_DIRS) | set(ADVISORY_BOT_DIRS)


def test_real_repo_passes_7_of_7_and_scans_all_15_source_dirs() -> None:
    report = sa.run_audit(REPO_ROOT)
    assert report["ok"] is True, f"Unexpected audit findings: {report['findings']}"
    assert len(report["checks"]) == 7
    assert report["counts"]["CRITICAL"] == 0
    assert all(info["passed"] and info["violations"] == 0 for info in report["checks"].values())

    scanned = {p.relative_to(REPO_ROOT).as_posix() for p in sa._iter_source_files(REPO_ROOT)}
    for directory in ALL_15_EXPECTED_DIRS:
        assert any(p.startswith(f"{directory}/") for p in scanned), f"No files scanned under {directory}/"

    # Spot-check live-signing and advisory entrypoints across the newly added bot folders.
    for expected_file in (
        "sui_mev_bot/sui_ed25519_signer.mjs",
        "keepers_evm/evm_live_signer.mjs",
        "evm_hidden_edges_bot/hidden_edges_runner.mjs",
        "univ4_fluid_bot/univ4_fluid_runner.mjs",
        "oracle_rebase_bot/oracle_rebase_runner.mjs",
        "stablecoin_depeg_bot/depeg_runner.mjs",
        "sol_jito_bot/sol_live_tx_signer.mjs",
        "meme_jito_bot/meme_live_executor.mjs",
        "hypercore_evm_arb/precompile_reader.mjs",
        "pga_gas_optimizer/pga_runner.mjs",
    ):
        assert expected_file in scanned

    # Bot unit test/build directories stay excluded.
    for bot_dir in (*LANE_B_BOT_DIRS, *ADVISORY_BOT_DIRS):
        assert not any(
            p.startswith((f"{bot_dir}/test/", f"{bot_dir}/artifacts/", f"{bot_dir}/cache/", f"{bot_dir}/out/"))
            for p in scanned
        ), f"Excluded subdir leaked into scan for {bot_dir}"


def test_war_room_stage1_audit_coverage_reports_full_live_signing_coverage() -> None:
    from apex.app import war_room_data as wrd

    cov = wrd._stage1_audit_coverage()
    assert cov["static_audit_covers_all_live_signing_dirs"] is True
    assert cov["live_signing_dirs_in_fingerprint"] is True
    assert set(cov["live_signing_dirs"]).issubset(set(cov["static_audit_source_dirs"] or ()))


# --------------------------------------------------------------------------- 2. Injected secrets in Stage 1 bots
def test_catches_sui_bech32_private_key_in_sui_mev_bot(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    fake_sui_key = "suiprivkey1" + "q" * 59
    (tmp_path / "sui_mev_bot/leak_signer.mjs").write_text(
        f'export const K = "{fake_sui_key}";\n',
        encoding="utf-8",
    )
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == "hardcoded_secrets.sui_private_key" and f["file"] == "sui_mev_bot/leak_signer.mjs"
        for f in report["findings"]
    )

    # Uppercase Bech32 form in env.example must also be caught.
    (tmp_path / "sui_mev_bot/leak_signer.mjs").unlink()
    (tmp_path / "sui_mev_bot/env.example").write_text(
        f"APEX_SUI_PRIVATE_KEY={fake_sui_key.upper()}\n",
        encoding="utf-8",
    )
    report2 = sa.run_audit(tmp_path)
    assert report2["ok"] is False
    assert any(
        f["check_id"] == "hardcoded_secrets.sui_private_key" and f["file"] == "sui_mev_bot/env.example"
        for f in report2["findings"]
    )


@pytest.mark.parametrize(
    ("filename", "payload", "expected_id"),
    [
        (
            "sol_jito_bot/leak_b58_quoted.mjs",
            'const APEX_SOL_PRIVATE_KEY = "' + "5Kb8kLf9zgWQnogidDA76MzPL6TsZZY36hWXMssSzNydYXYB9KF" + '";\n',
            "hardcoded_secrets.env_secret_literal",
        ),
        (
            "sol_jito_bot/env.example",
            "APEX_SOL_PRIVATE_KEY=" + "4wBqpZM9xaSheZzJSMawUHDgZ7miWfSsxmfVF5jpcWp28F5G1f9Q1s7E8Z1p2Y3x4W5v6U7t8S9r" + "\n",
            "hardcoded_secrets.bare_base58_key",
        ),
        (
            "sol_jito_bot/leak_array.mjs",
            "const APEX_SOL_PRIVATE_KEY = [" + ",".join(str((i * 7 + 3) % 256) for i in range(64)) + "];\n",
            "hardcoded_secrets.sol_keypair_array",
        ),
        (
            "sol_jito_bot/leak_bearer.mjs",
            'const AUTH = "' + "Bea" + "rer " + "SolJitoLiveAuthToken12345678" + '";\n',
            "hardcoded_secrets.bearer_token",
        ),
        (
            "sol_jito_bot/leak_triton.mjs",
            'const RPC = "https://my-node.rpcpool.com/' + "a1b2c3d4e5f6g7h8i9j0" + '";\n',
            "hardcoded_secrets.private_rpc_url",
        ),
    ],
)
def test_catches_sol_private_keys_bearer_and_rpc_in_sol_jito_bot(
    tmp_path: Path, filename: str, payload: str, expected_id: str
) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == expected_id and f["file"] == filename
        for f in report["findings"]
    ), f"Expected {expected_id} in {filename}, got {report['findings']}"


@pytest.mark.parametrize(
    ("filename", "payload", "expected_id"),
    [
        (
            "keepers_evm/leak_hex.mjs",
            'const K = "' + "0x" + "ab" * 32 + '";\n',
            "hardcoded_secrets.hex64_key",
        ),
        (
            "keepers_evm/leak_bigint.mjs",
            "const SECRET_SCALAR = " + "0x" + "cd" * 32 + "n;\n",
            "hardcoded_secrets.hex64_key",
        ),
        (
            "keepers_evm/env.example",
            "APEX_EVM_OPERATOR_PRIVATE_KEY=" + "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318\n",
            "hardcoded_secrets.bare_hex64_key",
        ),
    ],
)
def test_catches_evm_keys_in_keepers_evm(
    tmp_path: Path, filename: str, payload: str, expected_id: str
) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == expected_id and f["file"] == filename
        for f in report["findings"]
    )


@pytest.mark.parametrize(
    ("filename", "payload", "expected_id"),
    [
        (
            "meme_jito_bot/leak_tg_raw.mjs",
            'const TG = "' + "1234567890" + ":AA" + "HdqTcvCH1vGWJxfSeofSAs0K5PALDsaw" + '";\n',
            "hardcoded_secrets.telegram_bot_token",
        ),
        (
            "meme_jito_bot/leak_tg_url.mjs",
            'const URL = "https://api.telegram.org/bot' + "987654321" + ":AA" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456" + '/sendMessage";\n',
            "hardcoded_secrets.telegram_bot_token",
        ),
        (
            "meme_jito_bot/leak_tg_env.mjs",
            'const APEX_TELEGRAM_BOT_TOKEN = "' + "telegram_secret_literal_value_12345" + '";\n',
            "hardcoded_secrets.env_secret_literal",
        ),
    ],
)
def test_catches_telegram_tokens_in_meme_jito_bot(
    tmp_path: Path, filename: str, payload: str, expected_id: str
) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == expected_id and f["file"] == filename
        for f in report["findings"]
    )


@pytest.mark.parametrize("bot_dir", (*LANE_B_BOT_DIRS, *ADVISORY_BOT_DIRS))
def test_every_stage1_bot_dir_catches_injected_secret(tmp_path: Path, bot_dir: str) -> None:
    _make_clean_repo(tmp_path)
    target = tmp_path / bot_dir / "injected_leak.mjs"
    target.write_text(
        'const APEX_ATOM_SOLVER_KEY = "' + "super_secret_solver_key_99999" + '";\n',
        encoding="utf-8",
    )
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == "hardcoded_secrets.env_secret_literal" and f["file"] == f"{bot_dir}/injected_leak.mjs"
        for f in report["findings"]
    )


# --------------------------------------------------------------------------- 3. Crypto constant allowlist integrity
def test_secp256k1_constants_allowed_only_for_non_key_vars_and_never_mask_same_line_secret(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    secp_gx = "0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"

    # Benign mathematical constant passes.
    (tmp_path / "keepers_evm/math.mjs").write_text(f"const SECP_GX = {secp_gx}n;\n", encoding="utf-8")
    assert sa.run_audit(tmp_path)["ok"] is True

    # Assigning a reviewed public constant to a key variable MUST still fail.
    (tmp_path / "keepers_evm/math.mjs").write_text(
        f"const APEX_EVM_OPERATOR_PRIVATE_KEY = {secp_gx}n;\n",
        encoding="utf-8",
    )
    rep_key = sa.run_audit(tmp_path)
    assert rep_key["ok"] is False
    assert "hardcoded_secrets.hex64_key" in {f["check_id"] for f in rep_key["findings"]}

    # Allowlisted constant first on a line MUST NOT mask a real secret later on the same line.
    real_secret = "0x" + "ef" * 32
    (tmp_path / "keepers_evm/math.mjs").write_text(
        f'const PAIR = [{secp_gx}n, "{real_secret}"];\n',
        encoding="utf-8",
    )
    rep_pair = sa.run_audit(tmp_path)
    assert rep_pair["ok"] is False
    assert "hardcoded_secrets.hex64_key" in {f["check_id"] for f in rep_pair["findings"]}


# --------------------------------------------------------------------------- 4. Exclusion boundaries on Stage 1 bots
def test_bot_test_and_build_dirs_excluded_while_core_dirs_stay_scanned(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    fake_hex = "0x" + "99" * 32
    for excluded in (
        "sui_mev_bot/test/unit/fixture.mjs",
        "sol_jito_bot/test/fixtures/fixture.json",
        "keepers_evm/artifacts/out.json",
        "evm_hidden_edges_bot/cache/tmp.json",
        "meme_jito_bot/out/bundle.json",
        "univ4_fluid_bot/.env",
        "pga_gas_optimizer/package-lock.json",
    ):
        p = tmp_path / excluded
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"PRIVATE_KEY={fake_hex}\n", encoding="utf-8")
    assert sa.run_audit(tmp_path)["ok"] is True

    # Core dirs must NEVER have test/ or cache/ excluded.
    core_leak = tmp_path / "scripts/test/leak.py"
    core_leak.parent.mkdir(parents=True, exist_ok=True)
    core_leak.write_text(f'LEAK = "{fake_hex}"\n', encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(f["file"] == "scripts/test/leak.py" for f in report["findings"])


# --------------------------------------------------------------------------- 5. Carbon review hardening regressions
@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        (
            "meme_jito_bot/tg_non_aa.mjs",
            'const TG = "' + "1234567890" + ":" + "BB" + "HdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1" + '";\n',
        ),
        (
            "meme_jito_bot/tg_trailing_dash.mjs",
            'const TG = "' + "1234567890" + ":AA" + "HdqTcvCH1vGWJxfSeofSAs0K5PALDsa-" + '";\n',
        ),
        (
            "meme_jito_bot/tg_url_non_aa_dash.mjs",
            'const U = "https://api.telegram.org/bot' + "987654321" + ":" + "XY" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345-" + '/sendMessage";\n',
        ),
    ],
)
def test_fix1_telegram_non_aa_and_trailing_dash_caught_while_placeholder_allowed(
    tmp_path: Path, filename: str, payload: str
) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == "hardcoded_secrets.telegram_bot_token" and f["file"] == filename
        for f in report["findings"]
    ), f"Expected telegram_bot_token in {filename}, got {report['findings']}"

    # Placeholder Telegram token remains allowed.
    (tmp_path / filename).write_text(
        'const TG = "' + "1234567890" + ":AA" + "YOUR_TELEGRAM_TOKEN_PLACEHOLDER_XX" + '";\n',
        encoding="utf-8",
    )
    assert sa.run_audit(tmp_path)["ok"] is True


def test_fix2_multiline_and_standalone_solana_keypair_arrays_caught_without_double_report(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    bytes64 = [str((i * 17 + 47) % 256) for i in range(64)]

    # 1) Standalone bare 64-byte solana-keygen JSON file (no var name).
    bare_json = tmp_path / "sol_jito_bot/operator_keypair.json"
    bare_json.write_text("[" + ",".join(bytes64) + "]\n", encoding="utf-8")
    rep1 = sa.run_audit(tmp_path)
    assert rep1["ok"] is False
    hits1 = [f for f in rep1["findings"] if f["check_id"] == "hardcoded_secrets.sol_keypair_array"]
    assert len(hits1) == 1 and hits1[0]["file"] == "sol_jito_bot/operator_keypair.json" and hits1[0]["line"] == 1
    bare_json.unlink()

    # 2) Multi-line 64-byte array with trailing comma in JSON/JS.
    ml_json = tmp_path / "sol_jito_bot/multiline_keypair.json"
    rows = [", ".join(bytes64[i : i + 8]) for i in range(0, 64, 8)]
    ml_json.write_text("\n\n[\n  " + ",\n  ".join(rows) + ",\n]\n", encoding="utf-8")
    rep2 = sa.run_audit(tmp_path)
    assert rep2["ok"] is False
    hits2 = [f for f in rep2["findings"] if f["check_id"] == "hardcoded_secrets.sol_keypair_array"]
    assert len(hits2) == 1 and hits2[0]["file"] == "sol_jito_bot/multiline_keypair.json" and hits2[0]["line"] == 3
    ml_json.unlink()

    # 3) Multi-line 32-byte seed assigned to key variable, and single-line keypair array reports once.
    seed32 = [str((i * 11 + 5) % 256) for i in range(32)]
    ml_js = tmp_path / "meme_jito_bot/multiline_seed.mjs"
    ml_js.write_text(
        "const APEX_SOL_PRIVATE_KEY = [\n  " + ",\n  ".join(seed32) + "\n];\n",
        encoding="utf-8",
    )
    rep3 = sa.run_audit(tmp_path)
    assert rep3["ok"] is False
    hits3 = [f for f in rep3["findings"] if f["check_id"] == "hardcoded_secrets.sol_keypair_array"]
    assert len(hits3) == 1 and hits3[0]["file"] == "meme_jito_bot/multiline_seed.mjs"
    ml_js.unlink()

    # 4) Benign 64-element array with values > 255 (not u8 bytes) must NOT falsely trigger.
    benign = tmp_path / "sol_jito_bot/slot_offsets.json"
    benign.write_text("[" + ",".join(str(1000 + i) for i in range(64)) + "]\n", encoding="utf-8")
    assert sa.run_audit(tmp_path)["ok"] is True


@pytest.mark.parametrize(
    ("filename", "payload", "expected_id"),
    [
        (
            "keepers_evm/relay_leak.mjs",
            'const KEEPER_RELAY_AUTH_KEY = "' + "relay_auth_secret_token_987654" + '";\n',
            "hardcoded_secrets.env_secret_literal",
        ),
        (
            "sol_jito_bot/env.example",
            "SOL_JITO_JUPITER_API_KEY=" + "jup_live_secret_token_0123456789" + "\n",
            "hardcoded_secrets.env_secret_unquoted",
        ),
        (
            "meme_jito_bot/env.example",
            "MEME_JITO_SWAP_API_KEY=" + "swap_live_secret_token_0123456789" + "\n",
            "hardcoded_secrets.env_secret_unquoted",
        ),
        (
            "sol_jito_bot/jito_uuid_leak.mjs",
            'const SOL_JITO_AUTH_UUID = "' + "11111111-2222-3333-4444-555555555555" + '";\n',
            "hardcoded_secrets.env_secret_literal",
        ),
        (
            "sui_mev_bot/env.example",
            "APEX_SUI_PRIVATE_KEY=" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890abcdef==" + "\n",
            "hardcoded_secrets.env_secret_unquoted",
        ),
        (
            "sui_mev_bot/run.sh",
            "export APEX_SUI_PRIVATE_KEY=" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890abcdef==" + " # inline comment\n",
            "hardcoded_secrets.env_secret_unquoted",
        ),
        (
            "sol_jito_bot/standalone_b58.mjs",
            'export const S = "' + "4wBqpZM9xaSheZzJSMawUHDgZ7miWfSsxmfVF5jpcWp28F5G1f9Q1s7E8Z1p2Y3x4W5v6U7t8S9rAbCdEfGhJkMn" + '";\n',
            "hardcoded_secrets.sol_base58_private_key",
        ),
        (
            "sol_jito_bot/grpcs_port_leak.mjs",
            'const GRPC = "grpcs://my-node.rpcpool.com:443/' + "a1b2c3d4e5f6g7h8i9j0" + '";\n',
            "hardcoded_secrets.private_rpc_url",
        ),
    ],
)
def test_fix3_bot_env_vars_unquoted_env_standalone_base58_and_grpcs_port_caught(
    tmp_path: Path, filename: str, payload: str, expected_id: str
) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / filename).write_text(payload, encoding="utf-8")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(
        f["check_id"] == expected_id and f["file"] == filename
        for f in report["findings"]
    ), f"Expected {expected_id} in {filename}, got {report['findings']}"


def test_fix3_unquoted_placeholders_remain_allowed(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    (tmp_path / "sol_jito_bot/env.example").write_text(
        "SOL_JITO_JUPITER_API_KEY=YOUR_JUPITER_API_KEY\n"
        "SOL_JITO_AUTH_UUID=YOUR_JITO_UUID\n"
        "SOL_RPC_FALLBACK_URL=grpcs://my-node.rpcpool.com:443/YOUR_TRITON_TOKEN\n",
        encoding="utf-8",
    )
    assert sa.run_audit(tmp_path)["ok"] is True
