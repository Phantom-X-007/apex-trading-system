"""Offline, read-only static cybersecurity scanner for APEX.

Checks structural zero-trust invariants across tracked source files without ever
touching live state, key material, environment files, or external networks.

What "7/7 PASS" covers, and nothing more (W63 E3: the scope is stated here so the
figure is not read as wider than it is):

File set (W66, R-030): `git ls-files` (tracked plus untracked-not-ignored) when --root is a
git work tree's top level, else a directory walk (which skips nested checkouts, dot-folders and
package/build folders); the report's file_source says which. The list is read once per run.
SCAN_EXCLUDED_PATHS lists, by path from the repo root and each with a reason, what is never
scanned (tests/, state/, the root data/, bot test/build folders); a folder's bare name never
excludes it elsewhere, so apex/data/ is scanned. Every check with a required file set FAILS
(<check>.empty_scan) when that set scans 0 files.

1. hardcoded_secrets - every text file of that set, docs and configs included, minus keys and
   real .env files (checked-in *.example/*.sample/*.template files ARE scanned): format rules
   (PEM private-key headers, sk-/ghp_/AKIA, bot tokens, values assigned to key variables,
   privateKey/private_key/secret_key in any case) everywhere; shape-only rules (0x 64-hex,
   64-byte base58 and byte arrays) under SOURCE_DIRS, in any file that loads or uses a private
   key (SIGNER_FILE_RE) and in any file that names a key (KEY_NAME_RE, or a file name with
   key/secret/wallet/mnemonic/seed in it); raw 64-hex and quoted 12/24-word mnemonics only in
   signer files, with reviewed hash pins counted in REVIEWED_SIGNER_FILE_HEX64. Public on-chain
   ids (Sui object / package ids are 0x + 64 hex by design) pass the 0x 64-hex rule only by
   EXACT VALUE, per file, from a reviewed id list named in REVIEWED_PUBLIC_ID_LISTS; nothing is
   waived per file. A file such a list covers is closed: every 64+ hex run in it must be a listed
   0x id, and any key name in it (KEY_NAME_RE or a key variable) fails it. Every snippet has each
   matched value replaced by <redacted>.
2. static_v2_external_urls - apex/app/static/v2/ web assets only: no host outside
   ALLOWED_V2_HOSTS.
3. static_v2_xss - every .html/.htm/.js/.mjs under apex/app/static/ (the unified v2
   terminal and the classic page served at /?classic=1): inline <script> bodies,
   inline event handlers, javascript: URIs, eval/new Function/document.write, and a
   line-level heuristic for HTML sinks (innerHTML/outerHTML/insertAdjacentHTML) that
   interpolate a raw property read (``${d.x}``, ``+ d.x +`` or ``= d.x``) without
   esc(), including a one-line body (`{ el.innerHTML = d.x; }`); a line is a comment only after
   `//` or inside a `/* */` block. Reviewed-safe sinks are listed in REVIEWED_HTML_SINKS, each with a reason
   and the exact number of sink lines it covers in that file (more or fewer fails).
   It is a heuristic: a sink fed by a local variable or a helper's return value is
   not traced; those helpers are expected to escape their own inputs.
4. unsafe_python_calls - the .py files of UNSAFE_CALL_DIRS (apex/app, apex/desk,
   apex/live, apex/ops, apex/carry_exec, scripts): eval/exec, yaml.load without a
   safe loader, yaml.unsafe_load, subprocess shell=True, os.system/os.popen,
   pickle/marshal loads. Research packages (apex/strategies, apex/alpha, apex/fund,
   ...) are not scanned by this check.
5. server_security_headers - apex/app/server.py only (AST): CSP, cookie flags and the
   other response headers on every handler path.
6. viewer_isolation - apex/app/server.py (and the route modules it names): OWNER_ONLY
   403s, POST owner guards and the reviewed VIEWER_SAFE_API_ROUTES list.
7. strategy_purity - apex/strategies/*.py: no I/O, network or key imports.

It does not run code, does not test the running server, and does not replace the
pytest suites (tests/test_server_viewer_hardening.py, tests/test_controls_hardening.py,
tests/test_cybersecurity_audit.py), which check behaviour.

Usage:
    python -m apex.security_audit
    python -m apex.security_audit --root /path/to/repo --json
"""
from __future__ import annotations

import argparse
import ast
import bisect
import contextvars
import functools
import itertools
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

# --------------------------------------------------------------------------- safety exclusions
# Never inspect runtime state, private keys, environment files, or binary artifacts.
# W66 (R-030): the file set is `git ls-files` (tracked plus untracked-not-ignored), or a directory walk only when git is
# unavailable (the report says which). Paths are excluded by their position from the repo root, never by a bare folder name
# met at any depth: apex/data/fees.py is code and is scanned; the root-level data/ folder is not.
GENERATED_DIR_NAMES = frozenset({
    # Tool caches and package installs. Used only by the no-git directory walk, where they exist untracked; under git they are
    # ignored, and a file committed inside one is scanned like any other. The walk also skips every dot-folder and every folder
    # holding a .git entry (a nested checkout or worktree, e.g. .claude/worktrees/*), which is a different repo.
    ".git", ".hg", ".svn", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", "target",
})
_ROOT_EXCLUDED: Tuple[Tuple[str, str], ...] = (
    ("tests/", "pytest suites and fixtures plant fake keys on purpose; they are run, not scanned"),
    ("state/", "runtime state, ledgers and key material: never read"),
    ("data/", "downloaded market data at the repo root (apex/data/ is code and is scanned)"),
    ("logs/", "runtime logs"),
    ("reports/", "generated reports"),
    ("dist/", "build output"),
    ("build/", "build output"),
)

# Standalone Stage 1 bot folders (8 Lane B live-signing + 2 read-only/advisory).
STAGE1_BOT_DIRS: Tuple[str, ...] = (
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "stablecoin_depeg_bot",
    "sol_jito_bot",
    "meme_jito_bot",
    "hypercore_evm_arb",
    "pga_gas_optimizer",
)

# Build/test directories excluded strictly under mev_bot/, contracts/, and standalone Stage 1
# bot folders (never under apex/, scripts/, or deploy/).
MEV_EXCLUDED_DIR_NAMES = frozenset({"test", "artifacts", "cache", "out"})
MEV_AND_BOT_ROOT_DIRS = frozenset({"mev_bot", "contracts", *STAGE1_BOT_DIRS})
# The reviewed allowlist of repo-root-relative path prefixes that are never scanned (each with its reason).
SCAN_EXCLUDED_PATHS: Tuple[Tuple[str, str], ...] = _ROOT_EXCLUDED + tuple(
    (f"{bot}/{sub}/", "bot unit tests, fixtures and compiler output (fake keys by design)")
    for bot in sorted(MEV_AND_BOT_ROOT_DIRS) for sub in sorted(MEV_EXCLUDED_DIR_NAMES)
)

EXCLUDED_FILE_NAMES = frozenset({
    "viewers.json",
    "remote.json",
    "run.ps1",
    "mainnet.env",
    "testnet.env",
    "package-lock.json",
})

ENV_TEMPLATE_SUFFIXES: Tuple[str, ...] = (".example", ".sample", ".template")

EXCLUDED_SUFFIXES = frozenset({
    ".lock",
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".jks",
    ".der",
    ".crt",
    ".cer",
    ".env",
    ".parquet",
    ".joblib",
    ".pkl",
    ".pickle",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".pdf",
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".exe",
})

SOURCE_DIRS: Tuple[str, ...] = (
    "apex",
    "scripts",
    "deploy",
    "mev_bot",
    "contracts",
    *STAGE1_BOT_DIRS,
)
TEXT_SOURCE_SUFFIXES = frozenset({
    ".py",
    ".sol",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".html",
    ".htm",
    ".css",
    ".svg",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".ini",
    ".cfg",
    ".sh",
    ".ps1",
    ".bat",
    ".cmd",
    ".txt",
    ".template",
    ".example",
    ".sample",
    ".webmanifest",
    "",  # e.g. Dockerfile
})
# Check 1 reads every text file of the repo-wide set, docs and configs included (W66, R-030).
SECRET_SCAN_SUFFIXES = TEXT_SOURCE_SUFFIXES | frozenset({
    ".md", ".rs", ".mq5", ".mqh", ".set", ".service", ".timer", ".caddyfile", ".patch", ".csv", ".jsonl",
})

V2_WEB_ASSET_SUFFIXES = frozenset({
    ".html",
    ".htm",
    ".js",
    ".mjs",
    ".css",
    ".svg",
    ".json",
    ".webmanifest",
})

# Only these two documented outbound help links are permitted in static/v2 web assets.
ALLOWED_V2_HOSTS = frozenset({"tailscale.com", "hc-ping.com"})

# --------------------------------------------------------------------------- detection rules
_KEY_VAR_NAMES = (
    # W66 review: privateKey / private_key / secret-key in any case and any prefix (JSON, YAML, TOML, INI, JS, Python).
    r"[A-Za-z0-9_]*(?ai:private[_-]?key|secret[_-]?key)|"
    r"(?:[A-Za-z0-9_]+_)?RELAY_AUTH_KEY|"
    r"APEX_SOL_PRIVATE_KEY|APEX_SUI_PRIVATE_KEY|APEX_EVM_OPERATOR_PRIVATE_KEY|"
    r"APEX_ATOM_SOLVER_KEY|APEX_TELEGRAM_BOT_TOKEN|"
    r"(?:SOL_JITO|MEME_JITO)_(?:JUPITER_API_KEY|SWAP_API_KEY|AUTH_UUID)|"
    r"APEX_[A-Za-z0-9_]+_(?:KEY|TOKEN)|"
    r"(?:[A-Za-z0-9_]+_)?BOT_TOKEN|"
    r"HL_MAINNET_AGENT_KEY|HL_TESTNET_KEY|APEX_TOKEN"
)
_KEY_VAR_RE = re.compile(rf"\b(?:{_KEY_VAR_NAMES})\b")

# File-level Solana keypair byte-array detector (catches multi-line 32..64-byte arrays assigned to a
# key variable AND standalone bare 64-byte solana-keygen JSON/JS arrays with exact 0..255 byte bounds).
_U8 = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_SOL_KEYPAIR_TEXT_RE = re.compile(
    rf"""(?:\b(?:{_KEY_VAR_NAMES})\b['"\)\]]*\s*(?:[:=]|\|\||\?\?|\bor\b)\s*['"]?\[\s*(?:{_U8}\s*,\s*){{31,63}}{_U8}\s*,?\s*\]["']?|\[\s*(?:{_U8}\s*,\s*){{63}}{_U8}\s*,?\s*\])"""
)

