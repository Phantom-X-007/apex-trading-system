"""W66 (R-030 + #630 review + #662 review): the security audit's file set, empty-scan failures, signer-file and key-name rules,
snippet redaction, the no-git walk, env templates, and HTML-sink parsing.

Fail on the old audit: a key in apex/data/x.py was never scanned (any folder named data/state/tests was dropped at any depth);
a required file set that scanned 0 files passed; `{ el.innerHTML = d.evil; }` and a `*`-leading live line hid a sink. Fail on
#662 as first pushed: `{"private_key": "0x<64hex>"}` in configs/hl.json, `privateKey:` in YAML/JSON and `pk = "0x.."` in
research/ passed; older rules put the full key in the snippet; the no-git walk read nested worktrees; *.env.example was skipped.
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import security_audit as sa
from tests.test_cybersecurity_audit import REPO_ROOT, _make_clean_repo

HEX = "ab" * 32            # synthetic, not a real key
SIGNER_LINE = "const w = signTransaction;\n"   # names a signer, so the file is a signer file
_ALNUM = "abcdefghijkmnopqrstuvwyzABCDEFGHJKLMNPQRSTUVWYZ0123456789"   # no x/X: random values never read as XXXX placeholders
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWYZabcdefghijkmnopqrstuvwyz"


def _rand(alphabet: str, n: int) -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


@functools.lru_cache(maxsize=1)
def _real_tree_report() -> dict:
    """One real-tree audit shared by the tests below (each full run walks every git file; the tree does not change mid-run)."""
    return sa.run_audit(REPO_ROOT)


def _ids(report: dict) -> list:
    return [f["check_id"] for f in report["findings"]]


def _put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- file set: by path from the root, never by bare name
@pytest.mark.parametrize("rel", ["apex/data/x.py", "apex/state/x.py", "apex/tests/x.py", "scripts/logs/x.py", "deploy/build/x.py"])
def test_key_in_a_nested_data_state_or_tests_folder_is_caught(tmp_path: Path, rel: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, rel, f'PRIVATE_KEY = "{HEX}"\n')
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert ("hardcoded_secrets.bare_hex64_key", rel) in {(f["check_id"], f["file"]) for f in report["findings"]}


@pytest.mark.parametrize("rel", ["tests/fixture.py", "state/app/x.py", "data/raw/x.py", "mev_bot/test/x.mjs", "sol_jito_bot/out/x.json"])
def test_root_anchored_exclusions_still_hold(tmp_path: Path, rel: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, rel, f'PRIVATE_KEY = "{HEX}"\n')
    report = sa.run_audit(tmp_path)
    assert report["ok"] is True, report["findings"]
    assert report["file_source"].startswith("directory walk")       # tmp_path is no git work tree: the report says so


def test_every_exclusion_is_root_anchored_and_has_a_reason() -> None:
    assert not hasattr(sa, "EXCLUDED_DIR_NAMES")
    for prefix, reason in sa.SCAN_EXCLUDED_PATHS:
        assert prefix.endswith("/") and not prefix.startswith("/") and len(reason.strip()) >= 10, prefix
    assert not sa.is_excluded_path(Path("apex/data/fees.py"))
    assert sa.is_excluded_path(Path("data/fees.py")) and sa.is_excluded_path(Path("tests/test_x.py"))


def test_git_mode_scans_tracked_and_untracked_files_and_not_ignored_ones(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    _make_clean_repo(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _put(tmp_path, ".gitignore", "ignored/\n")
    _put(tmp_path, "ignored/leak.py", f'PRIVATE_KEY = "{HEX}"\n')
    report = sa.run_audit(tmp_path)
    assert report["file_source"] == "git ls-files" and report["ok"] is True, report["findings"]
    _put(tmp_path, "apex/data/fees.py", f'PRIVATE_KEY = "{HEX}"\n')
    _put(tmp_path, "configs/venue.yaml", "-----BEGIN " + "EC PRIVATE KEY-----\n")
    got = {(f["check_id"], f["file"]) for f in sa.run_audit(tmp_path)["findings"]}
    assert ("hardcoded_secrets.bare_hex64_key", "apex/data/fees.py") in got
    assert ("hardcoded_secrets.pem_private_key", "configs/venue.yaml") in got
    assert not any(f.startswith("ignored/") for _, f in got)


# --------------------------------------------------------------------------- an empty required scan is a failure
@pytest.mark.parametrize(("check", "remove"), [
    ("strategy_purity", "apex/strategies"),
    ("static_v2_external_urls", "apex/app/static/v2"),
    ("unsafe_python_calls", None),
])
def test_a_required_file_set_that_scans_zero_files_fails(tmp_path: Path, check: str, remove: str | None) -> None:
    _make_clean_repo(tmp_path)
    if remove:
        shutil.rmtree(tmp_path / remove)
    else:
        for rel in ("apex/app/server.py", "apex/app/licensing.py", "apex/desk/venue_spine.py"):
            (tmp_path / rel).unlink()
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False and report["checks"][check]["passed"] is False
    assert report["checks"][check]["files_scanned"] == 0
    assert f"{check}.empty_scan" in _ids(report)


def test_empty_secrets_and_static_sets_fail(tmp_path: Path) -> None:
    findings, scanned = sa.check_hardcoded_secrets(tmp_path)
    assert scanned == 0 and [f.check_id for f in findings] == ["hardcoded_secrets.empty_scan"]
    findings, scanned = sa.check_static_v2_xss(tmp_path)
    assert scanned == 0 and [f.check_id for f in findings] == ["static_v2_xss.empty_scan"]


# --------------------------------------------------------------------------- signer-file key rules (R-030 as corrected)
def test_raw_hex_flagged_only_in_signer_files(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "docs/hashes.md", f"snapshot `{HEX}` and `0x{HEX}`\n")     # a hash in a doc: not a key
    assert sa.run_audit(tmp_path)["ok"] is True
    _put(tmp_path, "configs/signer.mjs", SIGNER_LINE + f'const k = "{HEX}";\n')
    hits = [f for f in sa.run_audit(tmp_path)["findings"] if f["file"] == "configs/signer.mjs"]
    assert [(f["check_id"], f["line"]) for f in hits] == [("hardcoded_secrets.signer_file_hex64", 2)]
    assert HEX not in hits[0]["snippet"] and "<redacted>" in hits[0]["snippet"]


def test_shape_rules_outside_source_dirs_run_in_signer_files_only(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "configs/topics.json", f'{{"topic": "0x{HEX}"}}\n')
    assert sa.run_audit(tmp_path)["ok"] is True
    _put(tmp_path, "configs/topics.json", 'from eth_account import Account\n' + f'K = "0x{HEX}"\n')
    assert "hardcoded_secrets.hex64_key" in _ids(sa.run_audit(tmp_path))


def test_mnemonic_in_a_signer_file_is_caught_and_redacted(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    words = " ".join(["abandon"] * 11 + ["about"])
    _put(tmp_path, "rust/wallet.rs", "let a = from_mnemonic(p);\n" + f'let p = "{words}";\n')
    hits = [f for f in sa.run_audit(tmp_path)["findings"] if f["check_id"] == "hardcoded_secrets.mnemonic_phrase"]
    assert len(hits) == 1 and hits[0]["file"] == "rust/wallet.rs" and words not in hits[0]["snippet"]
    _put(tmp_path, "rust/notes.rs", f'let p = "{words}";\n')                  # no signer in the file: not flagged
    assert [f["file"] for f in sa.run_audit(tmp_path)["findings"]] == ["rust/wallet.rs"]


def test_pem_private_key_header_is_caught_anywhere(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "docs/setup.md", "-----BEGIN " + "OPENSSH PRIVATE KEY-----\n")
    assert ("hardcoded_secrets.pem_private_key", "docs/setup.md") in {(f["check_id"], f["file"]) for f in sa.run_audit(tmp_path)["findings"]}


def test_reviewed_signer_hex_pins_are_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "configs/pins.mjs", SIGNER_LINE + f'const A = "{HEX}"; // sha256 pin\n')
    monkeypatch.setitem(sa.REVIEWED_SIGNER_FILE_HEX64, "configs/pins.mjs", (1, "sha256 pin of a public fixture file"))
    assert sa.run_audit(tmp_path)["ok"] is True
    _put(tmp_path, "configs/pins.mjs", SIGNER_LINE + f'const A = "{HEX}";\nconst B = "{"cd" * 32}";\n')
    assert "hardcoded_secrets.signer_file_hex64_count" in _ids(sa.run_audit(tmp_path))
    monkeypatch.setitem(sa.REVIEWED_SIGNER_FILE_HEX64, "configs/pins.mjs", (2, " "))          # blank reason: not a review
    assert _ids(sa.run_audit(tmp_path)).count("hardcoded_secrets.signer_file_hex64") == 2


def test_every_reviewed_hex_pin_matches_the_real_tree() -> None:
    for rel, (count, reason) in sa.REVIEWED_SIGNER_FILE_HEX64.items():
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert sa.SIGNER_FILE_RE.search(text) and len(reason.strip()) >= 40, rel
        pat = sa.SIGNER_FILE_PATTERNS[0][1]
        assert sum(1 for ln in text.splitlines() if pat.search(ln)) == count, rel


# --------------------------------------------------------------------------- #662 review P1: a file that names a key
_K = hashlib.sha256(b"apex-w66-synthetic-key-fixture").hexdigest()   # synthetic 64-hex, STABLE across processes (pytest-xdist workers must collect identical test ids; a per-process random key broke -n >1)


def _stable_ids(cases: list[tuple]) -> list[str]:
    """Test ids that never contain _K: each pytest-xdist worker imports this module and draws its own _K, and xdist
    aborts the whole run ("Different tests were collected between gw0 and gw1") if the ids differ between workers."""
    return [f"{i}-{c[0]}" + (f"-{c[2]}" if len(c) > 2 else "") for i, c in enumerate(cases)]


_KEY_IN_KEY_FILE_CASES = [
    ("configs/hl.json", f'{{"private_key": "0x{_K}"}}\n', "hex64_key"),
    ("configs/keys.py", f'KEY = "0x{_K}"\n', "hex64_key"),                       # the file name names the key
    ("configs/wallet.yaml", f'privateKey: "0x{_K}"\n', "hex64_key"),
    ("configs/wallet.yaml", f'privateKey: "0x{_K}"\n', "env_secret_literal"),
    ("deploy/fleet.json", f'{{"privateKey": "{_K}"}}\n', "bare_hex64_key"),
    ("configs/app.toml", f'private_key = "{_K}"\n', "bare_hex64_key"),
    ("configs/app.ini", f"secret_key = {_K}\n", "bare_hex64_key"),
    ("configs/app.ini", f"Secret-Key: {_K}\n", "bare_hex64_key"),
    ("research/k.py", f'pk = "0x{_K}"\n', "hex64_key"),
    ("docs/restore.md", f"seed phrase backup for 0x{_K}\n", "hex64_key"),
    ("docs/ops.md", f"the mnemonic wallet: `0x{_K}`\n", "hex64_key"),
]


@pytest.mark.parametrize(("rel", "text", "rule"), _KEY_IN_KEY_FILE_CASES, ids=_stable_ids(_KEY_IN_KEY_FILE_CASES))
def test_a_key_in_a_file_that_names_a_key_is_caught_and_redacted(tmp_path: Path, rel: str, text: str, rule: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, rel, text)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert (f"hardcoded_secrets.{rule}", rel) in {(f["check_id"], f["file"]) for f in report["findings"]}
    assert all(_K not in f["snippet"] for f in report["findings"])


_NO_VALUE_CASES = [
    ("configs/topics.json", f'{{"topic": "0x{_K}"}}\n'),                       # a hash in a file naming no key
    ("docs/hashes.md", f"snapshot_sha256 `0x{_K}` keyboard monkey keystone\n"),
    ("configs/app.yaml", 'privateKeyPath: "/etc/apex/key.json"\nprivate_key: "${APEX_PRIVATE_KEY}"\n'),
]


@pytest.mark.parametrize(("rel", "text"), _NO_VALUE_CASES, ids=_stable_ids(_NO_VALUE_CASES))
def test_hashes_and_key_references_without_a_value_pass(tmp_path: Path, rel: str, text: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, rel, text)
    assert sa.run_audit(tmp_path)["ok"] is True


def test_key_name_terms_add_no_finding_on_the_real_tree() -> None:
    """Pins the measurement behind KEY_NAME_RE / KEY_FILE_NAME_RE: they gate only the shape rules, which add 0 findings here."""
    assert _real_tree_report()["checks"]["hardcoded_secrets"]["violations"] == 0
    assert sa.KEY_NAME_RE.search("privateKey") and sa.KEY_NAME_RE.search("SECRET-KEY") and sa.KEY_NAME_RE.search("pk = 1")
    assert not sa.KEY_NAME_RE.search("pkg keystone secrets_dir")


# --------------------------------------------------------------------------- #662 review P2-1: every snippet is redacted
def _leak_lines() -> tuple[list[str], list[str]]:
    vals = {
        "hex": "0x" + secrets.token_hex(32), "lit": _rand(_ALNUM, 24), "unq": _rand(_ALNUM, 30), "bare": secrets.token_hex(32),
        "b58": _rand(_B58, 88), "sui": "suiprivkey1" + _rand("abcdefghijkmnopqrstuvwyz0123456789", 56),
        "tg": f"{secrets.randbelow(10**9) + 10**8}:AA" + _rand(_ALNUM, 32), "bearer": _rand(_ALNUM, 28),
        "sk": "sk-ant-" + _rand(_ALNUM, 30), "ghp": "ghp_" + _rand(_ALNUM, 36), "akia": "AKIA" + _rand("ABCDEFGHJKLMNPQRSTUVWYZ0123456789", 16),
        "rpc": _rand(_ALNUM, 24),
    }
    arr = [secrets.randbelow(256) for _ in range(64)]
    lines = [
        f'const a = "{vals["hex"]}";', f'PRIVATE_KEY = "{vals["lit"]}"', f'export APEX_SOL_PRIVATE_KEY={vals["unq"]}',
        f'SECRET_KEY = {vals["bare"]}', f'secretKey: "{vals["b58"]}"', f'const s = "{vals["sui"]}";', f'tok = "{vals["tg"]}"',
        f'h = "Bearer {vals["bearer"]}"', f'k = "{vals["sk"]}"', f'g = "{vals["ghp"]}"', f'aws = "{vals["akia"]}"',
        f'u = "https://x.quiknode.pro/{vals["rpc"]}/"', "kp = [" + ", ".join(map(str, arr)) + "]",
    ]
    return lines, list(vals.values()) + [", ".join(map(str, arr[:8]))]


def test_no_snippet_carries_a_matched_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _make_clean_repo(tmp_path)
    lines, values = _leak_lines()
    _put(tmp_path, "apex/leaks.py", "\n".join(lines) + "\n")
    _put(tmp_path, "configs/signer.mjs", SIGNER_LINE + "\n".join(lines) + "\n")
    report = sa.run_audit(tmp_path)
    hits = [f for f in report["findings"] if f["check_id"].startswith("hardcoded_secrets.")]
    rules = {f["check_id"].split(".", 1)[1] for f in hits}
    assert {r for r, _, _ in sa.SECRET_PATTERNS} - {"pem_private_key"} <= rules | {"sol_base58_private_key"}, rules
    assert "sol_keypair_array" in rules
    assert all("<redacted>" in f["snippet"] for f in hits)
    for v in values:
        assert not any(v in f["snippet"] for f in report["findings"]), v
    assert any(f["snippet"] == 'PRIVATE_KEY = "<redacted>"' for f in hits)      # the key name stays readable
    assert sa.main(["--root", str(tmp_path), "--json"]) == 1
    out = capsys.readouterr().out
    assert json.loads(out)["ok"] is False and not any(v in out for v in values)


def test_fast_line_selection_finds_exactly_what_a_full_line_scan_finds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The needle / twin line selection is speed only: every rule on every line must give the same findings."""
    _make_clean_repo(tmp_path)
    lines, _ = _leak_lines()
    body = "\n".join(lines) + "\n"
    uni = "é😀İ ─── ünïcödé │ "                                  # non-ASCII before a key: offsets must still line up
    _put(tmp_path, "apex/leaks.py", body)
    _put(tmp_path, "configs/signer.mjs", SIGNER_LINE + body + f'const h = "{secrets.token_hex(32)}";\n')
    _put(tmp_path, "docs/notes.md", "".join(uni + ln + "\n" for ln in lines) + f"{uni}privateKey: {secrets.token_hex(32)}\n")
    (tmp_path / "configs/crlf.yaml").write_bytes(("\r\n".join(lines) + "\r\nsecret_key = " + secrets.token_hex(32)).encode("utf-8"))
    _put(tmp_path, "rust/wallet.rs", "let a = from_mnemonic(p);\n" + 'let p = "' + " ".join(["zoo"] * 12) + '";\n')
    fast = sa.check_hardcoded_secrets(tmp_path)
    monkeypatch.setattr(sa, "_RULE_NEEDLES", {})
    monkeypatch.setattr(sa, "_RULE_SUBSTRING_RE", {})
    monkeypatch.setattr(sa, "_FILE_PREFILTER", {r: re.compile(r"[\s\S]") for r, _, _ in sa.SECRET_PATTERNS + sa.SIGNER_FILE_PATTERNS})
    monkeypatch.setattr(sa, "_SOL_KEYPAIR_PREFILTER", re.compile(""))
    monkeypatch.setattr(sa, "_candidate_lines", lambda lines, spans: list(range(len(lines))))
    full = sa.check_hardcoded_secrets(tmp_path)
    assert fast == full and len(fast[0]) > 30
    assert {f.file for f in fast[0]} == {"apex/leaks.py", "configs/signer.mjs", "docs/notes.md", "configs/crlf.yaml", "rust/wallet.rs"}


