"""Export a viewer snapshot and optional audit pack from offline tenant records.

Run with no arguments for representative tenants. --tenants-json accepts an
array of TenantLicense records (with nested WhiteLabelTheme objects), optionally
wrapped in a tenants object. The CLI has no audit-evidence inputs, so exported
packs flag missing evidence for review.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from decimal import Decimal, DecimalException
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.app.tenant_entitlements import (
    LicenseTier,
    TenantLicense,
    WhiteLabelTheme,
    build_audit_certificate_pack,
    build_viewer_snapshot,
)


def _demo_licenses() -> list[TenantLicense]:
    rows = (
        ("sample_fund", "Sample Fund", LicenseTier.HEDGE_FUND_ENTERPRISE, "ACTIVE", 50, 32),
        ("sample_desk", "Sample Desk", LicenseTier.PROP_DESK, "ACTIVE", 15, 11),
        ("sample_trader", "Sample Trader", LicenseTier.PRO_TRADER, "TRIAL", 3, 1),
        ("sample_exchange", "Sample Exchange", LicenseTier.EXCHANGE_WHITE_LABEL, "SUSPENDED", 200, 0),
    )
    return [
        TenantLicense(tenant_id, name, tier, status, licensed, active, (), (), ("paper",),
                      WhiteLabelTheme(name, "midnight", "#4e9ff5", "#111827", "#1f2937"))
        for tenant_id, name, tier, status, licensed, active in rows
    ]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("nonfinite JSON number")


def _read_licenses(path: Path) -> list[TenantLicense]:
    records = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal,
                         parse_constant=_reject_constant, object_pairs_hook=_unique_fields)
    if isinstance(records, dict) and records.keys() == {"tenants"}:
        records = records["tenants"]
    if not isinstance(records, list):
        raise ValueError("expected a tenant array")
    licenses = []
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("theme"), dict):
            raise ValueError("expected a tenant record with a theme")
        fields = {"extra_modules": (), "revoked_modules": (), "allowed_venues": ()} | record
        fields["theme"] = WhiteLabelTheme(**fields["theme"])
        licenses.append(TenantLicense(**fields))
    return licenses


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            json.dump(payload, output, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenants-json", type=Path, help="optional JSON tenant records")
    parser.add_argument("--tenant", help="tenant ID for an audit pack")
    parser.add_argument("--audit-pack-out", type=Path, help="optional audit pack output file")
    parser.add_argument("--now-ms", type=int, help="explicit UTC Unix time in milliseconds")
    args = parser.parse_args(argv)
    if (args.tenant is None) != (args.audit_pack_out is None):
        parser.error("--tenant and --audit-pack-out must be supplied together")
    if args.now_ms is not None and args.now_ms < 0:
        parser.error("--now-ms must be nonnegative")
    now_ms = args.now_ms if args.now_ms is not None else time.time_ns() // 1_000_000
    snapshot_path = Path("state/tenant_entitlements_snapshot.json")
    try:
        paths = [path.resolve() for path in (snapshot_path, args.audit_pack_out, args.tenants_json) if path is not None]
        if len(paths) != len(set(paths)):
            parser.error("input and output paths must be distinct")
        licenses = _read_licenses(args.tenants_json) if args.tenants_json is not None else _demo_licenses()
        snapshot = build_viewer_snapshot(licenses, now_ms)
        pack = None
        if args.tenant is not None:
            license = next((item for item in licenses if item.tenant_id == args.tenant), None)
            if license is None:
                parser.error("unknown tenant")
            pack = build_audit_certificate_pack(
                license, now_ms, security_audit_passed=False, security_checks_passed=0,
                ledger_chain_ok=False, three_plane_isolated=False,
            )
    except (OSError, ValueError, TypeError, RuntimeError, DecimalException):
        parser.error("could not load or validate tenant input")

    try:
        _atomic_write(snapshot_path, snapshot)
        if pack is not None:
            _atomic_write(args.audit_pack_out, pack)
    except OSError:
        parser.error("could not write tenant export")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
