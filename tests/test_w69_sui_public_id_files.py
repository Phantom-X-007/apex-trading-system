"""W69 round 2: public on-chain ids pass apex/security_audit.py's 0x 64-hex rule ONLY by exact value, per file, from a
reviewed id list (REVIEWED_PUBLIC_ID_LISTS -> sui_mev_bot/targets/reviewed_public_ids.json). There is no per-file waiver.

Round 1 waived hex64_key for three whole files on any line naming no key variable. Gemini's review bypassed that three
ways; each is ported below and fails against 3015e906 (the waiver passes them), passing here:
  A  one edit: a fake provenance `excluded` row whose object is a key;
  B  one edit: `"HL_MAINNET_AGENT_KEY":` on one line and `"0X<key>"` on the next in the registry;
  C  two edits: a registry entry plus a matching provenance row.
A covered file is closed: every 64+ hex run must be a listed 0x id of that file, no key name may appear anywhere, and
every listed id must still be in the file. A missing, unreviewed or malformed list exempts nothing.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from apex import security_audit as sa
from tests.test_cybersecurity_audit import REPO_ROOT, _make_clean_repo

LIST = "sui_mev_bot/targets/reviewed_public_ids.json"
REGISTRY = "sui_mev_bot/targets/sui_route_registry.json"
PROVENANCE = "sui_mev_bot/targets/sui_route_registry.provenance.json"
HINTS = "sui_mev_bot/targets/sui_registry_hints.json"
PINS = "sui_mev_bot/sui_registry_onchain_proof.mjs"
COVERED = (REGISTRY, PROVENANCE, HINTS, PINS)
KEY = "ab" * 32           # synthetic 32-byte value shaped like a key (never a real one)
FULL_ID = re.compile(r"0x[0-9a-f]{64}", re.IGNORECASE)


def _repo_with_real_files(root: Path, *, with_list: bool = True) -> None:
    _make_clean_repo(root)
    for rel in COVERED + ((LIST,) if with_list else ()):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / rel, root / rel)


def _found(root: Path) -> set:
    return {(f["check_id"], f["file"]) for f in sa.run_audit(root)["findings"]}


def _edit(root: Path, rel: str, fn) -> None:
    p = root / rel
    p.write_text(fn(p.read_text(encoding="utf-8")), encoding="utf-8")


def test_the_one_list_is_reviewed_and_lists_exactly_the_full_ids_of_each_covered_file() -> None:
    assert LIST in sa.REVIEWED_PUBLIC_ID_LISTS   # one list per bot folder; the Morpho list is tests/test_w69_morpho_public_id_files.py
    assert len(sa.REVIEWED_PUBLIC_ID_LISTS[LIST].strip()) >= 40
    doc = json.loads((REPO_ROOT / LIST).read_text(encoding="utf-8"))
    assert set(doc) == {"schema", "generator", "files"} and doc["schema"] == sa.REVIEWED_PUBLIC_IDS_SCHEMA
    assert set(doc["files"]) == set(COVERED)
    for rel, ids in doc["files"].items():
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ids == sorted(set(ids)) and all(re.fullmatch(r"0x[0-9a-f]{64}", i) for i in ids), rel
        assert set(ids) == {h.lower() for h in FULL_ID.findall(text)}, rel
    union = set().union(*map(set, doc["files"].values()))
    assert len(union) <= 41, "only ids the bot uses are written in full (round 1: 153)"
    covered, findings = sa._reviewed_public_ids(REPO_ROOT)
    assert findings == [] and {rel for rel in covered if rel.startswith("sui_mev_bot/")} == set(COVERED) | {LIST}


def test_the_real_files_pass_only_with_the_list(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    report = sa.run_audit(tmp_path)
    assert report["ok"] is True, report["findings"][:5]
    (tmp_path / LIST).unlink()
    found = _found(tmp_path)
    for rel in COVERED:
        assert ("hardcoded_secrets.hex64_key", rel) in found, rel


def test_bypass_a_fake_excluded_row_in_provenance_is_flagged(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    def add_row(text: str) -> str:
        doc = json.loads(text)
        doc["excluded"].append({"kind": "dex-pool", "venue": "cetus", "object": "0x" + KEY, "reason": "reserve below minimum"})
        return json.dumps(doc, indent=2) + "\n"
    _edit(tmp_path, PROVENANCE, add_row)
    found = _found(tmp_path)
    assert ("hardcoded_secrets.hex64_key", PROVENANCE) in found
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", PROVENANCE) in found


def test_bypass_b_key_name_and_uppercase_0x_value_on_separate_lines_is_flagged(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, REGISTRY, lambda t: t.replace('"routes": [', '"HL_MAINNET_AGENT_KEY":\n    "0X' + KEY + '",\n  "routes": [', 1))
    found = _found(tmp_path)
    assert ("hardcoded_secrets.hex64_key", REGISTRY) in found
    assert ("hardcoded_secrets.reviewed_public_id_file_key_name", REGISTRY) in found
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", REGISTRY) in found


def test_bypass_c_registry_entry_plus_provenance_row_is_flagged(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    fake = "0x" + KEY
    def add_route_object(text: str) -> str:
        doc = json.loads(text)
        doc["routes"][0]["objectTypes"][fake] = f"{fake}::pool::Pool"
        return json.dumps(doc, indent=2) + "\n"
    def add_object_row(text: str) -> str:
        doc = json.loads(text)
        doc["objects"].append({"address": fake, "type": f"{fake}::pool::Pool", "checks": ["shared"], "usedBy": []})
        return json.dumps(doc, indent=2) + "\n"
    _edit(tmp_path, REGISTRY, add_route_object)
    _edit(tmp_path, PROVENANCE, add_object_row)
    found = _found(tmp_path)
    for rel in (REGISTRY, PROVENANCE):
        assert ("hardcoded_secrets.hex64_key", rel) in found, rel


def test_a_listed_id_is_exempt_only_in_the_file_that_lists_it(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    hint_only = sorted(set(json.loads((REPO_ROOT / LIST).read_text())["files"][HINTS])
                       - set(json.loads((REPO_ROOT / LIST).read_text())["files"][REGISTRY]))[0]
    _edit(tmp_path, REGISTRY, lambda t: t.replace('"routes": [', f'"note": "{hint_only}",\n  "routes": [', 1))
    assert ("hardcoded_secrets.hex64_key", REGISTRY) in _found(tmp_path)
    sibling = "sui_mev_bot/targets/other.json"
    (tmp_path / sibling).write_text(json.dumps({"poolId": hint_only}) + "\n", encoding="utf-8")
    assert ("hardcoded_secrets.hex64_key", sibling) in _found(tmp_path)


@pytest.mark.parametrize("note", ["privateKey", "secret_key", "APEX_SUI_PRIVATE_KEY", "HL_MAINNET_AGENT_KEY", "the mnemonic", "seed phrase"])
def test_a_key_name_anywhere_in_a_covered_file_fails_closed(tmp_path: Path, note: str) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, HINTS, lambda t: t.replace('"hints": {', f'"comment": "{note}",\n  "hints": {{', 1))
    assert ("hardcoded_secrets.reviewed_public_id_file_key_name", HINTS) in _found(tmp_path)


@pytest.mark.parametrize("value", [KEY, "0X" + KEY, "0x" + KEY + "ab"])
def test_bare_uppercase_or_long_hex_runs_fail_in_a_covered_file(tmp_path: Path, value: str) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, HINTS, lambda t: t.replace('"hints": {', f'"comment": "{value}",\n  "hints": {{', 1))
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", HINTS) in _found(tmp_path)


def test_uppercase_0x_of_a_listed_id_fails(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    listed = json.loads((REPO_ROOT / LIST).read_text())["files"][HINTS][0]
    _edit(tmp_path, HINTS, lambda t: t.replace(listed, "0X" + listed[2:], 1))
    assert ("hardcoded_secrets.reviewed_public_id_file_unlisted_hex", HINTS) in _found(tmp_path)


def test_an_id_listed_but_absent_from_its_file_is_refused(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    def preauthorise(text: str) -> str:
        doc = json.loads(text)
        doc["files"][HINTS] = sorted(doc["files"][HINTS] + ["0x" + KEY])
        return json.dumps(doc, indent=2) + "\n"
    _edit(tmp_path, LIST, preauthorise)
    assert ("hardcoded_secrets.reviewed_public_id_unused", HINTS) in _found(tmp_path)


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(extra=1),
    lambda d: d.update(schema="apex.reviewed_public_ids.v0"),
    lambda d: d["files"].update({"apex/elsewhere.json": ["0x" + KEY]}),
    lambda d: d["files"].update({"sui_mev_bot/../apex/x.json": ["0x" + KEY]}),
    lambda d: d["files"].__setitem__(HINTS, [i.upper().replace("0X", "0x") for i in d["files"][HINTS]]),
    lambda d: d["files"].__setitem__(HINTS, d["files"][HINTS] + d["files"][HINTS][:1]),
    lambda d: d["files"].__setitem__(HINTS, []),
], ids=["unknown-key", "schema", "outside-folder", "traversal", "uppercase", "duplicate", "empty"])
def test_a_malformed_list_exempts_nothing_and_fails(tmp_path: Path, mutate) -> None:
    _repo_with_real_files(tmp_path)
    def apply(text: str) -> str:
        doc = json.loads(text)
        mutate(doc)
        return json.dumps(doc, indent=2) + "\n"
    _edit(tmp_path, LIST, apply)
    found = _found(tmp_path)
    assert ("hardcoded_secrets.reviewed_public_ids_invalid", LIST) in found
    assert ("hardcoded_secrets.hex64_key", REGISTRY) in found


def test_an_unreviewed_list_exempts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo_with_real_files(tmp_path)
    monkeypatch.setitem(sa.REVIEWED_PUBLIC_ID_LISTS, LIST, "public ids")
    assert ("hardcoded_secrets.hex64_key", REGISTRY) in _found(tmp_path)


def test_other_secret_rules_still_read_covered_files(tmp_path: Path) -> None:
    _repo_with_real_files(tmp_path)
    _edit(tmp_path, HINTS, lambda t: t.replace('"hints": {', '"comment": "suiprivkey1' + "q" * 58 + '",\n  "hints": {', 1))
    assert ("hardcoded_secrets.sui_private_key", HINTS) in _found(tmp_path)
    _edit(tmp_path, HINTS, lambda t: t.replace('"hints": {', '"c2": "-----BEGIN ' + 'PRIVATE KEY-----",\n  "hints": {', 1))
    assert ("hardcoded_secrets.pem_private_key", HINTS) in _found(tmp_path)