# Reviewed public on-chain bytes32 digests in mev_bot/ (Aave V3 Borrow topic0 + 12 Morpho Blue market IDs) and the W69 Morpho
# target file (below).
KNOWN_PUBLIC_EVM_BYTES32 = frozenset({
    "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0", "0xd7d38220652d19c87099c3b23de9a70a1893620a050c635d1a94bd947c9c59a8",
    "0x96c47d3797394dd25e33f814216793a89d2e6edcc54d1dac3ab4c2b2d82a73b9", "0xe7aa046832007a975d4619260d221229e99cc27da2e6ef162881202b4cd2349b",
    "0xace279b5c6eff0a1ce7287249369fa6f4d3d32225e1629b04ef308e0eb568fb0", "0x78f6b57d825ef01a5dc496ad1f426a6375c685047d07a30cd07ac5107ffc7976",
    "0x64e7db7f042812d4335947a7cdf6af1093d29478aff5f1ccd93cc67f8aadfddc", "0xd13b1bad542045a8dc729fa0ffcc4f538b9771592c2666e1f09667dcf85804fc",
    "0xd2e8f6fd195556222d7a0314d4fb93fdf84ae920faaebba6dbcf584ac865e1f5", "0xf1c3d487f417d00952e037e551fa01ec663092139d90e31fc901b3cd83f84ebb",
    "0xd5a9fba2309a0b85972a96f2cc45f9784e786d712944d8fc0b31a6d9cb4f21d3", "0x45af9c72aa97978e143a646498c8922058b7c6f18b6f7b05d7316c8cf7ab942f",
    "0x707dddc200e95dc984feb185abf1321cabec8486dca5a9a96fb5202184106e54",
    # W69: the 12 Morpho Blue market ids of evm_hidden_edges_bot/targets/morpho_markets_1.json (keccak256 of public market
    # params; tests/node/w69_morpho_targets.test.mjs re-derives each from its provenance). Regenerating that file with a
    # different market set needs this list reviewed again (the audit then names the new id).
    "0x1247f1c237eceae0602eab1470a5061a6dd8f734ba88c7cdc5d6109fb0026b28", "0xbf02d6c6852fa0b8247d5514d0c91e6c1fbde9a168ac3fd2033028b5ee5ce6d0",
    "0xb8fef900b383db2dbbf4458c7f46acf5b140f26d603a6d1829963f241b82510e", "0xe1b65304edd8ceaea9b629df4c3c926a37d1216e27900505c04f14b2ed279f33",
    "0x8e7cc042d739a365c43d0a52d5f24160fa7ae9b7e7c9a479bd02a56041d4cf77", "0x64d65c9a2d91c36d56fbc42d69e979335320169b3df63bf92789e2c8883fcc64",
    "0xba3ba077d9c838696b76e29a394ae9f0d1517a372e30fd9a0fc19c516fb4c5a7", "0xbbf7ce1b40d32d3e3048f5cf27eeaa6de8cb27b80194690aab191a63381d8c99",
    "0x61765602144e91e5ac9f9e98b8584eae308f9951596fd7f5e0f59f21cd2bf664", "0x6d2fba32b8649d92432d036c16aa80779034b7469b63abc259b17678857f31c2",
    "0x45671fb8d5dea1c4fbca0b8548ad742f6643300eeb8dbd34ad64a658b2b05bca", "0x3274643db77a064abd3bc851de77556a4ad2e2f502f4f0c80845fa8f909ecf0b",
})

# Reviewed public cryptographic curve parameters (SEC 2 secp256k1 order n and generator Gx/Gy
# in keepers_evm/evm_live_signer.mjs). Still flagged if assigned to any _KEY_VAR_NAMES variable.
KNOWN_PUBLIC_CRYPTO_CONSTANTS = frozenset({
    "0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141",  # secp256k1 order n
    "0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798",  # secp256k1 generator Gx
    "0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8",  # secp256k1 generator Gy
    "0x7ae96a2b657c07106e64479eac3434e99cf0497512f58995c1396c28719501ee",  # secp256k1 GLV beta (cube root of 1 mod p)
    "0x5363ad4cc05c30e0a5261c028812645a122e22ea20816678df02967c1b23bd72",  # secp256k1 GLV lambda (cube root of 1 mod n)
})

_KNOWN_PUBLIC_HEX64 = KNOWN_PUBLIC_EVM_BYTES32 | KNOWN_PUBLIC_CRYPTO_CONSTANTS

SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str], str], ...] = (
    (
        "hex64_key",
        re.compile(r"\b0[xX][0-9a-fA-F]{64}(?:n\b|\b)"),
        "Hardcoded 0x 64-hex private key or secret literal",
    ),
    (
        "sui_private_key",
        re.compile(r"(?<![A-Za-z0-9])suiprivkey1[0-9a-z]{50,}(?![A-Za-z0-9])", re.IGNORECASE | re.ASCII),
        "Hardcoded Sui Bech32 private key",
    ),
    (
        "telegram_bot_token",
        re.compile(r"(?:\bbot|(?<![A-Za-z0-9_]))\d{6,14}:(?:AA[A-Za-z0-9_-]{24,}|[A-Za-z0-9_-]{33,})(?![A-Za-z0-9_-])"),
        "Hardcoded Telegram bot token",
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
        "Hardcoded Bearer authentication token",
    ),
    (
        "pem_private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "Embedded PEM private key block",
    ),
    (
        "api_sk_token",
        re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
        "Hardcoded sk- API secret key",
    ),
    (
        "github_pat",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        "Hardcoded GitHub personal access token",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "Hardcoded AWS access key ID",
    ),
    (
        "env_secret_literal",
        re.compile(rf"""\b(?:{_KEY_VAR_NAMES})\b['"\)\]]*\s*(?:[:=]|\|\||\?\?|\bor\b)\s*['"]([A-Za-z0-9_+/=:-]{{16,}})['"]"""),
        "Hardcoded secret credential assigned to key variable",
    ),
    (
        "env_secret_unquoted",
        re.compile(rf"""(?:^\s*|\bexport\s+|\$env:)(?:{_KEY_VAR_NAMES})\s*=\s*([A-Za-z0-9_+/=:-]{{20,}})(?=\s*(?:#|$))"""),
        "Hardcoded unquoted secret credential assigned to key variable",
    ),
    (
        "bare_hex64_key",
        re.compile(rf"""\b(?:{_KEY_VAR_NAMES})\b['"\)\]]*\s*(?:[:=]|\|\||\?\?|\bor\b|,)\s*['"]?([0-9a-fA-F]{{64}})(?![0-9a-fA-F])"""),
        "Hardcoded bare 64-hex private key assigned to key variable",
    ),
    (
        "bare_base58_key",
        re.compile(rf"""\b(?:{_KEY_VAR_NAMES})\b['"\)\]]*\s*(?:[:=]|\|\||\?\?|\bor\b|,)\s*['"]?([1-9A-HJ-NP-Za-km-z]{{43,96}})(?![A-Za-z0-9_])"""),
        "Hardcoded bare Base58 private key assigned to key variable",
    ),
    (
        "sol_base58_private_key",
        re.compile(r"(?<![A-Za-z0-9_/+=.-])[1-9A-HJ-NP-Za-km-z]{85,92}(?![A-Za-z0-9_/+=.-])"),
        "Hardcoded standalone 64-byte Base58 Solana private key",
    ),
    (
        "private_rpc_url",
        re.compile(
            r"""(?:https?|wss?|grpcs?)://(?:[A-Za-z0-9._-]+\.)?(?:quiknode\.pro(?::\d{1,5})?/([A-Za-z0-9_-]{12,})|(?:alchemy\.com|alchemyapi\.io)(?::\d{1,5})?/v2/([A-Za-z0-9_-]{12,})|infura\.io(?::\d{1,5})?/(?:ws/)?v3/([A-Za-z0-9_-]{12,})|p2pify\.com(?::\d{1,5})?/([A-Za-z0-9_-]{12,})|helius-rpc\.com(?::\d{1,5})?/\?(?:[^'"\s]*&)?api-key=([A-Za-z0-9_-]{12,})|rpcpool\.com(?::\d{1,5})?/([A-Za-z0-9_-]{12,})|blastapi\.io(?::\d{1,5})?/([A-Za-z0-9_-]{12,})|nodereal\.io(?::\d{1,5})?/v1/([A-Za-z0-9_-]{12,})|ankr\.com(?::\d{1,5})?/[A-Za-z0-9_-]+/([0-9a-fA-F]{32,}))""",
            re.IGNORECASE,
        ),
        "Hardcoded private RPC URL containing literal API/path token",
    ),
)

_PLACEHOLDER_MARKERS = ("YOUR_", "YOUR-", "REPLACE_ME", "CHANGE_ME", "CHANGEME", "PLACEHOLDER", "EXAMPLE", "DUMMY", "REDACTED", "XXXX")