# --------------------------------------------------------------------------- #662 review P2-2: the no-git walk
@pytest.mark.parametrize("rel", [
    ".claude/worktrees/agent-1/apex/leak.py", "nested_checkout/apex/leak.py", "node_modules/pkg/leak.py",
    "target/debug/leak.py", ".venv/lib/leak.py", ".cache/leak.py",
])
def test_walk_skips_nested_checkouts_dot_folders_and_build_dirs(tmp_path: Path, rel: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "nested_checkout/.git", "gitdir: C:/elsewhere/.git/worktrees/x\n")      # a worktree's .git is a file
    (tmp_path / ".claude/worktrees/agent-1/.git").mkdir(parents=True)
    _put(tmp_path, rel, f'PRIVATE_KEY = "{secrets.token_hex(32)}"\n')
    report = sa.run_audit(tmp_path)
    assert report["file_source"].startswith("directory walk") and report["ok"] is True, report["findings"]
    _put(tmp_path, "extra/apex/leak.py", f'PRIVATE_KEY = "{secrets.token_hex(32)}"\n')    # same file, ordinary folder: caught
    assert {f["file"] for f in sa.run_audit(tmp_path)["findings"]} == {"extra/apex/leak.py"}


# --------------------------------------------------------------------------- #662 review P2-4: checked-in env templates
@pytest.mark.parametrize("rel", ["deploy/.env.example", "deploy/env_templates/eu.env.example", "mev_bot/env.sample",
                                 "configs/hl.env.template", "deploy/host-id.conf.example"])
