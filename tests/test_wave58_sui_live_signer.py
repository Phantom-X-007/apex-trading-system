"""Wave 58 PR-B7 (lane-b) — Sui live Ed25519 PTB signer, BCS serializer, Shio route & live candidate producer.

Offline verification suite bridging Python and Node 22:
  - Independent Python ``hashlib.blake2b(digest_size=32)`` cross-verification of BLAKE2b-256, Sui address
    derivation, IntentMessage digest, and Base58 pre-send ``txDigest`` against ``sui_ed25519_signer.mjs`` /
    ``sui_bcs_ptb.mjs``.
  - Disarmed-by-default posture (``SUI_MEV_LIVE_ARMED=0``), zero external npm dependencies, and ``node --check``
    syntax cleanliness across every ``.mjs`` file in ``sui_mev_bot/``.
  - Real CLI fail-closed preflight checks (exit code 2 before any disk or network I/O).
  - Structural Lane B & safety pins (GraphQL ``executeTransaction``, exact ``doGasSelection: false`` dry run,
    Shio ``shio_executeAuction``, durable fsync pre-send journal, ``.reap`` signer lock, fail-closed ``GLOBAL_HALT``
    + local ``HALT``, fresh ``gas_balance_base_units`` + ``gasObservedAtMs``, and ``sui_live_candidate_producer.mjs``).
  - Full execution of ``sui_mev_bot/test/unit/wave58_sui_live_signer.test.mjs`` via ``node --test``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
SUI_DIR = ROOT / "sui_mev_bot"
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _src(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _b58encode(data: bytes) -> str:
    zeros = len(data) - len(data.lstrip(b"\x00"))
    value = int.from_bytes(data, "big")
    chars: list[str] = []
    while value > 0:
        value, rem = divmod(value, 58)
        chars.append(BASE58_ALPHABET[rem])
    return ("1" * zeros) + "".join(reversed(chars))


def _blake2b256(data: bytes) -> bytes:
    return hashlib.blake2b(data, digest_size=32).digest()


def _node(*args: str, env: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node 22 runtime is required for sui_mev_bot verification"
    return subprocess.run(
        [node_bin, *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def test_disarmed_default_zero_deps_and_docs_pins() -> None:
    pkg = json.loads(_src("sui_mev_bot/package.json"))
    assert "dependencies" not in pkg
    assert "devDependencies" not in pkg

    env_lines = [line.strip() for line in _src("sui_mev_bot/env.example").splitlines()]
    assert "SUI_MEV_LIVE_ARMED=0" in env_lines
    assert "SUI_MEV_LIVE_ARMED=1" not in env_lines
    for commented in (
        "#APEX_SUI_PRIVATE_KEY=",
        "#APEX_SUI_PRIVATE_KEY_FILE=",
        "#SUI_MEV_REGISTRY_FILE=",
        "#SUI_MEV_ALLOWED_PACKAGES=",
        "#SUI_MEV_SIGNER_LOCK_DIR=",
    ):
        assert any(line.startswith(commented) for line in env_lines), (
            f"{commented} must ship commented out in sui_mev_bot/env.example"
        )
        assert not any(line.startswith(commented[1:]) for line in env_lines), (
            f"{commented[1:]} must not be uncommented in sui_mev_bot/env.example"
        )
    # SUI-1 (R-239): retired Shio endpoint keys must not ship in env.example.
    assert not any("APEX_SUI_SHIO_ENDPOINT" in line or "APEX_SUI_SHIO_MAX_DELAY_MS" in line for line in env_lines)

    seam = _src("sui_mev_bot/ptb_signer_seam.mjs")
    pool = _src("sui_mev_bot/gas_coin_pool_n16.mjs")
    assert "export const LIVE_BROADCAST_CAPABLE = false;" in seam
    assert "export const LIVE_BROADCAST_CAPABLE = false;" in pool

    readme = _src("sui_mev_bot/README_SUI_DEPLOY.md")
    for token in (
        "SUI_MEV_LIVE_ARMED=0",
        "enforceLiveArmingPreflight",
        "sui_ed25519_signer.mjs",
        "sui_bcs_ptb.mjs",
        "sui_live_candidate_producer.mjs",
        "SHIO_ENDPOINT_REMOVED",
        "submission_pending",
        "gas_balance_base_units",
        "GLOBAL_HALT",
    ):
        assert token in readme, f"README_SUI_DEPLOY.md missing {token}"


def test_all_sui_mjs_files_pass_node_check_and_zero_external_imports() -> None:
    mjs_files = sorted(SUI_DIR.rglob("*.mjs"))
    assert len(mjs_files) >= 12
    import_re = re.compile(
        r"""(?:^\s*(?:import|export)\b[^'"\n;]*?\bfrom\s+|^\s*import\s+|\bimport\s*\(\s*|\brequire\s*\(\s*)['"]([^'"]+)['"]""",
        re.MULTILINE,
    )
    for path in mjs_files:
        proc = _node("--check", str(path))
        assert proc.returncode == 0, f"node --check failed on {path}: {proc.stderr}"
        if "test" not in path.parts:
            text = path.read_text(encoding="utf-8")
            for match in import_re.finditer(text):
                spec = match.group(1)
                assert spec.startswith(("node:", "./", "../")), f"external import {spec!r} in {path}"


