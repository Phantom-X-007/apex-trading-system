"""Build the sealed pre-account verification receipt (paper/shadow only, never arms anything).

    python -X specialize=0 scripts/run_pre_account_readiness_check.py \
        [--probe-public-rpcs] [--run-subprocesses] [--write-state] [--json]

Exit codes: 0 when only the owner's real account connection remains, 1 when the
receipt could not be built or written, 2 when an engineering check failed or did not run.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from apex.pre_account_readiness_verifier import build_pre_account_receipt, write_receipt


def _render(receipt):
    lines = []
    for name, check in receipt["checks"].items():
        ran = "" if check.get("executed", True) else "  (not run)"
        lines.append(f"{'PASS' if check['ok'] else 'FAIL':4}  {name}{ran}")
    for system_id, row in receipt["stage_1_attestations"].items():
        lines.append(f"{row['engineering_readiness_pct']:>6}%  {system_id}  "
                     f"{row['engineering_checks_passed']}/{row['engineering_checks_total']}")
    summary = receipt["summary"]
    lines.append(f"engineering_readiness_pct {summary['engineering_readiness_pct']}  "
                 f"systems {summary['stage_1_systems_100pct_pre_account']}/{summary['stage_1_systems_total']}  "
                 f"only_real_account_connection_remaining {summary['only_real_account_connection_remaining']}")
    lines.append(receipt["snapshot_sha256"])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probe-public-rpcs", action="store_true", help="Probe the fixed public read-only RPCs")
    parser.add_argument("--run-subprocesses", action="store_true",
                        help="Run the mev_bot, standalone-bot soak and deploy node test suites")
    parser.add_argument("--write-state", action="store_true",
                        help="Write state/pre_account_verification_receipt.json atomically")
    parser.add_argument("--json", action="store_true", help="Print the full sealed receipt")
    args = parser.parse_args(argv)

    try:
        receipt = build_pre_account_receipt(
            root=ROOT, probe_public_rpcs=args.probe_public_rpcs, run_subprocesses=args.run_subprocesses,
        )
    except (OSError, ValueError, RuntimeError):
        print("RECEIPT_BUILD_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2, sort_keys=True, allow_nan=False) if args.json else _render(receipt))

    if args.write_state:
        try:
            write_receipt(ROOT, receipt)
        except (OSError, ValueError, RuntimeError):
            print("RECEIPT_WRITE_FAILED", file=sys.stderr)
            return 1
    return 0 if receipt["summary"]["only_real_account_connection_remaining"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