def test_env_templates_are_scanned(tmp_path: Path, rel: str) -> None:
    assert not sa.is_excluded_path(Path(rel))
    _make_clean_repo(tmp_path)
    _put(tmp_path, rel, "APEX_SOL_PRIVATE_KEY=YOUR_KEY_HERE\nHL_MAINNET_AGENT_KEY=0xYOUR_API_WALLET_PRIVATE_KEY\nAPEX_TOKEN=\n")
    assert sa.run_audit(tmp_path)["ok"] is True                                  # placeholders pass
    _put(tmp_path, rel, f"HL_MAINNET_AGENT_KEY=0x{secrets.token_hex(32)}\n")
    assert rel in {f["file"] for f in sa.run_audit(tmp_path)["findings"]}


@pytest.mark.parametrize("rel", [".env", "deploy/.env", ".env.local", "state/mainnet/mainnet.env", "deploy/prod.env", "x.env.bak"])
def test_real_env_files_stay_unread(tmp_path: Path, rel: str) -> None:
    assert sa.is_excluded_path(Path(rel))
    _make_clean_repo(tmp_path)
    _put(tmp_path, rel, f"HL_MAINNET_AGENT_KEY=0x{secrets.token_hex(32)}\n")
    assert sa.run_audit(tmp_path)["ok"] is True