def test_pr_b7_files_are_pure_lane_b() -> None:
    pr_b7_files = [
        "sui_mev_bot/README_SUI_DEPLOY.md",
        "sui_mev_bot/env.example",
        "sui_mev_bot/gas_coin_pool_n16.mjs",
        "sui_mev_bot/ptb_builder.mjs",
        "sui_mev_bot/ptb_signer_seam.mjs",
        "sui_mev_bot/sui_bcs_ptb.mjs",
        "sui_mev_bot/sui_ed25519_signer.mjs",
        "sui_mev_bot/sui_keeper.mjs",
        "sui_mev_bot/sui_live_candidate_producer.mjs",
        "sui_mev_bot/sui_rpc.mjs",
        "sui_mev_bot/test/unit/sui_ptb.test.mjs",
        "sui_mev_bot/test/unit/sui_streaming_transport_signer.test.mjs",
        "sui_mev_bot/test/unit/wave58_sui_live_signer.test.mjs",
        "tests/test_wave58_sui_live_signer.py",
    ]
    for rel in pr_b7_files[:-1]:
        assert LG.is_lane_b(rel), f"{rel} must be Lane B"
        assert (ROOT / rel).is_file(), f"missing expected file {rel}"
    assert LG.is_neutral("tests/test_wave58_sui_live_signer.py")

    unlabeled = LG.evaluate_paths(pr_b7_files, pr_labels=[], require_lane_b_label=True)
    assert unlabeled["ok"] is False
    assert unlabeled["verdict"] == "FAIL_MISSING_LANE_B_LABEL"

    labeled = LG.evaluate_paths(pr_b7_files, pr_labels=["lane-b"], require_lane_b_label=True)
    assert labeled["ok"] is True
    assert labeled["verdict"] == "PASS_LANE_B"
    assert labeled["lane_a_files"] == []


def test_live_graphql_shio_lock_journal_halt_and_producer_pins() -> None:
    rpc = _src("sui_mev_bot/sui_rpc.mjs")
    mut_match = re.search(r"const GQL_EXECUTE_TX_MUTATION = `([^`]+)`", rpc)
    assert mut_match is not None, "GQL_EXECUTE_TX_MUTATION missing"
    mutation = mut_match.group(1)
    assert "executeTransaction(transactionDataBcs: $transactionDataBcs, signatures: $signatures)" in mutation
    assert "executeTransactionBlock" not in mutation
    assert "simulateTransaction(transaction: $transaction, checksEnabled: true, doGasSelection: true)" in rpc
    assert "simulateTransaction(transaction: $transaction, checksEnabled: true, doGasSelection: false)" in rpc
    assert "MAINNET_GENESIS_DIGEST_BASE58 = '4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S'" in rpc
    assert "normalizeGraphqlChainIdentifier" in rpc
    assert "transactionEffects(digest: $digest)" in rpc
    assert "multiGetObjects(keys: $keys)" in rpc
    assert "objects(first: $first, after: $after, filter: { type: $coinStructType })" in rpc

    seam = _src("sui_mev_bot/ptb_signer_seam.mjs")
    assert "export const FRAMEWORK_CALL_ALLOWLIST" in seam
    assert "SHIO_ENDPOINT_REMOVED" in seam
    assert "shio_executeAuction" not in seam
    assert "export const MAX_BALANCE_CACHE_TTL_MS = 25_000;" in seam
    assert "const reap = `${file}.reap`;" in seam
    assert "lstatSync(file, { bigint: true })" in seam
    assert "export function haltFilePresent(file, { stat = statSync, lstat = lstatSync } = {})" in seam
    assert "fsyncSync(fd)" in seam
    assert "gas_balance_base_units" in seam
    assert "gasObservedAtMs" in seam

    producer = _src("sui_mev_bot/sui_live_candidate_producer.mjs")
    assert "export const SUI_ROUTE_REGISTRY_SCHEMA = 'apex.sui_mev_bot.route_registry.v1';" in producer
    assert "rpc.multiGetObjects" in producer
    assert "initialSharedVersion" in producer
    assert "AddressOwner" in producer
    assert "export function evaluateGates" in producer

    keeper = _src("sui_mev_bot/sui_keeper.mjs")
    assert "enforceLiveArmingPreflight" in keeper
    assert "createLiveSuiSigner" in keeper
    assert "createSuiLiveCandidateProducer" in keeper
    assert "refreshOperatorGasDuringReconciliation" in keeper
    assert "winner.grossGasMist > config.maxGasBudgetMist" in keeper
    assert "durableAtomicWrite(path, body, { exclusive: true })" in keeper


