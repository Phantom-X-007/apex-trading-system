"""W69: the 12 evm_hidden_edges_bot Morpho market ids pass apex/security_audit.py's 0x 64-hex rule ONLY by exact value,
per file, from the reviewed id list evm_hidden_edges_bot/targets/reviewed_public_ids.json (REVIEWED_PUBLIC_ID_LISTS),
written by targets/generate_morpho_targets.mjs. PR #792 had put them on the global KNOWN_PUBLIC_EVM_BYTES32 set, where
each id was exempt in every file of the repo; they are off it now.

The list covers the two files the bot reads (the markets file and the owner book). The provenance writes every bytes32 as
bare hex, so it holds no 0x id and is not covered. Mirrors tests/test_w69_sui_public_id_files.py: a covered file is
closed (every 64+ hex run is a listed 0x id of that file, no key name anywhere, every listed id still present); a
missing, unreviewed or malformed list exempts nothing.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from apex import security_audit as sa
from tests.test_cybersecurity_audit import REPO_ROOT, _make_clean_repo

LIST = "evm_hidden_edges_bot/targets/reviewed_public_ids.json"
MARKETS = "evm_hidden_edges_bot/targets/morpho_markets_1.json"
BOOK = "evm_hidden_edges_bot/targets/morpho_owner_book.markets.json"
PROVENANCE = "evm_hidden_edges_bot/targets/morpho_targets.provenance.json"
COVERED = (MARKETS, BOOK)
KEY = "ab" * 32           # synthetic 32-byte value shaped like a key (never a real one)
FULL_ID = re.compile(r"0x[0-9a-f]{64}", re.IGNORECASE)


def _market_ids() -> list:
    return sorted(r["marketId"] for r in json.loads((REPO_ROOT / MARKETS).read_text(encoding="utf-8"))["targets"])


def _repo_with_real_files(root: Path, *, with_list: bool = True) -> None:
    _make_clean_repo(root)
    for rel in COVERED + (PROVENANCE,) + ((LIST,) if with_list else ()):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, root / rel)


def _found(root: Path) -> set:
    return {(f["check_id"], f["file"]) for f in sa.run_audit(root)["findings"]}


def _edit(root: Path, rel: str, fn) -> None:
    p = root / rel
    p.write_text(fn(p.read_text(encoding="utf-8")), encoding="utf-8")


def _insert(text: str, line: str) -> str:
    """Add `line` as the first member of the file's top-level JSON object."""
    assert text.startswith("{\n")
    return "{\n  " + line + ",\n" + text[2:]


def test_the_morpho_ids_are_off_the_global_set() -> None:
    ids = _market_ids()
    assert len(ids) == 12
    assert not set(ids) & sa.KNOWN_PUBLIC_EVM_BYTES32
    assert not set(ids) & sa._KNOWN_PUBLIC_HEX64


def test_the_list_is_reviewed_and_lists_exactly_the_full_ids_of_each_covered_file() -> None:
    assert LIST in sa.REVIEWED_PUBLIC_ID_LISTS
    assert len(sa.REVIEWED_PUBLIC_ID_LISTS[LIST].strip()) >= 40
    doc = json.loads((REPO_ROOT / LIST).read_text(encoding="utf-8"))
    assert set(doc) == {"schema", "generator", "files"} and doc["schema"] == sa.REVIEWED_PUBLIC_IDS_SCHEMA
    assert doc["generator"] == "evm_hidden_edges_bot/targets/generate_morpho_targets.mjs"
    assert set(doc["files"]) == set(COVERED)
    for rel, ids in doc["files"].items():
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ids == sorted(set(ids)) == _market_ids(), rel
        assert set(ids) == {h.lower() for h in FULL_ID.findall(text)}, rel
    assert not FULL_ID.search((REPO_ROOT / PROVENANCE).read_text(encoding="utf-8")), "provenance bytes32 are bare hex"
    covered, findings = sa._reviewed_public_ids(REPO_ROOT)
    assert findings == []
    assert {rel for rel in covered if rel.startswith("evm_hidden_edges_bot/")} == set(COVERED) | {LIST}


def test_the_real_files_pass_only_with_the_list(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is True, report["findings"][:5]
    (tmp_path / LIST).unlink()
    found = _found(tmp_path)
    for rel in COVERED:
        assert ("hardcoded_secrets.hex64_key", rel) in found, rel
    assert not {f for f in found if f[1] == PROVENANCE}, "the provenance never needed the exemption"


@pytest.mark.parametrize("rel", COVERED)
def test_an_unlisted_0x_value_in_a_covered_file_fails(tmp_path: Path, rel: str) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, rel, lambda t: _insert(t, f'"note": "0x{KEY}"'))
    found = _found(tmp_path)
    assert ("hardcoded_secrets.hex64_key", rel) in found
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", rel) in found