def test_real_tree_env_templates_are_in_the_scan_set() -> None:
    scanned = {sa._rel_posix(p, REPO_ROOT) for p in sa._scan_files(REPO_ROOT, ("deploy",), sa.SECRET_SCAN_SUFFIXES)}
    assert {"deploy/.env.example", "deploy/env_templates/stage1_7_eu.env.example"} <= scanned


# --------------------------------------------------------------------------- #662 review P3: one file listing per run
def test_the_repo_is_listed_once_per_audit_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_repo(tmp_path)
    calls: list[Path] = []
    real = sa._list_repo_files
    monkeypatch.setattr(sa, "_list_repo_files", lambda root: (calls.append(root), real(root))[1])
    sa.run_audit(tmp_path)
    assert len(calls) == 1
    sa._repo_file_list(tmp_path)
    sa._repo_file_list(tmp_path)                       # outside a run nothing is cached, so a direct call sees a fresh tree
    assert len(calls) == 3


# --------------------------------------------------------------------------- HTML sinks (#630 review P2)
@pytest.mark.parametrize("src", [
    "function f(d) { el.innerHTML = d.evil; }\n",
    "items.forEach((x) => { el.innerHTML = x.html; });\n",
    "const g = (d) => { el.outerHTML = d.evil }\n",
    "let a = 1\n  * 2; el.innerHTML = d.evil;\n",
    "x = 1;\n* el.innerHTML = d.evil;\n",
    "/* note */ el.innerHTML = d.evil;\n",
    "/**\n * doc\n */ el.innerHTML = d.evil;\n",
])
def test_sinks_in_one_line_bodies_and_star_lines_are_caught(tmp_path: Path, src: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "apex/app/static/v2/chart.js", src)
    assert _ids(sa.run_audit(tmp_path)).count("static_v2_xss.unescaped_html_sink") == 1


