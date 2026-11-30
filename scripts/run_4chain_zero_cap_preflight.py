"""Print a viewer-safe zero-collateral dry-run preflight report."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from apex.fsutil import write_durable
from apex.zero_cap_4chain_deployment_harness import (
    REPORT_PATH,
    run_4chain_preflight_snapshot,
    verify_snapshot,
)


def write_report(root, snapshot):
    path = Path(root).resolve() / REPORT_PATH
    if path.resolve() != path or path.is_symlink() or not verify_snapshot(snapshot):
        raise ValueError("Report destination or snapshot rejected")
    if path.exists() and not path.is_file():
        raise ValueError("Report destination rejected")
    write_durable(path, snapshot, backup=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Print the full JSON snapshot")
    parser.add_argument("--probe-public-rpcs", action="store_true", help="Probe fixed public read-only RPCs")
    parser.add_argument("--fork-evidence", action="store_true", help="Read the local owner-reviewed fork evidence report")
    parser.add_argument("--write-state", action="store_true", help="Write only the ignored report under reports/")
    args = parser.parse_args(argv)

    snapshot = run_4chain_preflight_snapshot(
        root=ROOT, probe_public_rpcs=args.probe_public_rpcs, include_fork_evidence=args.fork_evidence,
    )
    if args.json:
        print(json.dumps(snapshot, indent=2, sort_keys=True, allow_nan=False))
    else:
        for name, chain in snapshot["chains"].items():
            print(f"{name:8} {chain['readiness_pct']:>6}%  {chain['status']}  {' '.join(chain['blockers'])}")
        print(snapshot["snapshot_sha256"])

    if args.write_state:
        try:
            write_report(ROOT, snapshot)
        except (OSError, ValueError, RuntimeError):
            print("REPORT_WRITE_FAILED", file=sys.stderr)
            return 1
    if (any(chain["blockers"] for chain in snapshot["chains"].values())
            or args.probe_public_rpcs and any(status != "PASS" for status in snapshot["public_rpc"].values())):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