# W66 (R-030, as corrected by the checker): raw 64-hex is every hash in the repo, so it is a key only in a file that loads or
# uses a private key. Outside SOURCE_DIRS the shape-only rules run in those files only; the new raw-hex and mnemonic rules run in
# those files everywhere. Format-specific rules (PEM private-key headers, sk-/ghp_/AKIA, bot tokens, key-variable assignments)
# run in every scanned file.
SIGNER_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:Account\.from_key|from_key|privateKeyToAccount|mnemonicToAccount|ethers\.Wallet|new\s+Wallet|"
    r"Wallet\.fromPhrase|fromMnemonic|from_mnemonic|mnemonicToSeed(?:Sync)?|Keypair\.from_bytes|Keypair\.from_base58_string|"
    r"fromSecretKey|Ed25519Keypair|Secp256k1Keypair|decodeSuiPrivateKey|SigningKey|eth_account|LocalAccount|nacl\.sign|"
    r"signTransaction|sign_transaction|signMessage|sign_message|signTypedData|sign_typed_data)(?![A-Za-z0-9_])"
)
# W66 review: a file that NAMES a key (its text, or its file name such as keys.py / wallet.yaml) also gets the shape-only rules
# (0x 64-hex, 64-byte base58, byte arrays), wherever it lives. Each term was measured to add 0 findings on the real tree. The raw-hex
# and mnemonic rules stay signer-only: key words in SIGNER_FILE_RE would add dozens of hash false positives.
KEY_NAME_RE = re.compile(r"(?ai)private[_ -]?key|secret[_ -]?key|mnemonic|seed[_ -]?phrase|\bsecret\b|\bpk\b")
KEY_FILE_NAME_RE = re.compile(r"(?i)key|secret|wallet|mnemonic|seed")
_KEY_NAME_RE_NEEDLES = (b"private", b"secret", b"mnemonic", b"seed", b"pk")   # each KEY_NAME_RE match holds one (lower-cased)
_SIGNER_GATED_RULES = frozenset({"hex64_key", "sol_base58_private_key"})
SIGNER_FILE_PATTERNS: Tuple[Tuple[str, re.Pattern[str], str], ...] = (
    ("signer_file_hex64", re.compile(r"(?<![0-9A-Za-z_])[0-9a-fA-F]{64}(?![0-9A-Za-z_])"),
     "Raw 64-hex literal in a file that loads or uses a private key"),
    ("mnemonic_phrase", re.compile(r"""(["'`])(?:[a-z]{3,8} ){11}[a-z]{3,8}(?:(?: [a-z]{3,8}){12})?\1"""),
     "Quoted 12/24-word mnemonic-shaped phrase in a file that loads or uses a private key"),
)
# Speed only (results identical): the check reads ~60 MB in ~1M lines, too many to visit one by one, so a file's lines are visited
# only where some active rule could match, and every active rule runs on each visited line exactly as before. Where a rule can match:
# - _RULE_NEEDLES: every match contains one of these ASCII substrings, compared ASCII-lower-cased (case-insensitive parts of the
#   rules are ASCII-only, so that is exact; every _KEY_VAR_NAMES alternative contains key, token or auth_uuid). They are searched
#   in text.encode("ascii", "replace").lower(), one byte per character, so its offsets are the text's offsets;
# - _RULE_SUBSTRING_RE: every match contains a match of this regex on the same line;
# - otherwise the rule's MULTILINE twin over the "\n"-joined lines: a line match is also a twin match there (^/$ meet every
#   line, and each lookaround treats "\n" like a string edge), so it lies inside the span of some twin match.
# A rule with no hit in a file is not run there; a line no hit touches cannot match any active rule.
_KEY_NAME_NEEDLES = (b"key", b"token", b"auth_uuid")
_RULE_NEEDLES: Dict[str, Tuple[bytes, ...]] = {
    "hex64_key": (b"0x",), "sui_private_key": (b"suiprivkey1",), "bearer_token": (b"bearer",),
    "pem_private_key": (b"private key-----",), "api_sk_token": (b"sk-",),
    "github_pat": (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_"), "aws_access_key": (b"akia",),
    "env_secret_literal": _KEY_NAME_NEEDLES, "env_secret_unquoted": _KEY_NAME_NEEDLES, "bare_hex64_key": _KEY_NAME_NEEDLES,
    "bare_base58_key": _KEY_NAME_NEEDLES, "private_rpc_url": (b"://",),
}
_RULE_SUBSTRING_RE: Dict[str, re.Pattern[str]] = {"telegram_bot_token": re.compile(r"\d{6}:")}   # the token's last 6 digits + ":"
_FILE_PREFILTER: Dict[str, re.Pattern[str]] = {
    rule_id: re.compile(pat.pattern, pat.flags | re.MULTILINE) for rule_id, pat, _ in SECRET_PATTERNS + SIGNER_FILE_PATTERNS
    if rule_id not in _RULE_NEEDLES and rule_id not in _RULE_SUBSTRING_RE
}
_SOL_KEYPAIR_PREFILTER = re.compile(r"\[\s*\d")      # both _SOL_KEYPAIR_TEXT_RE forms hold "[", optional space, then a byte


@functools.lru_cache(maxsize=64)
def _needle_re(needles: frozenset) -> "re.Pattern[bytes]":
    return re.compile(b"|".join(re.escape(n) for n in sorted(needles)))


def _candidate_lines(lines: List[str], spans: List[Tuple[int, int]]) -> List[int]:
    """Indexes of the lines that any (start, end) offset span in the "\\n"-joined lines touches."""
    starts = list(itertools.accumulate((len(s) + 1 for s in lines), initial=0))
    hit = set()
    for s, e in spans:
        hit.update(range(bisect.bisect_right(starts, s) - 1, bisect.bisect_right(starts, max(s, e - 1))))
    return sorted(hit)


_VALUE_GROUP_RULES = frozenset({"env_secret_literal", "env_secret_unquoted", "bare_hex64_key", "bare_base58_key", "private_rpc_url"})


def _redact_match(m: "re.Match[str]", groups: bool) -> str:
    """The match with its value capture group(s) replaced by <redacted> (the key name stays readable), or all of it."""
    spans = [m.span(i) for i in range(1, (m.re.groups if groups else 0) + 1) if m.group(i)]
    if not spans:
        return "<redacted>"
    out, pos = [], m.start()
    for a, b in spans:
        out.append(m.string[pos:a] + "<redacted>")
        pos = b
    return "".join(out) + m.string[pos:m.end()]


def _redact_secrets(text: str) -> str:
    """W66 review (P2-1): every value any secret rule matches is replaced by <redacted> before it reaches a snippet (--json, app)."""
    for rule_id, pat, _ in SECRET_PATTERNS + SIGNER_FILE_PATTERNS:
        grp = rule_id in _VALUE_GROUP_RULES
        text = pat.sub(lambda m, g=grp: _redact_match(m, g), text)
    return _SOL_KEYPAIR_TEXT_RE.sub("<redacted>", text)


# Reviewed raw 64-hex lines in signer files: path -> (exact line count, reason). More or fewer lines is a finding.
REVIEWED_SIGNER_FILE_HEX64: Dict[str, Tuple[int, str]] = {
    "apex/live/deribit_mt5_pred_transports.py": (
        4, "KNOWN_FIXTURE_COUNSEL_PINS: sha256 pins of the checked-in counsel fixtures, kept so they are refused as live records."),
    "docs/pending/WAVE40H_MEME_M7_M10_PROPOSAL.md": (
        5, "snapshot_sha256 and the M7-M10 prefix_sha256 proof table of a research proposal."),
    "mev_bot/multichain_evm_keeper.mjs": (
        1, "SEALED_RUNTIME_KECCAK: keccak256 of the sealed executor's deployed runtime bytecode (public on chain)."),
}

# W69 round 2: reviewed EXACT-VALUE lists of public on-chain ids (0x + 64 hex), one data file per list: list path -> reason.
# A list file is {"schema": REVIEWED_PUBLIC_IDS_SCHEMA, "generator": "<repo path>", "files": {"<repo path>": ["0x<64 hex,
# lowercase>", ...]}}. Each covered path sits under the list's own top-level folder, and each id is exempt from hex64_key
# ONLY in the file that lists it, ONLY as that exact value (case-insensitive); every other 64-hex value there still fails.
# A covered file is closed: every 64+ hex run in it must be a listed 0x id (bare or 0X runs fail), any key name anywhere
# in it fails (they hold public data only), and every listed id must still appear in it (no pre-authorised ids). A
# missing list waives nothing; a malformed one waives nothing and fails. The full id set is in the diff of the list file.
# Generated lists are written by the named generator; a new list here is a reviewed code change.
REVIEWED_PUBLIC_IDS_SCHEMA = "apex.reviewed_public_ids.v1"
REVIEWED_PUBLIC_ID_LISTS: Dict[str, str] = {
    "sui_mev_bot/targets/reviewed_public_ids.json": (
        "W69 sui_mev_bot route registry, provenance, generator hints and the armed-start lineage pins: public Sui package "
        "/ shared-object / type ids, each read on Sui mainnet by targets/generate_sui_registry.mjs (read-only GraphQL)."),
}
_REVIEWED_ID_RE = re.compile(r"0x[0-9a-f]{64}")
_HEX64_RUN_RE = re.compile(r"(0[xX])?[0-9a-fA-F]{64,}")

HTTP_URL_RE = re.compile(r"https?://[^\s'\"`<>)]+")
PROTO_REL_LOAD_RE = re.compile(
    r"""(?:src|href|url)\s*(?:=|\()\s*['"]?//([A-Za-z0-9.-]+\.[A-Za-z]{2,})""",
    re.IGNORECASE,
)
INLINE_SCRIPT_RE = re.compile(
    r"<script\b([^>]*)>([\s\S]*?)</script>",
    re.IGNORECASE,
)
INLINE_EVENT_ATTR_RE = re.compile(
    r"""\bon(?:click|dblclick|load|error|mouseover|mouseenter|mouseleave|focus|blur|submit|change|input|keydown|keyup|pointerdown)\s*=""",
    re.IGNORECASE,
)
JS_URI_RE = re.compile(r"""(?:href|src)\s*=\s*['"]\s*javascript:""", re.IGNORECASE)
JS_UNSAFE_EXEC_RE = re.compile(
    r"""\b(?:eval\s*\(|new\s+Function\s*\(|document\.write(?:ln)?\s*\()|['"`]\s*javascript:""",
    re.IGNORECASE,
)

# W63 E3: an HTML sink (innerHTML/outerHTML assignment or insertAdjacentHTML) and a raw property read on its right-hand side.
HTML_SINK_RE = re.compile(r"\.(?:innerHTML|outerHTML)\s*\+?=(?!=)|\.insertAdjacentHTML\s*\(")
RAW_PROPERTY_READ_RE = re.compile(
    r"""^[A-Za-z_$][\w$]*(?:\??\.[A-Za-z_$][\w$]*|\[\d+\])+(?:\s*\|\|\s*(?:"[^"]*"|'[^']*'|``))?$"""
)
# Reviewed HTML sinks whose raw property read is safe, keyed by (file, expression) -> (count, reason). Every entry needs a reason; an
# entry whose reason is empty, or whose count is not a positive int, is not honoured. A new sink reading data without esc() fails the
# audit until it is escaped or reviewed here. W64: count pins how many sink lines in that file read that expression (comment lines not
# counted), so a review covers those sinks only: one more is a violation (static_v2_xss.reviewed_sink_count_exceeded), and so is one
# fewer while some remain (static_v2_xss.reviewed_sink_stale), because a pin left above the real count would let that many new sinks
# in unreviewed. An entry with no sink left is caught by tests/test_security_audit_scope_w63.py, which pins the real tree exactly.
REVIEWED_HTML_SINKS: Dict[Tuple[str, str], Tuple[int, str]] = {
    ("apex/app/static/app.js", "d.effect"): (
        1, "confirmDialog(): d comes from describe(), the page's own action table; its HTML is authored copy and every request "
        "parameter it shows is esc()-wrapped there (dir, gear value)."),
    ("apex/app/static/v2/app.js", "d.effect"): (
        1, "confirmDialog(): d comes from describe(), the page's own action table; its HTML is authored copy and every request "
        "parameter it shows is esc()-wrapped there (dir, gear value)."),
    ("apex/app/static/app.js", 'opts.empty || "No data yet."'): (
        1, "chart(): opts.empty is authored HTML passed by the page's own callers, never server data."),
    ("apex/app/static/app.js", "h.s.color"): (
        1, "chart() hover dots: series colours come from the page's own palette constants, never server data."),
    ("apex/app/static/app.js", "s.color"): (
        1, "chart() legend swatch: series colours come from the page's own palette constants; the series name is esc()-wrapped."),
    ("apex/app/static/v2/app.js", "b.innerHTML"): (
        1, "command HUD refresh: copies markup between two nodes the page itself rendered (the fresh HUD built by its own escaping "
        "renderer), so it adds nothing that was not already escaped."),
    ("apex/app/static/v2/app.js", "res.html"): (
        3, "ApexIntelWorkbench render*ResultsHtml(): intel_workbench.js builds this HTML and esc()-wraps every data field itself."),
    ("apex/app/static/v2/live.js", "x.cls"): (
        1, "drawHeat(): class list built from fixed strings and the computed tier/side flags, never server text."),
    ("apex/app/static/v2/live.js", "x.href"): (
        1, "drawHeat(): '#/coin/' + encodeURIComponent(coin), so the coin cannot leave the attribute."),
    ("apex/app/static/v2/live.js", "x.style"): (
        1, "drawHeat(): numbers formatted with toFixed() and a colour from heatFill(), never server text."),
    ("apex/app/static/v2/live.js", "x.inner"): (
        1, "drawHeat(): tileInner() esc()-wraps the coin and formats every figure through fsusd()/fpct()."),
}

# Reviewed GET /api/* routes explicitly classified as viewer-safe (every non-ping
# route still runs through for_viewer() or role-scoped handlers in server.py).
VIEWER_SAFE_API_ROUTES: frozenset[str] = frozenset({
    "/api/ping", "/api/overview", "/api/health", "/api/runners", "/api/runner",
    "/api/testnet", "/api/testnet/live", "/api/book", "/api/papers", "/api/estate",
    "/api/statarb", "/api/attention", "/api/research", "/api/strategies", "/api/desk",
    "/api/desk/timings", "/api/liquidity", "/api/mainnet/liquidity", "/api/testnet/markets",
    "/api/builder/check", "/api/portfolio", "/api/mainnet", "/api/controls", "/api/apex2",
    "/api/candles", "/api/depth", "/api/ideas", "/api/shocks", "/api/guide",
    "/api/kill_status", "/api/stream", "/api/cockpit", "/api/sim-studio", "/api/war-room",
    "/api/ddq", "/api/arsenal", "/api/options", "/api/venues/connectivity", "/api/predictions",
    # Wave 61 B8 live stack status feeds: owner_detail dropped by for_viewer, addresses and paths masked
    "/api/live/mt5_bridge", "/api/live/fleet_reconcile", "/api/live/carry_runner", "/api/live/kernels",
    "/api/live/stage5_7", "/api/live/ws_health", "/api/live/relay_fanout",
    # Wave 61 B13 desk status feeds: owner_detail dropped by for_viewer, addresses and paths masked
    "/api/desk/o4_alert", "/api/desk/o2_liq_map_engine", "/api/desk/o1_liquidation_shadow", "/api/desk/o3_oracle_lag",
    "/api/desk/r1_rate_map",
})

_COOKIE_HTTPONLY_RE = re.compile(r"(?:^|;\s*)httponly(?:\s*;|$)", re.IGNORECASE)
_COOKIE_SAMESITE_RE = re.compile(r"(?:^|;\s*)samesite=(?:strict|lax)(?:\s*;|$)", re.IGNORECASE)
_COOKIE_SECURE_RE = re.compile(r"(?:^|;\s*)secure(?:\s*;|$)", re.IGNORECASE)

STRATEGY_FORBIDDEN_MODULES = frozenset({
    "eth_account",
    "web3",
    "ccxt",
    "hyperliquid",
    "solana",
    "solders",
    "bip_utils",
    "mnemonic",
    "ecdsa",
    "eth_keys",
    "coincurve",
    "nacl",
    "keyring",
})

STRATEGY_FORBIDDEN_PREFIXES = (
    "apex.live",
)

STRATEGY_KEY_REF_RE = re.compile(
    r"\b(?:HL_MAINNET_AGENT_KEY|HL_TESTNET_KEY|PRIVATE_KEY|sign_transaction|sign_message|Account\.from_key)\b"
)

SAFE_YAML_LOADERS = frozenset({"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"})
SUBPROCESS_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"})


@dataclass(frozen=True)
class Finding:
    check_id: str
    severity: str
    file: str
    line: int
    message: str
    snippet: str = ""

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


# --------------------------------------------------------------------------- path helpers
def is_excluded_path(rel_path: Path) -> bool:
    """Return True if rel_path (relative to the repo root) is in SCAN_EXCLUDED_PATHS, or names a secret or non-source file."""
    rel = PurePosixPath(*rel_path.parts).as_posix().lower()
    if any(rel.startswith(prefix) for prefix, _ in SCAN_EXCLUDED_PATHS):
        return True
    name = rel_path.name.lower()
    if name in EXCLUDED_FILE_NAMES:
        return True
    # W66 review: a checked-in template (deploy/.env.example, env_templates/*.env.example) holds placeholders and is scanned, so a
    # real key pasted into one is caught; real .env files (.env, .env.local, mainnet.env, x.env.bak) are never read.
    template = name.endswith(ENV_TEMPLATE_SUFFIXES)
    if name.startswith("token") or (not template and (name.startswith(".env") or name.endswith(".env") or ".env." in name)):
        return True
    if rel_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _walk_dir_kept(dirpath: str, rel_dir: str, d: str) -> bool:
    """No-git walk: keep a sub-folder unless it is generated, a dot-folder, excluded by path, or a nested checkout (.git entry)."""
    if d.startswith(".") or d.lower() in GENERATED_DIR_NAMES or is_excluded_path(Path(rel_dir + d + "/x")):
        return False
    return not os.path.lexists(os.path.join(dirpath, d, ".git"))


# P3: run_audit() lists the repo once and every check of that run reads the same list (per thread / async context).
_FILE_LIST_CACHE: contextvars.ContextVar[Optional[Dict[str, Tuple[Tuple[str, ...], str]]]] = contextvars.ContextVar(
    "security_audit_file_list", default=None)


def _repo_file_list(root: Path) -> Tuple[List[str], str]:
    """Sorted repo-relative posix paths and where they came from (cached for the duration of one run_audit())."""
    cache = _FILE_LIST_CACHE.get()
    key = str(Path(root).resolve())
    if cache is not None and key in cache:
        files, source = cache[key]
        return list(files), source
    files_l, source = _list_repo_files(root)
    if cache is not None:
        cache[key] = (tuple(files_l), source)
    return files_l, source


def _list_repo_files(root: Path) -> Tuple[List[str], str]:
    """Sorted repo-relative posix paths and where they came from: `git ls-files` (tracked plus untracked-not-ignored) when root
    is a git work tree's top level, else a directory walk that prunes GENERATED_DIR_NAMES, dot-folders, nested checkouts and
    SCAN_EXCLUDED_PATHS."""
    reason = "git unavailable"
    try:
        top = subprocess.run(["git", "-C", str(root), "rev-parse", "--show-toplevel"], capture_output=True, timeout=60)
        if top.returncode != 0:
            reason = "not a git work tree, or git refused it"
        elif Path(top.stdout.decode("utf-8", "replace").strip()).resolve() == root.resolve():
            out = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                 capture_output=True, timeout=120)
            if out.returncode == 0:
                return sorted({p for p in out.stdout.decode("utf-8", "replace").split("\0") if p}), "git ls-files"
            reason = "git ls-files failed"
        else:
            reason = "root is below the git work tree top level"
    except (OSError, subprocess.SubprocessError):
        pass
    files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir + "/"
        dirnames[:] = sorted(d for d in dirnames if _walk_dir_kept(dirpath, rel_dir, d))
        files.extend(rel_dir + f for f in filenames)
    return sorted(files), f"directory walk ({reason})"