@pytest.mark.parametrize("src", [
    "/**\n * el.innerHTML = d.evil;\n */\n",
    "/*\n el.innerHTML = d.evil;\n*/\n",
    "function f(d) { el.innerHTML = esc(d.evil); }\n",
    "items.forEach((x) => { el.innerHTML = fmt(x.html); });\n",
])
def test_comment_blocks_and_escaped_one_liners_pass(tmp_path: Path, src: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, "apex/app/static/v2/chart.js", src)
    assert "static_v2_xss.unescaped_html_sink" not in _ids(sa.run_audit(tmp_path))


# --------------------------------------------------------------------------- real tree
def test_real_tree_passes_7_of_7_from_git_and_is_deterministic() -> None:
    a, b = _real_tree_report(), sa.run_audit(REPO_ROOT)   # b is always a fresh run: the comparison is the determinism check
    assert a == b
    assert a["ok"] is True and len(a["checks"]) == 7, a["critical_violations"]
    if shutil.which("git") is not None and (REPO_ROOT / ".git").exists():
        assert a["file_source"] == "git ls-files"
    assert a["checks"]["hardcoded_secrets"]["files_scanned"] > len(sa._iter_source_files(REPO_ROOT))   # docs/configs/rust too
    assert (REPO_ROOT / "apex/data/fees.py") in sa._iter_source_files(REPO_ROOT, ("apex/data",))