def test_python_hashlib_cross_verifies_js_blake2b_address_intent_and_tx_digest() -> None:
    # Public RFC 8032 §7.1 TEST 1 vector seed (32 bytes) + synthetic 0x42*32 seed
    rfc1_seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    rfc1_pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    expected_addr = "0x" + _blake2b256(b"\x00" + rfc1_pub).hex()

    probe = r"""
import { Buffer } from 'node:buffer';
import {
  blake2b256, createSuiEd25519Keypair, encodeSuiPrivateKey, parseSuiPrivateKey,
  suiTransactionDigest, transactionIntentDigest, verifySuiTransactionSignature,
} from './sui_mev_bot/sui_ed25519_signer.mjs';
import { decodeTransactionData, encodeTransactionData, toBase58 } from './sui_mev_bot/sui_bcs_ptb.mjs';

const seedHex = '9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60';
const seed = Buffer.from(seedHex, 'hex');
const bech32 = encodeSuiPrivateKey(Buffer.from(seed));
const parsed = parseSuiPrivateKey(bech32);
const kp = createSuiEd25519Keypair(parsed.seed);
const tx = encodeTransactionData({
  ptb: {
    inputs: [
      { kind: 'pure', type: 'u64', value: '1000' },
      { kind: 'shared', objectId: '0x6', initialSharedVersion: '1', mutable: false },
    ],
    commands: [
      { kind: 'MoveCall', target: '0x2::clock::timestamp_ms', typeArgs: [], args: [{ input: 1 }] },
    ],
  },
  sender: kp.address,
  gasData: {
    payment: [{ objectId: '0x' + 'c1'.repeat(32), version: '7', digest: toBase58(Buffer.alloc(32, 7)) }],
    owner: kp.address,
    price: '1000',
    budget: '50000000',
  },
  expiration: { epoch: '1330' },
});
const signed = kp.signTransactionData(tx);
const decoded = decodeTransactionData(tx);
const hashes = {
  empty: blake2b256(Buffer.alloc(0)).toString('hex'),
  abc: blake2b256(Buffer.from('abc')).toString('hex'),
  b128: blake2b256(Buffer.alloc(128, 0x11)).toString('hex'),
  b129: blake2b256(Buffer.alloc(129, 0x22)).toString('hex'),
  b1000: blake2b256(Buffer.alloc(1000, 0x33)).toString('hex'),
};
console.log(JSON.stringify({
  address: kp.address,
  pubHex: kp.publicKey().toString('hex'),
  txHex: tx.toString('hex'),
  txDigest: signed.txDigest,
  directDigest: suiTransactionDigest(tx),
  intentDigestHex: signed.intentDigestHex,
  intentCheckHex: transactionIntentDigest(tx).toString('hex'),
  sigLen: Buffer.from(signed.signature, 'base64').length,
  verified: verifySuiTransactionSignature(tx, signed.signature, { expectedAddress: kp.address }),
  decodedSender: decoded.sender,
  decodedEpoch: decoded.expiration?.epoch ?? null,
  hashes,
}));
"""
    proc = _node("--input-type=module", "-e", probe)
    assert proc.returncode == 0, f"probe failed: {proc.stderr}"
    out = json.loads(proc.stdout)

    assert out["pubHex"] == rfc1_pub.hex()
    assert out["address"] == expected_addr
    assert out["decodedSender"] == expected_addr
    assert out["decodedEpoch"] == "1330"
    assert out["sigLen"] == 97
    assert out["verified"] is True

    tx_bytes = bytes.fromhex(out["txHex"])
    expected_intent = _blake2b256(bytes([0, 0, 0]) + tx_bytes).hex()
    expected_tx_digest = _b58encode(_blake2b256(b"TransactionData::" + tx_bytes))
    assert out["intentDigestHex"] == expected_intent
    assert out["intentCheckHex"] == expected_intent
    assert out["txDigest"] == expected_tx_digest
    assert out["directDigest"] == expected_tx_digest

    # Independent BLAKE2b-256 parity across empty, sub-block, exact-block, and multi-block inputs.
    assert out["hashes"]["empty"] == _blake2b256(b"").hex()
    assert out["hashes"]["abc"] == _blake2b256(b"abc").hex()
    assert out["hashes"]["b128"] == _blake2b256(bytes([0x11]) * 128).hex()
    assert out["hashes"]["b129"] == _blake2b256(bytes([0x22]) * 129).hex()
    assert out["hashes"]["b1000"] == _blake2b256(bytes([0x33]) * 1000).hex()
    assert out["hashes"]["abc"] != hashlib.blake2b(b"abc", digest_size=64).digest()[:32].hex()
    assert len(rfc1_seed) == 32