def _scan_files(root: Path, prefixes: Sequence[str], suffixes: Iterable[str]) -> List[Path]:
    """Files of the repo file set under any of prefixes (all when empty) with a listed suffix, minus is_excluded_path()."""
    sfx, pre = frozenset(suffixes), tuple(p.rstrip("/") + "/" for p in prefixes)
    out: List[Path] = []
    for rel in _repo_file_list(root)[0]:
        if (pre and not rel.startswith(pre)) or PurePosixPath(rel).suffix.lower() not in sfx:
            continue
        if is_excluded_path(PurePosixPath(rel)):
            continue
        p = root / rel
        if not p.is_symlink() and p.is_file():  # a listed file that is gone (deleted, mid-scan) is skipped
            out.append(p)
    return out


def _empty_scan(check: str, what: str) -> Finding:
    """W66: a check whose required file set scans 0 files is broken, not passing."""
    return Finding(f"{check}.empty_scan", "CRITICAL", what, 1, f"{check} scanned 0 files under {what}: a required file set "
                   "that is empty means the check is broken or the tree is wrong, so it fails")


def _iter_source_files(root: Path, subdirs: Sequence[str] = SOURCE_DIRS) -> List[Path]:
    """Deterministically collect non-secret text source files under selected directories."""
    return _scan_files(root, subdirs, TEXT_SOURCE_SUFFIXES)