@pytest.mark.parametrize("rel", COVERED)
def test_a_key_name_and_uppercase_0x_value_on_separate_lines_fail(tmp_path: Path, rel: str) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, rel, lambda t: _insert(t, '"HL_MAINNET_AGENT_KEY":\n    "0X' + KEY + '"'))
    found = _found(tmp_path)
    assert ("hardcoded_secrets.hex64_key", rel) in found
    assert ("hardcoded_secrets.reviewed_public_id_file_key_name", rel) in found
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", rel) in found


@pytest.mark.parametrize("note", ["privateKey", "secret_key", "MORPHO_PRIVATE_KEY", "HL_MAINNET_AGENT_KEY", "the mnemonic", "seed phrase"])
def test_a_key_name_anywhere_in_a_covered_file_fails_closed(tmp_path: Path, note: str) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, MARKETS, lambda t: _insert(t, f'"comment": "{note}"'))
    assert ("hardcoded_secrets.reviewed_public_id_file_key_name", MARKETS) in _found(tmp_path)


@pytest.mark.parametrize("value", [KEY, "0X" + KEY, "0x" + KEY + "ab"])
def test_bare_uppercase_or_long_hex_runs_fail_in_a_covered_file(tmp_path: Path, value: str) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, BOOK, lambda t: _insert(t, f'"comment": "{value}"'))
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", BOOK) in _found(tmp_path)


def test_uppercase_0x_of_a_listed_id_fails(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    listed = _market_ids()[0]
    _edit(tmp_path, MARKETS, lambda t: t.replace(listed, "0X" + listed[2:], 1))
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", MARKETS) in _found(tmp_path)


def test_a_listed_id_is_exempt_only_in_the_files_that_list_it(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    listed = _market_ids()[0]
    _edit(tmp_path, PROVENANCE, lambda t: _insert(t, f'"note": "{listed}"'))
    sibling = "evm_hidden_edges_bot/targets/other.json"
    (tmp_path / sibling).write_text(json.dumps({"marketId": listed}) + "\n", encoding="utf-8")
    found = _found(tmp_path)
    assert ("hardcoded_secrets.hex64_key", PROVENANCE) in found
    assert ("hardcoded_secrets.hex64_key", sibling) in found


def test_an_id_listed_but_absent_from_its_file_is_refused(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    def preauthorise(text: str) -> str:
        doc = json.loads(text)
        doc["files"][BOOK] = sorted(doc["files"][BOOK] + ["0x" + KEY])
        return json.dumps(doc, indent=2) + "\n"
    _edit(tmp_path, LIST, preauthorise)
    assert ("hardcoded_secrets.reviewed_public_id_unused", BOOK) in _found(tmp_path)


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(extra=1),
    lambda d: d.update(schema="apex.reviewed_public_ids.v0"),
    lambda d: d["files"].update({"sui_mev_bot/targets/x.json": ["0x" + KEY]}),
    lambda d: d["files"].update({"evm_hidden_edges_bot/../apex/x.json": ["0x" + KEY]}),
    lambda d: d["files"].__setitem__(BOOK, [i.upper().replace("0X", "0x") for i in d["files"][BOOK]]),
    lambda d: d["files"].__setitem__(BOOK, d["files"][BOOK] + d["files"][BOOK][:1]),
    lambda d: d["files"].__setitem__(BOOK, []),
], ids=["unknown-key", "schema", "other-bot-folder", "traversal", "uppercase", "duplicate", "empty"])
def test_a_malformed_list_exempts_nothing_and_fails(tmp_path: Path, mutate) -> None:
    _repo_with_real_files(tmp_path)
    def apply(text: str) -> str:
        doc = json.loads(text)
        mutate(doc)
        return json.dumps(doc, indent=2) + "\n"
    _edit(tmp_path, LIST, apply)
    found = _found(tmp_path)
    assert ("hardcoded_secrets.reviewed_public_ids_invalid", LIST) in found
    for rel in COVERED:
        assert ("hardcoded_secrets.hex64_key", rel) in found, rel


def test_an_unreviewed_list_exempts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo_with_real_files(tmp_path)
    monkeypatch.setitem(sa.REVIEWED_PUBLIC_ID_LISTS, LIST, "public ids")
    assert ("hardcoded_secrets.hex64_key", MARKETS) in _found(tmp_path)


def test_other_secret_rules_still_read_covered_files(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, BOOK, lambda t: _insert(t, '"c2": "-----BEGIN ' + 'PRIVATE KEY-----"'))
    assert ("hardcoded_secrets.pem_private_key", BOOK) in _found(tmp_path)