@pytest.mark.parametrize(
    ("extra_env", "expected_pattern"),
    [
        ({"SUI_MEV_LIVE_ARMED": "true"}, r'exactly "0".*or "1"'),
        ({"SUI_MEV_LIVE_ARMED": "1"}, r"SUI_KEY_MISSING"),
        (
            {
                "SUI_MEV_LIVE_ARMED": "1",
                "APEX_SUI_PRIVATE_KEY": "42" * 32,
                "SUI_MEV_OPERATOR": "0x" + "11" * 32,
                "SUI_MEV_TREASURY": "0x" + "11" * 32,
                "APEX_SUI_RPC_URL": "https://graphql.mainnet.sui.io/graphql",
                "SUI_MEV_REGISTRY_FILE": "/nonexistent/routes.json",
            },
            r"TREASURY_MUST_BE_DISTINCT",
        ),
        (
            {
                "SUI_MEV_LIVE_ARMED": "1",
                "APEX_SUI_PRIVATE_KEY": "42" * 32,
                "SUI_MEV_OPERATOR": "0x" + "11" * 32,
                "SUI_MEV_TREASURY": "0x" + "22" * 32,
                "APEX_SUI_RPC_URL": "http://127.0.0.1:9000/graphql",
                "SUI_MEV_REGISTRY_FILE": "/nonexistent/routes.json",
            },
            r"RPC_URL_HTTP_NOT_LOOPBACK",
        ),
        (
            {
                "SUI_MEV_LIVE_ARMED": "1",
                "APEX_SUI_PRIVATE_KEY": "42" * 32,
                "SUI_MEV_OPERATOR": "0x" + "11" * 32,
                "SUI_MEV_TREASURY": "0x" + "22" * 32,
                "APEX_SUI_RPC_URL": "https://graphql.mainnet.sui.io/graphql",
            },
            r"CANDIDATE_SOURCE_REQUIRED",
        ),
    ],
)
def test_cli_armed_preflight_exits_2_before_disk_or_network_io(
    tmp_path: Path, extra_env: dict[str, str], expected_pattern: str
) -> None:
    state_dir = tmp_path / "state"
    lock_dir = tmp_path / "locks"
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SUI_MEV_", "APEX_SUI_"))
    }
    clean_env["SUI_MEV_STATE_DIR"] = str(state_dir)
    clean_env["SUI_MEV_SIGNER_LOCK_DIR"] = str(lock_dir)
    clean_env.update(extra_env)

    proc = _node("sui_mev_bot/sui_keeper.mjs", "--once", env=clean_env)
    assert proc.returncode == 2, f"expected exit 2, got {proc.returncode}: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert re.search(expected_pattern, proc.stderr), f"stderr did not match {expected_pattern}: {proc.stderr!r}"
    assert "42" * 32 not in proc.stderr, "private key must never appear in stderr"
    assert not state_dir.exists(), "preflight must fail before creating stateDir"
    assert not lock_dir.exists(), "preflight must fail before creating signerLockDir"


def test_load_sui_config_rejects_loopback_http_when_armed() -> None:
    probe = r"""
import { loadSuiConfig } from './sui_mev_bot/sui_keeper.mjs';
let blocked = false;
try {
  loadSuiConfig({ SUI_MEV_LIVE_ARMED: '1', APEX_SUI_RPC_URL: 'http://127.0.0.1:9000/graphql' });
} catch (err) {
  blocked = /HTTP_NOT_LOOPBACK/.test(err.message);
}
const disarmed = loadSuiConfig({ SUI_MEV_LIVE_ARMED: '0', APEX_SUI_RPC_URL: 'http://127.0.0.1:9000/graphql' });
console.log(JSON.stringify({ blocked, disarmedArmed: disarmed.liveArmed, disarmedUrl: disarmed.rpcUrls[0] }));
"""
    proc = _node("--input-type=module", "-e", probe)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    assert res == {"blocked": True, "disarmedArmed": False, "disarmedUrl": "http://127.0.0.1:9000/graphql"}


def test_node_unit_suite_wave58_sui_live_signer_passes() -> None:
    proc = _node("--test", "--test-reporter=tap", "sui_mev_bot/test/unit/wave58_sui_live_signer.test.mjs", timeout=60)
    assert proc.returncode == 0, f"JS live signer suite failed:\n{proc.stdout}\n{proc.stderr}"
    assert "# fail 0" in proc.stdout