def _read_text_safe(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _read_listed(path: Path) -> str | None:
    """Read a file found by a directory listing. None when it vanished between the listing and the read
    (a temp file, an editor swap); the caller skips it. Any other OSError still raises, so the caller fails closed."""
    try:
        return _read_text_safe(path)
    except FileNotFoundError:
        return None


def _line_number_for_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _host_allowed(host: str, allowlist: frozenset[str]) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    return any(h == domain or h.endswith("." + domain) for domain in allowlist)


_PLACEHOLDER_FILTERED_RULES = frozenset({
    "env_secret_literal",
    "env_secret_unquoted",
    "bare_base58_key",
    "sol_base58_private_key",
    "private_rpc_url",
    "telegram_bot_token",
})


# --------------------------------------------------------------------------- check 1: hardcoded secrets
def _reviewed_hex_pin(rel: str) -> int:
    """The reviewed raw-hex line count of a signer file, or 0 (not reviewed: missing, malformed count, or blank reason)."""
    entry = REVIEWED_SIGNER_FILE_HEX64.get(rel)
    if not (isinstance(entry, tuple) and len(entry) == 2):
        return 0
    count, reason = entry
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return 0
    return count if isinstance(reason, str) and reason.strip() else 0


def _parse_reviewed_id_list(list_rel: str, text: str) -> Dict[str, frozenset]:
    """Strictly parse one REVIEWED_PUBLIC_ID_LISTS file: covered repo path -> frozenset of exact lowercase 0x ids.
    Raises ValueError (no detail) on any deviation; the list file itself is covered by the union of its ids."""
    doc = json.loads(text)
    if not isinstance(doc, dict) or set(doc) != {"schema", "generator", "files"} or doc["schema"] != REVIEWED_PUBLIC_IDS_SCHEMA:
        raise ValueError("shape")
    files = doc["files"]
    if not isinstance(doc["generator"], str) or not isinstance(files, dict) or not files:
        raise ValueError("files")
    top = list_rel.split("/", 1)[0] + "/"
    out: Dict[str, frozenset] = {}
    for rel, ids in files.items():
        parts = rel.split("/") if isinstance(rel, str) else []
        if (not rel.startswith(top) or "\\" in rel or any(p in ("", ".", "..") for p in parts) or rel == list_rel
                or not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
                or not all(isinstance(i, str) and _REVIEWED_ID_RE.fullmatch(i) for i in ids)):
            raise ValueError("entry")
        out[rel] = frozenset(ids)
    out[list_rel] = frozenset().union(*out.values())
    return out


def _reviewed_public_ids(root: Path) -> Tuple[Dict[str, frozenset], List[Finding]]:
    """Covered file -> its exact reviewed ids, from every REVIEWED_PUBLIC_ID_LISTS file that exists and is well formed."""
    covered: Dict[str, frozenset] = {}
    findings: List[Finding] = []
    for list_rel, reason in REVIEWED_PUBLIC_ID_LISTS.items():
        path = root / list_rel
        if not (isinstance(reason, str) and len(reason.strip()) >= 40) or not path.is_file():
            continue   # no review or no list: nothing is exempt, so every id in the data files still fails hex64_key
        try:
            parsed = _parse_reviewed_id_list(list_rel, _read_text_safe(path))
        except (ValueError, KeyError, TypeError, AttributeError):
            findings.append(Finding("hardcoded_secrets.reviewed_public_ids_invalid", "CRITICAL", list_rel, 1,
                                    f"{list_rel}: not a well-formed {REVIEWED_PUBLIC_IDS_SCHEMA} list; it exempts nothing"))
            continue
        for rel, ids in parsed.items():
            if rel in covered:
                findings.append(Finding("hardcoded_secrets.reviewed_public_ids_invalid", "CRITICAL", list_rel, 1,
                                        f"{rel} is covered by more than one reviewed id list"))
                continue
            covered[rel] = ids
    return covered, findings


def _reviewed_id_file_findings(rel: str, lines: List[str], text: str, ids: frozenset) -> List[Finding]:
    """A file a reviewed id list covers holds public data only: no key name, no unlisted 64+ hex run, no stale id."""
    out: List[Finding] = []
    for lineno, line in enumerate(lines, 1):
        if _KEY_VAR_RE.search(line) or KEY_NAME_RE.search(line):
            out.append(Finding("hardcoded_secrets.reviewed_public_id_file_key_name", "CRITICAL", rel, lineno,
                               "A file of public on-chain ids names a key (they never need one)", _redact_secrets(line.strip())[:120]))
        for m in _HEX64_RUN_RE.finditer(line):
            if m.group(1) != "0x" or m.group(0).lower() not in ids or len(m.group(0)) != 66:
                out.append(Finding("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", "CRITICAL", rel, lineno,
                                   "64+ hex run that is not an exact reviewed 0x id of this file", "<redacted>"))
    present = {m.group(0).lower() for m in _HEX64_RUN_RE.finditer(text)}
    stale = sorted(ids - present)
    if stale:
        out.append(Finding("hardcoded_secrets.reviewed_public_id_unused", "CRITICAL", rel, 1,
                           f"{len(stale)} reviewed id(s) listed for {rel} no longer appear in it: regenerate the list"))
    return out


def check_hardcoded_secrets(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    files = _scan_files(root, (), SECRET_SCAN_SUFFIXES)
    if not files:
        return [_empty_scan("hardcoded_secrets", "the repo file set")], 0
    reviewed_ids, list_findings = _reviewed_public_ids(root)
    findings.extend(list_findings)
    seen_reviewed = set()
    for path in files:
        rel = _rel_posix(path, root)
        text = _read_listed(path)
        if text is None:
            continue
        lines = text.splitlines()
        exact_ids = reviewed_ids.get(rel, frozenset())
        if rel in reviewed_ids:
            seen_reviewed.add(rel)
            findings.extend(_reviewed_id_file_findings(rel, lines, text, exact_ids))
        joined = "\n".join(lines)
        lowb = joined.encode("ascii", "replace").lower()   # one byte per character: offsets match joined's
        signer = bool(SIGNER_FILE_RE.search(text))
        shape_rules = (signer or rel.split("/", 1)[0] in SOURCE_DIRS or bool(KEY_FILE_NAME_RE.search(PurePosixPath(rel).name))
                       or (any(n in lowb for n in _KEY_NAME_RE_NEEDLES) and bool(KEY_NAME_RE.search(text))))
        raw_hex_lines: List[int] = []
        rules, needles_on, spans = [], set(), []
        for rule_id, pat, msg in SECRET_PATTERNS + (SIGNER_FILE_PATTERNS if signer else ()):
            if not shape_rules and rule_id in _SIGNER_GATED_RULES:
                continue
            needles = _RULE_NEEDLES.get(rule_id)
            if needles is not None:
                if any(n in lowb for n in needles):
                    rules.append((rule_id, pat, msg))
                    needles_on.update(needles)
                continue
            found = [m.span() for m in (_RULE_SUBSTRING_RE.get(rule_id) or _FILE_PREFILTER[rule_id]).finditer(joined)]
            if found:
                rules.append((rule_id, pat, msg))
                spans.extend(found)
        if needles_on:
            spans.extend(m.span() for m in _needle_re(frozenset(needles_on)).finditer(lowb))
        for idx in _candidate_lines(lines, spans) if rules else ():
            lineno, line = idx + 1, lines[idx]
            flagged = False
            for rule_id, pat, msg in rules:
                for m in pat.finditer(line):
                    if rule_id == "signer_file_hex64":
                        if flagged or "0x" + m.group(0).lower() in _KNOWN_PUBLIC_HEX64:
                            continue
                        if _reviewed_hex_pin(rel):
                            raw_hex_lines.append(lineno)
                            break
                    elif rule_id == "hex64_key":
                        value = m.group(0).rstrip("n").lower()
                        if (value in _KNOWN_PUBLIC_HEX64 or value in exact_ids) and not _KEY_VAR_RE.search(line):
                            continue
                    elif rule_id in _PLACEHOLDER_FILTERED_RULES:
                        token_val = next((g for g in m.groups() if g), m.group(0)).upper()
                        if any(marker in token_val for marker in _PLACEHOLDER_MARKERS):
                            continue
                    findings.append(
                        Finding(
                            check_id=f"hardcoded_secrets.{rule_id}",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=msg,
                            snippet=_redact_secrets(line.strip())[:120],
                        )
                    )
                    flagged = True
                    break
        pin = _reviewed_hex_pin(rel)
        if pin and len(raw_hex_lines) != pin:
            findings.append(Finding(
                "hardcoded_secrets.signer_file_hex64_count", "CRITICAL", rel, (raw_hex_lines or [1])[-1],
                f"{rel}: REVIEWED_SIGNER_FILE_HEX64 reviewed {pin} raw 64-hex lines but {len(raw_hex_lines)} remain (lines "
                + ", ".join(map(str, raw_hex_lines)) + "): review the change and set the count to match"))
        for m in (_SOL_KEYPAIR_TEXT_RE.finditer(text) if _SOL_KEYPAIR_PREFILTER.search(text) else ()):
            if not shape_rules and not _KEY_VAR_RE.search(m.group(0)):
                continue
            findings.append(
                Finding(
                    check_id="hardcoded_secrets.sol_keypair_array",
                    severity="CRITICAL",
                    file=rel,
                    line=_line_number_for_offset(text, m.start()),
                    message="Hardcoded Solana byte-array private key",
                    snippet=_redact_secrets(" ".join(m.group(0).split()))[:120],
                )
            )
    for rel in sorted(set(reviewed_ids) - seen_reviewed):
        findings.append(Finding("hardcoded_secrets.reviewed_public_id_unused", "CRITICAL", rel, 1,
                                f"{rel} is in a reviewed id list but is not a scanned file: regenerate the list"))
    return findings, len(files)


# --------------------------------------------------------------------------- check 2: static/v2 zero-CDN & URLs
def check_static_v2_external_urls(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    files = _scan_files(root, ("apex/app/static/v2",), V2_WEB_ASSET_SUFFIXES)
    if not files:
        return [_empty_scan("static_v2_external_urls", "apex/app/static/v2/")], 0

    for path in files:
        rel = _rel_posix(path, root)
        text = _read_listed(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in HTTP_URL_RE.finditer(line):
                raw_url = m.group(0)
                # Ignore JS template placeholders like https://${esc(P.host)}/v2/
                after_scheme = raw_url.split("://", 1)[1]
                if after_scheme.startswith("${"):
                    continue
                parsed = urlparse(raw_url)
                host = parsed.hostname or ""
                if not _host_allowed(host, ALLOWED_V2_HOSTS):
                    findings.append(
                        Finding(
                            check_id="static_v2_external_urls.disallowed_host",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=f"Disallowed external URL host '{host or raw_url}' in v2 web asset",
                            snippet=raw_url[:120],
                        )
                    )
            for m in PROTO_REL_LOAD_RE.finditer(line):
                host = m.group(1)
                if not _host_allowed(host, ALLOWED_V2_HOSTS):
                    findings.append(
                        Finding(
                            check_id="static_v2_external_urls.protocol_relative",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=f"Disallowed protocol-relative external resource host '{host}' in v2 web asset",
                            snippet=line.strip()[:120],
                        )
                    )
    return findings, len(files)


# --------------------------------------------------------------------------- check 3: static XSS & inline scripts (v2 and classic)
def _template_interpolations(text: str) -> List[str]:
    """The ``${...}`` expressions of a line, brace-balanced, in order."""
    out: List[str] = []
    i = 0
    while True:
        j = text.find("${", i)
        if j < 0:
            return out
        depth, k = 0, j + 2
        while k < len(text):
            c = text[k]
            if c == "{":
                depth += 1
            elif c == "}":
                if depth == 0:
                    break
                depth -= 1
            k += 1
        out.append(text[j + 2:k].strip())
        i = k + 1


# Trailing statement end: `;`, closing braces/parens of a one-line body or callback. Stripping it never makes a call or an
# escaped read match RAW_PROPERTY_READ_RE (`esc(d.x)` becomes `esc(d.x`, still not a bare property read).
_STMT_END_RE = re.compile(r"[\s;)}]+$")


def _js_code_lines(text: str) -> List[Tuple[int, str]]:
    """(line number, code) for each line that is not wholly a comment. A line is a comment when it starts with `//`, or lies inside
    a `/* ... */` block that opened at the start of a line; a `*`-leading line outside such a block is code (W66, #630 review)."""
    out: List[Tuple[int, str]] = []
    in_block = False
    for lineno, line in enumerate(text.splitlines(), 1):
        code = line
        if in_block:
            end = code.find("*/")
            if end < 0:
                continue
            code, in_block = code[end + 2:], False
        stripped = code.lstrip()
        while stripped.startswith("/*"):
            end = stripped.find("*/", 2)
            if end < 0:
                in_block = True
                break
            stripped = stripped[end + 2:].lstrip()
        if in_block or not stripped or stripped.startswith("//"):
            continue
        out.append((lineno, stripped))
    return out


def _raw_html_sink_reads(line: str) -> List[str]:
    """Raw property reads written into an HTML sink on this line (see the module docstring, check 3)."""
    m = HTML_SINK_RE.search(line)
    if not m:
        return []
    rhs = line[m.end():]
    found: List[str] = [e for e in _template_interpolations(rhs) if RAW_PROPERTY_READ_RE.match(e)]
    whole = _STMT_END_RE.sub("", rhs).strip()       # W66: `{ el.innerHTML = d.evil; }` and `...; });` end the statement
    if RAW_PROPERTY_READ_RE.match(whole):
        found.append(whole)
    for part in re.split(r"\s\+\s", rhs):
        part = _STMT_END_RE.sub("", part).strip()
        if part != whole and RAW_PROPERTY_READ_RE.match(part):
            found.append(part)
    return list(dict.fromkeys(found))


def _reviewed_sink_pin(rel: str, expr: str) -> int:
    """The pinned count of a reviewed (file, expression) sink, or 0 when it is not reviewed (missing, malformed, blank reason)."""
    entry = REVIEWED_HTML_SINKS.get((rel, expr))
    if not (isinstance(entry, tuple) and len(entry) == 2):
        return 0
    count, reason = entry
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return 0
    return count if isinstance(reason, str) and reason.strip() else 0


def check_static_v2_xss(root: Path) -> Tuple[List[Finding], int]:
    """Check 3 over all of apex/app/static/ (W63 E3: the classic page at /?classic=1 is served too, so it is held to the same rules)."""
    findings: List[Finding] = []
    files = _scan_files(root, ("apex/app/static",), {".html", ".htm", ".js", ".mjs"})
    if not files:
        return [_empty_scan("static_v2_xss", "apex/app/static/")], 0

    for path in files:
        rel = _rel_posix(path, root)
        text = _read_listed(path)
        if text is None:
            continue
        suffix = path.suffix.lower()
        if suffix in {".html", ".htm"}:
            for m in INLINE_SCRIPT_RE.finditer(text):
                attrs, body = m.group(1), m.group(2)
                has_src = bool(re.search(r"\bsrc\s*=", attrs, re.IGNORECASE))
                if not has_src or body.strip():
                    lineno = _line_number_for_offset(text, m.start())
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.inline_script",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Inline <script> body detected in static/v2 HTML (violates strict CSP)",
                            snippet=m.group(0).strip().splitlines()[0][:120],
                        )
                    )
            for lineno, line in enumerate(text.splitlines(), 1):
                if INLINE_EVENT_ATTR_RE.search(line):
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.inline_event_handler",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Inline DOM event handler attribute detected in static/v2 HTML",
                            snippet=line.strip()[:120],
                        )
                    )
                if JS_URI_RE.search(line):
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.javascript_uri",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="javascript: URI detected in static/v2 HTML",
                            snippet=line.strip()[:120],
                        )
                    )
        else:
            reviewed_lines: Dict[str, List[int]] = {}
            for lineno, line in _js_code_lines(text):
                if JS_UNSAFE_EXEC_RE.search(line):
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.unsafe_js_sink",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Unsafe dynamic JS execution or javascript: URI in static/v2 script",
                            snippet=line.strip()[:120],
                        )
                    )
                for expr in _raw_html_sink_reads(line):
                    if _reviewed_sink_pin(rel, expr):
                        reviewed_lines.setdefault(expr, []).append(lineno)
                        continue
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.unescaped_html_sink",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=f"HTML sink writes the raw property read {expr[:60]!r} without esc(): escape it, or review it "
                                    "into REVIEWED_HTML_SINKS with a reason",
                            snippet=line.strip()[:120],
                        )
                    )
            findings.extend(_reviewed_sink_count_findings(rel, reviewed_lines))
    return findings, len(files)


