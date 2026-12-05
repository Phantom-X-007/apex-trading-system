"""W66 (R-030 + #630 review): the security audit's file set, empty-scan failures, signer-file key rules and HTML-sink parsing.

Fail on the old audit: a key in apex/data/x.py was never scanned (any folder named data/state/tests was dropped at any depth);
a required file set that scanned 0 files passed; `{ el.innerHTML = d.evil; }` and a `*`-leading live line hid a sink.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from apex import security_audit as sa
from tests.test_cybersecurity_audit import REPO_ROOT, _make_clean_repo

HEX = "ab" * 32            # synthetic, not a real key
SIGNER_LINE = "const w = signTransaction;\n"   # names a signer, so the file is a signer file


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
    a, b = sa.run_audit(REPO_ROOT), sa.run_audit(REPO_ROOT)
    assert a == b
    assert a["ok"] is True and len(a["checks"]) == 7, a["critical_violations"]
    if shutil.which("git") is not None and (REPO_ROOT / ".git").exists():
        assert a["file_source"] == "git ls-files"
    assert a["checks"]["hardcoded_secrets"]["files_scanned"] > len(sa._iter_source_files(REPO_ROOT))   # docs/configs/rust too
    assert (REPO_ROOT / "apex/data/fees.py") in sa._iter_source_files(REPO_ROOT, ("apex/data",))
