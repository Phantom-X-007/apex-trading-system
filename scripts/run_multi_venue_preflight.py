"""Build the sealed multi-venue go-live connector snapshot (paper/shadow only; never sends or arms).

    python -X specialize=0 scripts/run_multi_venue_preflight.py [--probe-public-apis] [--write-state] [--json]

--probe-public-apis  read-only public market probes from a fixed allow-list (no keys, no mirrors)
--write-state        write state/multi_venue_golive_connector.json atomically
--json               print the full sealed snapshot

Env vars are checked for presence only; no value is read into the output.
Exit codes: 0 when only the owner's real account connections remain, 1 when the
snapshot could not be built or written, 2 when an engineering check failed.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from apex.multi_venue_golive_connector import build_multi_venue_golive_snapshot, write_snapshot


def _render(snapshot):
    lines = []
    for row in snapshot["venues"]:
        failed = [name for name, ok in row["engineering_checks"].items() if not ok]
        lines.append(f"T{row['tier']} {row['rollout_order']:>2}  {row['venue_id']:<20} "
                     f"eng {row['engineering_readiness_pct']:>6}%  probe {row['public_api_probe']:<20} "
                     f"account {'connected' if row['account_connected'] else 'not connected'}"
                     + (f"  FAILED {','.join(failed)}" if failed else ""))
    for guard in snapshot["guards"]:
        lines.append(f"--     {guard['venue_id']:<20} {guard['status']:<12} guard "
                     f"{'VERIFIED' if guard['guard_verified'] else 'FAILED'}")
    s = snapshot["summary"]
    probes = (f"{s['public_api_probes_passed']}/{s['public_api_probes_total']} venues, "
              f"{s['public_api_endpoints_passed']}/{s['public_api_endpoints_total']} endpoints"
              if s["public_api_probes_requested"] else "not requested")
    lines.append(f"avg_engineering_readiness_pct {s['avg_engineering_readiness_pct']}  "
                 f"ready {s['venues_100pct_engineering_ready']}/{s['active_venues_count']}  "
                 f"accounts {s['venues_account_connected']}/{s['active_venues_count']}  public probes {probes}")
    lines.append(f"only_real_account_connection_remaining {s['only_real_account_connection_remaining']}")
    lines.append(snapshot["snapshot_sha256"])
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probe-public-apis", action="store_true",
                        help="Probe the fixed public read-only market endpoints")
    parser.add_argument("--write-state", action="store_true",
                        help="Write state/multi_venue_golive_connector.json atomically")
    parser.add_argument("--json", action="store_true", help="Print the full sealed snapshot")
    args = parser.parse_args(argv)

    try:
        snapshot = build_multi_venue_golive_snapshot(probe_public_apis=args.probe_public_apis)
    except (OSError, ValueError, RuntimeError):
        print("SNAPSHOT_BUILD_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(snapshot, indent=2, sort_keys=True, allow_nan=False) if args.json else _render(snapshot))

    if args.write_state:
        try:
            write_snapshot(ROOT, snapshot)
        except (OSError, ValueError, RuntimeError):
            print("SNAPSHOT_WRITE_FAILED", file=sys.stderr)
            return 1
    return 0 if snapshot["summary"]["only_real_account_connection_remaining"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