def _reviewed_sink_count_findings(rel: str, reviewed_lines: Dict[str, List[int]]) -> List[Finding]:
    """W64: each reviewed (file, expression) sink must occur exactly as often as REVIEWED_HTML_SINKS pins it (sorted: deterministic)."""
    out: List[Finding] = []
    for (frel, expr) in sorted(k for k in REVIEWED_HTML_SINKS if k[0] == rel):
        pin = _reviewed_sink_pin(frel, expr)
        if not pin:
            continue
        seen = reviewed_lines.get(expr, [])
        if len(seen) > pin:
            out.append(Finding(
                check_id="static_v2_xss.reviewed_sink_count_exceeded", severity="CRITICAL", file=rel, line=seen[pin],
                message=f"{rel}: HTML sink reading {expr[:60]!r} occurs {len(seen)} times but REVIEWED_HTML_SINKS reviewed {pin} "
                        "(lines " + ", ".join(map(str, seen)) + "): escape the new sink, or review it and raise the count",
                snippet=expr[:120]))
        elif 0 < len(seen) < pin:                         # none left (or no file): tests/test_security_audit_scope_w63.py pins the
            # real tree exactly, so synthetic audit fixtures that reuse a reviewed file name with no sinks in it stay clean
            out.append(Finding(
                check_id="static_v2_xss.reviewed_sink_stale", severity="CRITICAL", file=rel, line=seen[-1],
                message=f"{rel}: REVIEWED_HTML_SINKS pins {pin} HTML sinks reading {expr[:60]!r} but {len(seen)} remain: lower the "
                        "count (or drop the entry), or the slack would let new sinks in unreviewed",
                snippet=expr[:120]))
    return out


# --------------------------------------------------------------------------- check 4: unsafe python calls in served and live code
# W63 E3: the web app and desk, plus the live order path, the ops tools, the carry executor and the operator scripts.
UNSAFE_CALL_DIRS: Tuple[str, ...] = ("apex/app", "apex/desk", "apex/live", "apex/ops", "apex/carry_exec", "scripts")


def _call_is_shell_true(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    return False


def _yaml_has_safe_loader(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "Loader":
            loader_expr = ast.unparse(kw.value)
            if any(safe in loader_expr for safe in SAFE_YAML_LOADERS):
                return True
    if len(node.args) >= 2:
        loader_expr = ast.unparse(node.args[1])
        if any(safe in loader_expr for safe in SAFE_YAML_LOADERS):
            return True
    return False


def check_unsafe_python_calls(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    targets = _scan_files(root, UNSAFE_CALL_DIRS, {".py"})
    if not targets:
        return [_empty_scan("unsafe_python_calls", ", ".join(UNSAFE_CALL_DIRS))], 0

    for path in targets:
        rel = _rel_posix(path, root)
        src = _read_listed(path)
        if src is None:
            continue
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            findings.append(
                Finding(
                    check_id="unsafe_python_calls.syntax_error",
                    severity="CRITICAL",
                    file=rel,
                    line=exc.lineno or 1,
                    message=f"Could not parse Python module: {exc.msg}",
                )
            )
            continue

        # Track imported aliases so `from subprocess import run` or `from yaml import load` are caught too.
        subprocess_aliases: set[str] = set()
        yaml_load_aliases: set[str] = set()
        yaml_unsafe_aliases: set[str] = set()
        pickle_load_aliases: set[str] = set()
        os_exec_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module.split(".")[0]
                for alias in node.names:
                    local = alias.asname or alias.name
                    if mod == "subprocess" and alias.name in SUBPROCESS_FUNCS:
                        subprocess_aliases.add(local)
                    elif mod == "yaml" and alias.name == "load":
                        yaml_load_aliases.add(local)
                    elif mod == "yaml" and alias.name == "unsafe_load":
                        yaml_unsafe_aliases.add(local)
                    elif mod in {"pickle", "marshal"} and alias.name in {"load", "loads"}:
                        pickle_load_aliases.add(local)
                    elif mod == "os" and alias.name in {"system", "popen"}:
                        os_exec_aliases.add(local)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            lineno = getattr(node, "lineno", 1)
            snippet = ast.unparse(node)[:120]

            # Direct eval() / exec() or builtins.eval() / builtins.exec()
            if isinstance(fn, ast.Name) and fn.id in {"eval", "exec"}:
                findings.append(
                    Finding(
                        check_id=f"unsafe_python_calls.{fn.id}",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message=f"Unsafe builtin {fn.id}() call in runtime web/desk module",
                        snippet=snippet,
                    )
                )
            elif (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id in {"builtins", "__builtins__"}
                and fn.attr in {"eval", "exec"}
            ):
                findings.append(
                    Finding(
                        check_id=f"unsafe_python_calls.{fn.attr}",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message=f"Unsafe {fn.value.id}.{fn.attr}() call in runtime web/desk module",
                        snippet=snippet,
                    )
                )

            # yaml.load without SafeLoader / yaml.unsafe_load
            if (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "yaml"
                and fn.attr == "load"
            ) or (isinstance(fn, ast.Name) and fn.id in yaml_load_aliases):
                if not _yaml_has_safe_loader(node):
                    findings.append(
                        Finding(
                            check_id="unsafe_python_calls.yaml_load",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Unsafe yaml.load() without SafeLoader/CSafeLoader",
                            snippet=snippet,
                        )
                    )
            elif (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "yaml"
                and fn.attr == "unsafe_load"
            ) or (isinstance(fn, ast.Name) and fn.id in yaml_unsafe_aliases):
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.yaml_unsafe_load",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Unsafe yaml.unsafe_load() call",
                        snippet=snippet,
                    )
                )

            # subprocess(..., shell=True)
            is_subproc = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "subprocess"
                and fn.attr in SUBPROCESS_FUNCS
            ) or (isinstance(fn, ast.Name) and fn.id in subprocess_aliases)
            if is_subproc and _call_is_shell_true(node):
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.subprocess_shell_true",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Shell injection risk: subprocess invoked with shell=True",
                        snippet=snippet,
                    )
                )

            # os.system / os.popen
            is_os_exec = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "os"
                and fn.attr in {"system", "popen"}
            ) or (isinstance(fn, ast.Name) and fn.id in os_exec_aliases)
            if is_os_exec:
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.os_shell",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Shell injection risk: os.system()/os.popen() invoked",
                        snippet=snippet,
                    )
                )

            # pickle/marshal load in app or desk
            is_pickle = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id in {"pickle", "marshal"}
                and fn.attr in {"load", "loads"}
            ) or (isinstance(fn, ast.Name) and fn.id in pickle_load_aliases)
            if is_pickle:
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.pickle_deserialization",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Unsafe pickle/marshal deserialization in web/desk module",
                        snippet=snippet,
                    )
                )
    return findings, len(targets)


