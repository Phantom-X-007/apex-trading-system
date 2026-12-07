"""W69: apex/security_audit.py REVIEWED_PUBLIC_SUI_ID_FILES waives ONLY the 0x 64-hex rule, ONLY in its exact generated
Sui data files, and ONLY on lines that name no key variable.

Sui object and package ids are 0x + 64 hex by design, so the committed sui_mev_bot route registry cannot pass the shape
rule. Fail before the waiver: the real repo audit flagged 408 public ids. Fail if the waiver widens: the same id in a
sibling file, a key-named line inside a reviewed file, a Sui Bech32 key or a PEM block inside a reviewed file, or an
entry without a real reason would pass. The compensating per-id check (every 64-hex in those files is a chain-verified id)
is sui_mev_bot/test/unit/w69_sui_route_registry.test.mjs.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from apex import security_audit as sa
from tests.test_cybersecurity_audit import REPO_ROOT, _make_clean_repo

HEX = "0x" + "ab" * 32  # synthetic public-id-shaped value, not a real key
REGISTRY = "sui_mev_bot/targets/sui_route_registry.json"


def _put(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _found(report: dict) -> set:
    return {(f["check_id"], f["file"]) for f in report["findings"]}


def test_reviewed_files_exist_and_each_has_a_real_reason() -> None:
    assert set(sa.REVIEWED_PUBLIC_SUI_ID_FILES) == {
        "sui_mev_bot/targets/sui_route_registry.json",
        "sui_mev_bot/targets/sui_route_registry.provenance.json",
        "sui_mev_bot/targets/sui_registry_hints.json",
    }
    for rel, reason in sa.REVIEWED_PUBLIC_SUI_ID_FILES.items():
        assert (REPO_ROOT / rel).is_file(), rel
        assert len(reason.strip()) >= 40, rel
        assert sa._reviewed_sui_id_file(rel)


def test_public_ids_pass_only_in_the_exact_reviewed_file(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, REGISTRY, f'{{"routes": [{{"poolId": "{HEX}"}}]}}\n')
    assert sa.run_audit(tmp_path)["ok"] is True
    for sibling in ("sui_mev_bot/targets/other.json", "sui_mev_bot/sui_route_registry.json", "keepers_evm/targets/sui_route_registry.json"):
        _put(tmp_path, sibling, f'{{"poolId": "{HEX}"}}\n')
        assert ("hardcoded_secrets.hex64_key", sibling) in _found(sa.run_audit(tmp_path)), sibling
        (tmp_path / sibling).unlink()


@pytest.mark.parametrize("line", [
    f'{{"privateKey": "{HEX}"}}',
    f'{{"secret_key": "{HEX}"}}',
    f'{{"APEX_SUI_PRIVATE_KEY": "{HEX}"}}',
])
def test_a_key_named_line_inside_a_reviewed_file_is_still_flagged(tmp_path: Path, line: str) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, REGISTRY, line + "\n")
    report = sa.run_audit(tmp_path)
    assert report["ok"] is False
    assert any(f["file"] == REGISTRY for f in report["findings"]), report["findings"]


def test_other_secret_rules_still_read_reviewed_files(tmp_path: Path) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, REGISTRY, '{"note": "suiprivkey1' + "q" * 58 + '"}\n')
    assert ("hardcoded_secrets.sui_private_key", REGISTRY) in _found(sa.run_audit(tmp_path))
    _put(tmp_path, REGISTRY, '{"note": "-----BEGIN ' + 'PRIVATE KEY-----"}\n')
    assert ("hardcoded_secrets.pem_private_key", REGISTRY) in _found(sa.run_audit(tmp_path))


def test_an_entry_without_a_real_reason_waives_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_clean_repo(tmp_path)
    _put(tmp_path, REGISTRY, f'{{"poolId": "{HEX}"}}\n')
    monkeypatch.setitem(sa.REVIEWED_PUBLIC_SUI_ID_FILES, REGISTRY, "public ids")
    assert ("hardcoded_secrets.hex64_key", REGISTRY) in _found(sa.run_audit(tmp_path))