# --------------------------------------------------------------------------- check 5: server security headers & auth (AST)
def _static_str(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        l, r = _static_str(node.left), _static_str(node.right)
        return (l + r) if (l is not None and r is not None) else None
    return None


def _const_bool(node: ast.AST) -> Optional[bool]:
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _const_bool(node.operand)
        return None if inner is None else (not inner)
    if isinstance(node, ast.BoolOp):
        vals = [_const_bool(v) for v in node.values]
        if isinstance(node.op, ast.And) and False in vals:
            return False
        if isinstance(node.op, ast.Or) and True in vals:
            return True
    return None


def _local_ctx(test: ast.AST, fallback: str) -> Tuple[str, str]:
    neg = False
    while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        neg, test = not neg, test.operand
    fn = test.func if isinstance(test, ast.Call) else None
    if (isinstance(fn, ast.Attribute) and fn.attr == "_local") or (isinstance(fn, ast.Name) and fn.id == "_local"):
        return ("remote", "local") if neg else ("local", "remote")
    return fallback, fallback


def _resolve_str_branches(expr: ast.AST, env: Dict[str, List[Tuple[str, ast.AST]]], ctx: str = "any", seen: frozenset[str] = frozenset()) -> List[Tuple[str, str]]:
    if isinstance(expr, ast.Name) and expr.id in env and expr.id not in seen:
        return [x for b, rhs in env[expr.id] for x in _resolve_str_branches(rhs, env, b if b != "any" else ctx, seen | {expr.id})]
    if isinstance(expr, ast.IfExp):
        cb = _const_bool(expr.test)
        if cb is True:
            return _resolve_str_branches(expr.body, env, ctx, seen)
        if cb is False:
            return _resolve_str_branches(expr.orelse, env, ctx, seen)
        bc, ec = _local_ctx(expr.test, ctx)
        return _resolve_str_branches(expr.body, env, bc, seen) + _resolve_str_branches(expr.orelse, env, ec, seen)
    val = _static_str(expr)
    return [(ctx, val)] if val is not None else []


def _collect_server_header_ast(tree: ast.Module) -> Tuple[Dict[str, List[Tuple[int, str]]], List[Tuple[int, str, str]], bool]:
    hdrs: Dict[str, List[Tuple[int, str]]] = {}
    cookies: List[Tuple[int, str, str]] = []
    tracked = {"content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy"}
    cd_aliases = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "hmac" for a in n.names if a.name == "compare_digest"}
    mod_env: Dict[str, List[Tuple[str, ast.AST]]] = {}
    top_fns: Dict[str, ast.AST] = {}
    handler_methods: Dict[str, ast.AST] = {}
    for s in tree.body:
        if isinstance(s, ast.Assign) or (isinstance(s, ast.AnnAssign) and s.value is not None):
            for t in (s.targets if isinstance(s, ast.Assign) else [s.target]):
                if isinstance(t, ast.Name):
                    mod_env.setdefault(t.id, []).append(("any", s.value))
        elif isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_fns[s.name] = s
        elif isinstance(s, ast.ClassDef) and s.name == "Handler":
            for m in s.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    handler_methods[m.name] = m

    has_cd = False

    def _walk_fn(fn_node: ast.AST, is_handler: bool, collect_hdrs: bool, collect_cd: bool, queue: List[Tuple[bool, str]]) -> None:
        nonlocal has_cd

        def _scan_expr(node: ast.AST, env: Dict[str, List[Tuple[str, ast.AST]]], ctx: str) -> None:
            nonlocal has_cd
            if isinstance(node, ast.BoolOp):
                stop = False if isinstance(node.op, ast.And) else True
                for v in node.values:
                    _scan_expr(v, env, ctx)
                    if _const_bool(v) is stop:
                        break
                return
            if isinstance(node, ast.IfExp):
                cb = _const_bool(node.test)
                if cb is True:
                    _scan_expr(node.body, env, ctx)
                elif cb is False:
                    _scan_expr(node.orelse, env, ctx)
                else:
                    _scan_expr(node.test, env, ctx)
                    _scan_expr(node.body, env, ctx)
                    _scan_expr(node.orelse, env, ctx)
                return
            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                    if fn.value.id == "hmac" and fn.attr == "compare_digest" and collect_cd:
                        has_cd = True
                    elif is_handler and fn.value.id == "self" and fn.attr in handler_methods:
                        queue.append((True, fn.attr))
                elif isinstance(fn, ast.Name):
                    if fn.id in cd_aliases and collect_cd:
                        has_cd = True
                    if fn.id in top_fns:
                        queue.append((False, fn.id))
                if collect_hdrs and len(node.args) >= 2:
                    key = (_static_str(node.args[0]) or "").strip().lower()
                    ln = getattr(node, "lineno", 1)
                    if key == "set-cookie":
                        cookies.extend((ln, b, v) for b, v in _resolve_str_branches(node.args[1], env, ctx))
                    elif key in tracked:
                        hdrs.setdefault(key, []).extend((ln, v) for _, v in _resolve_str_branches(node.args[1], env, ctx))
            elif isinstance(node, ast.Dict) and collect_hdrs:
                ln = getattr(node, "lineno", 1)
                for k_node, v_node in zip(node.keys, node.values):
                    if k_node is None or v_node is None:
                        continue
                    key = (_static_str(k_node) or "").strip().lower()
                    if key == "set-cookie":
                        cookies.extend((ln, b, v) for b, v in _resolve_str_branches(v_node, env, ctx))
                    elif key in tracked:
                        hdrs.setdefault(key, []).extend((ln, v) for _, v in _resolve_str_branches(v_node, env, ctx))
            for ch in ast.iter_child_nodes(node):
                _scan_expr(ch, env, ctx)

        def _walk(stmts: Sequence[ast.stmt], env: Dict[str, List[Tuple[str, ast.AST]]], ctx: str = "any") -> None:
            for s in stmts:
                if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
                    continue
                if isinstance(s, ast.Assign) or (isinstance(s, ast.AnnAssign) and s.value is not None):
                    for t in (s.targets if isinstance(s, ast.Assign) else [s.target]):
                        if isinstance(t, ast.Name):
                            env.setdefault(t.id, []).append((ctx, s.value))
                    _scan_expr(s.value, env, ctx)
                elif isinstance(s, ast.If):
                    cb = _const_bool(s.test)
                    if cb is True:
                        _walk(s.body, env, ctx)
                    elif cb is False:
                        _walk(s.orelse, env, ctx)
                    else:
                        bc, ec = _local_ctx(s.test, ctx)
                        _scan_expr(s.test, env, ctx)
                        _walk(s.body, env, bc)
                        _walk(s.orelse, env, ec)
                elif isinstance(s, ast.While) and _const_bool(s.test) is False:
                    _walk(s.orelse, env, ctx)
                elif isinstance(s, (ast.Return, ast.Raise)):
                    for ch in ast.iter_child_nodes(s):
                        _scan_expr(ch, env, ctx)
                    break  # Statements after return/raise are unreachable dead code
                elif not isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    for ch in ast.iter_child_nodes(s):
                        if isinstance(ch, ast.stmt):
                            _walk([ch], env, ctx)
                        elif isinstance(ch, ast.ExceptHandler):
                            _walk(ch.body, env, ctx)
                        else:
                            _scan_expr(ch, env, ctx)

        _walk(getattr(fn_node, "body", ()), {k: list(v) for k, v in mod_env.items()}, "any")

    def _run_reach(roots: List[Tuple[bool, str]], collect_hdrs: bool, collect_cd: bool) -> None:
        seen: set[Tuple[bool, str]] = set()
        queue = list(roots)
        while queue:
            item = queue.pop()
            if item in seen:
                continue
            seen.add(item)
            is_h, name = item
            fn_node = handler_methods.get(name) if is_h else top_fns.get(name)
            if fn_node is not None:
                _walk_fn(fn_node, is_h, collect_hdrs, collect_cd, queue)

    if handler_methods:
        resp_roots = [(True, m) for m in ("_send", "_get", "_post", "do_GET", "do_POST", "do_HEAD") if m in handler_methods]
        auth_roots = [(True, m) for m in ("_get", "_post", "do_GET", "do_POST", "_ok", "_same_session") if m in handler_methods]
        _run_reach(resp_roots, collect_hdrs=True, collect_cd=False)
        _run_reach(auth_roots, collect_hdrs=False, collect_cd=True)
    else:
        pub_roots = [(False, n) for n in top_fns if not n.startswith("_")]
        _run_reach(pub_roots, collect_hdrs=True, collect_cd=True)
    return hdrs, cookies, has_cd


def check_server_security_headers(root: Path) -> Tuple[List[Finding], int]:
    server_path = root / "apex" / "app" / "server.py"
    if not server_path.is_file():
        return [Finding("server_security_headers.missing_file", "CRITICAL", "apex/app/server.py", 1, "apex/app/server.py not found")], 0
    rel = _rel_posix(server_path, root)
    try:
        tree = ast.parse(_read_text_safe(server_path), filename=rel)
    except SyntaxError as exc:
        return [Finding("server_security_headers.syntax_error", "CRITICAL", rel, exc.lineno or 1, f"Could not parse apex/app/server.py: {exc.msg}")], 1

    findings: List[Finding] = []
    add = lambda cid, msg, ln=1, sn="": findings.append(Finding(f"server_security_headers.{cid}", "CRITICAL", rel, ln, msg, sn))
    hdrs, cookies, has_cd = _collect_server_header_ast(tree)
    csp_vals = hdrs.get("content-security-policy", [])
    if not any(v.strip() for _, v in csp_vals):
        add("content_security_policy", "Missing executable Content-Security-Policy header in apex/app/server.py")
    for ln, csp in csp_vals:
        if "unsafe-eval" in csp:
            add("csp_unsafe_eval", "CSP permits 'unsafe-eval'", ln, csp[:120])
        if re.search(r"script-src[^;]*unsafe-inline", csp, re.IGNORECASE):
            add("csp_script_unsafe_inline", "CSP script-src permits 'unsafe-inline'", ln, csp[:120])
    for cid, key, pred, msg in (
        ("x_frame_options", "x-frame-options", lambda v: v.strip().upper() in {"DENY", "SAMEORIGIN"}, "Missing executable X-Frame-Options (DENY/SAMEORIGIN) header in apex/app/server.py"),
        ("x_content_type_options", "x-content-type-options", lambda v: "nosniff" in v.lower(), "Missing executable X-Content-Type-Options: nosniff header in apex/app/server.py"),
        ("referrer_policy", "referrer-policy", lambda v: bool(v.strip()), "Missing executable Referrer-Policy header in apex/app/server.py"),
    ):
        if not any(pred(v) for _, v in hdrs.get(key, [])):
            add(cid, msg)
    for cid, pat, msg in (
        ("httponly", _COOKIE_HTTPONLY_RE, "Missing executable HttpOnly attribute on Set-Cookie in apex/app/server.py"),
        ("samesite", _COOKIE_SAMESITE_RE, "Missing executable SameSite=Strict/Lax attribute on Set-Cookie in apex/app/server.py"),
    ):
        if not cookies or not all(pat.search(v) for _, _, v in cookies):
            add(cid, msg)
    non_local = [v for _, kind, v in cookies if kind != "local"]
    if not cookies or not any(_COOKIE_SECURE_RE.search(v) for _, _, v in cookies) or not all(_COOKIE_SECURE_RE.search(v) for v in non_local):
        add("secure", "Missing executable Secure attribute on remote/HTTPS Set-Cookie in apex/app/server.py")
    if not has_cd:
        add("hmac_compare_digest", "Missing executable hmac.compare_digest() call in apex/app/server.py")
    return findings, 1


# --------------------------------------------------------------------------- check 6: viewer isolation invariants
_POST_MUTATION_FUNCS = frozenset({"execute", "update_pod_control", "write_text", "write_bytes", "unlink", "shutdown"})


def _has_owner_neq_403(if_node: ast.If, *, require_owner_only: bool = False) -> bool:
    if _const_bool(if_node.test) is False:
        return False
    has_neq = any(isinstance(n, ast.Compare) and any(isinstance(op, ast.NotEq) for op in n.ops) and any(isinstance(c, ast.Constant) and c.value == "owner" for c in (n.left, *n.comparators)) for n in ast.walk(if_node.test))
    has_403 = any(isinstance(s, ast.Return) and any(isinstance(c, ast.Constant) and c.value == 403 for c in ast.walk(s)) for s in if_node.body)
    if not (has_neq and has_403):
        return False
    return (not require_owner_only) or any(isinstance(n, ast.Compare) and any(isinstance(op, ast.In) for op in n.ops) and any(isinstance(c, ast.Name) and c.id == "OWNER_ONLY" for c in n.comparators) for n in ast.walk(if_node.test))


def _has_top_level_post_owner_guard(post_fn: ast.FunctionDef) -> bool:
    """Require a top-level `if <role> != 'owner': return ... 403` before route dispatch or state mutation."""
    for stmt in post_fn.body:
        if isinstance(stmt, ast.If) and _has_owner_neq_403(stmt):
            return True
        if _api_literals(stmt):
            return False
        for n in ast.walk(stmt):
            if isinstance(n, ast.Call):
                fn = n.func
                attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                if attr in _POST_MUTATION_FUNCS:
                    return False
    return False


def _api_literals(node: ast.AST, default_ln: int = 1) -> List[Tuple[int, str]]:
    return [(getattr(c, "lineno", default_ln), c.value) for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str) and c.value.startswith("/api/") and c.value != "/api/"]


def check_viewer_isolation(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    files_checked = 0

    server_path = root / "apex" / "app" / "server.py"
    if server_path.is_file():
        files_checked += 1
        rel = _rel_posix(server_path, root)
        src = _read_text_safe(server_path)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            tree = None

        has_for_viewer_def = False
        has_for_viewer_call = False
        owner_only_values: Optional[List[str]] = None
        discovered_routes: List[Tuple[int, str]] = []
        get_fn: Optional[ast.FunctionDef] = None
        post_fn: Optional[ast.FunctionDef] = None

        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    if node.name == "for_viewer":
                        has_for_viewer_def = True
                    elif node.name == "routes":
                        for sub in ast.walk(node):
                            if isinstance(sub, ast.Dict):
                                for k in sub.keys:
                                    if k is not None:
                                        discovered_routes.extend(_api_literals(k, getattr(sub, "lineno", 1)))
                    elif node.name == "_get":
                        get_fn = node
                    elif node.name == "_post":
                        post_fn = node
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "for_viewer":
                        has_for_viewer_call = True
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "OWNER_ONLY":
                            if isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
                                owner_only_values = [
                                    elt.value
                                    for elt in node.value.elts
                                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                ]
                            elif isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id in {"frozenset", "set", "tuple"}:
                                if node.value.args and isinstance(node.value.args[0], (ast.Tuple, ast.List, ast.Set)):
                                    owner_only_values = [
                                        elt.value
                                        for elt in node.value.args[0].elts
                                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                    ]

            if get_fn is not None:
                if not any(isinstance(n, ast.If) and _has_owner_neq_403(n, require_owner_only=True) for n in ast.walk(get_fn)):
                    findings.append(Finding("viewer_isolation.owner_only_enforcement", "CRITICAL", rel, get_fn.lineno, "Handler._get() must enforce OWNER_ONLY with HTTP 403 for non-owners"))
                for sub in ast.walk(get_fn):
                    if isinstance(sub, ast.If):
                        pre_ret = []
                        for st in sub.body:
                            if isinstance(st, ast.Return):
                                break
                            pre_ret.append(st)
                        if not any(isinstance(st, ast.If) and _has_owner_neq_403(st) for st in pre_ret):
                            discovered_routes.extend(_api_literals(sub.test, sub.lineno))
            if post_fn is not None and not _has_top_level_post_owner_guard(post_fn):
                findings.append(Finding("viewer_isolation.post_owner_only", "CRITICAL", rel, post_fn.lineno, "Handler._post() must enforce top-level non-owner HTTP 403 guard before dispatch/mutation"))

        if not has_for_viewer_def or not has_for_viewer_call:
            findings.append(
                Finding(
                    check_id="viewer_isolation.for_viewer",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message="Viewer redaction invariant broken: for_viewer() must be defined and invoked in apex/app/server.py",
                )
            )
        if not owner_only_values or "/api/log" not in owner_only_values or "/api/audit" not in owner_only_values:
            findings.append(
                Finding(
                    check_id="viewer_isolation.owner_only",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message="Viewer isolation invariant broken: OWNER_ONLY must block /api/log and /api/audit in apex/app/server.py",
                )
            )

        classified, seen_unclassified = set(owner_only_values or ()) | VIEWER_SAFE_API_ROUTES, set()
        for lineno, route in discovered_routes:
            if route not in classified and route not in seen_unclassified:
                seen_unclassified.add(route)
                findings.append(Finding("viewer_isolation.unclassified_route", "CRITICAL", rel, lineno, f"Unclassified API route '{route}' is neither in OWNER_ONLY nor VIEWER_SAFE_API_ROUTES", route))
    else:
        findings.append(
            Finding(
                check_id="viewer_isolation.missing_server",
                severity="CRITICAL",
                file="apex/app/server.py",
                line=1,
                message="apex/app/server.py not found",
            )
        )

    licensing_path = root / "apex" / "app" / "licensing.py"
    if licensing_path.is_file():
        files_checked += 1
        rel = _rel_posix(licensing_path, root)
        src = _read_text_safe(licensing_path)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            tree = None

        has_resolve_ws = False
        has_hard_lock_false = False
        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "resolve_workspace":
                    has_resolve_ws = True
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Assign):
                            for target in sub.targets:
                                if (
                                    isinstance(target, ast.Name)
                                    and target.id == "can_control"
                                    and isinstance(sub.value, ast.Constant)
                                    and sub.value.value is False
                                ):
                                    has_hard_lock_false = True
                        elif isinstance(sub, ast.Dict):
                            for k, v in zip(sub.keys, sub.values):
                                if (
                                    isinstance(k, ast.Constant)
                                    and k.value == "can_control"
                                    and isinstance(v, ast.Constant)
                                    and v.value is False
                                ):
                                    has_hard_lock_false = True

        if not has_resolve_ws or not has_hard_lock_false:
            findings.append(
                Finding(
                    check_id="viewer_isolation.licensing_can_control_false",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message="Licensing viewer isolation broken: resolve_workspace() must enforce can_control=False hard lock",
                )
            )
    else:
        findings.append(
            Finding(
                check_id="viewer_isolation.missing_licensing",
                severity="CRITICAL",
                file="apex/app/licensing.py",
                line=1,
                message="apex/app/licensing.py not found",
            )
        )

    return findings, files_checked


# --------------------------------------------------------------------------- check 7: pure strategy modules
def check_strategy_purity(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    files = _scan_files(root, ("apex/strategies",), {".py"})
    if not files:
        return [_empty_scan("strategy_purity", "apex/strategies/")], 0

    for path in files:
        rel = _rel_posix(path, root)
        src = _read_listed(path)
        if src is None:
            continue
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            findings.append(
                Finding(
                    check_id="strategy_purity.syntax_error",
                    severity="CRITICAL",
                    file=rel,
                    line=exc.lineno or 1,
                    message=f"Could not parse strategy module: {exc.msg}",
                )
            )
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in STRATEGY_FORBIDDEN_MODULES or any(
                        alias.name == pref or alias.name.startswith(pref + ".")
                        for pref in STRATEGY_FORBIDDEN_PREFIXES
                    ):
                        findings.append(
                            Finding(
                                check_id="strategy_purity.forbidden_import",
                                severity="CRITICAL",
                                file=rel,
                                line=node.lineno,
                                message=f"Pure strategy module imports forbidden wallet/signing/live module '{alias.name}'",
                                snippet=f"import {alias.name}",
                            )
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in STRATEGY_FORBIDDEN_MODULES or any(
                    node.module == pref or node.module.startswith(pref + ".")
                    for pref in STRATEGY_FORBIDDEN_PREFIXES
                ):
                    findings.append(
                        Finding(
                            check_id="strategy_purity.forbidden_import",
                            severity="CRITICAL",
                            file=rel,
                            line=node.lineno,
                            message=f"Pure strategy module imports from forbidden wallet/signing/live module '{node.module}'",
                            snippet=f"from {node.module} import ...",
                        )
                    )

        for lineno, line in enumerate(src.splitlines(), 1):
            if STRATEGY_KEY_REF_RE.search(line):
                findings.append(
                    Finding(
                        check_id="strategy_purity.key_reference",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Pure strategy module references private-key or signing primitive",
                        snippet=line.strip()[:120],
                    )
                )

    return findings, len(files)


# --------------------------------------------------------------------------- orchestrator & CLI
def run_audit(root: Path = Path(".")) -> Dict[str, object]:
    """Run all offline static security invariant checks against ``root``."""
    root_path = Path(root).resolve()
    suite = (
        ("hardcoded_secrets", check_hardcoded_secrets),
        ("static_v2_external_urls", check_static_v2_external_urls),
        ("static_v2_xss", check_static_v2_xss),
        ("unsafe_python_calls", check_unsafe_python_calls),
        ("server_security_headers", check_server_security_headers),
        ("viewer_isolation", check_viewer_isolation),
        ("strategy_purity", check_strategy_purity),
    )

    all_findings: List[Finding] = []
    checks_summary: Dict[str, Dict[str, object]] = {}
    token = _FILE_LIST_CACHE.set({})
    try:
        for name, fn in suite:
            found, scanned = fn(root_path)
            all_findings.extend(found)
            checks_summary[name] = {
                "passed": len(found) == 0,
                "files_scanned": scanned,
                "violations": len(found),
            }
        file_source = _repo_file_list(root_path)[1]
    finally:
        _FILE_LIST_CACHE.reset(token)

    counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for f in all_findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1

    critical = [f.to_dict() for f in all_findings if f.severity == "CRITICAL"]
    return {
        "ok": len(critical) == 0,
        "root": root_path.as_posix(),
        "file_source": file_source,
        "counts": counts,
        "checks": checks_summary,
        "critical_violations": critical,
        "findings": [f.to_dict() for f in all_findings],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.security_audit",
        description="Run APEX offline static cybersecurity invariant checks.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory to audit.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report to stdout.")
    args = parser.parse_args(argv)

    report = run_audit(args.root)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(f"APEX Static Security Audit: {status} (root={report['root']})")
        print(f"  file set: {report['file_source']}")
        for name, info in report["checks"].items():
            mark = "PASS" if info["passed"] else "FAIL"
            print(f"  [{mark}] {name}: scanned={info['files_scanned']} violations={info['violations']}")
        for f in report["findings"]:
            print(f"  - [{f['severity']}] {f['check_id']} {f['file']}:{f['line']} -> {f['message']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
