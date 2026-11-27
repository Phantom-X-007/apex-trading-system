"""Read-only operator entry point for the zero-capital fleet."""

import argparse
import hashlib
import json
import shlex
import sys
import time
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apex.fsutil import write_durable
from apex.zero_cap_fleet_ops import (
    CHAIN_SPECS,
    EXECUTION_MODE,
    build_fleet_preflight_snapshot,
    canonical_json,
    default_bot_specs,
    probe_rpc_endpoints,
    read_fleet_json,
)

# Pin the owner-sealed manifest so audit never follows a path injected into it.
_LOCK_PATH = Path("mev_bot/launch_lock.json")
_LOCK_SHA256 = "490dcd47ff7a603a0a1958030e6d41775de1ebce4dc11a772863f50c56cf19b4"
_ARTIFACT_PATH = Path("mev_bot/artifacts/ApexAtomicFlashExecutor.json")


def _sealed_bytes(root, relative, *, limit=16 * 1024 * 1024):
    path = root / relative
    if path.resolve() != path or not path.is_file():
        raise ValueError("Sealed path is missing or aliased")
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit:
        raise ValueError("Oversized sealed file")
    return content.replace(b"\r\n", b"\n")


def audit_launch_lock(root):
    state = {"status": "INVALID", "checked_files": 0, "artifact": "UNCHECKED"}
    try:
        raw = _sealed_bytes(root, _LOCK_PATH, limit=8192)
        if hashlib.sha256(raw).hexdigest() != _LOCK_SHA256:
            return state | {"code": "UNRECOGNIZED_LAUNCH_SEAL"}
        manifest = json.loads(raw)
        for path, expected in sorted(manifest["files"].items()):
            if hashlib.sha256(_sealed_bytes(root, path)).hexdigest() != expected:
                return state | {"code": "SEALED_FILE_HASH_MISMATCH", "file": path}
            state["checked_files"] += 1
        artifact_path = root / _ARTIFACT_PATH
        if artifact_path.exists() or artifact_path.is_symlink():
            artifact = read_fleet_json(artifact_path)
            bytecode = artifact["bytecode"]
            if hashlib.sha256(bytecode.encode()).hexdigest() != manifest["expectedBytecodeSha256"]:
                return state | {"code": "ARTIFACT_HASH_MISMATCH", "artifact": "INVALID"}
            state["artifact"] = "VERIFIED"
        else:
            state["artifact"] = "MISSING"
        return state | {"status": "VERIFIED"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return state | {"code": "LAUNCH_KIT_UNREADABLE"}


def _sample_snapshot():
    now_ms = 1_795_996_800_000
    chains = ("hyperevm", "hyperevm", "avalanche", "sui", "base", "ethereum")
    specs = default_bot_specs(Path("."))
    with TemporaryDirectory(prefix="apex-fleet-sample-") as directory, chdir(directory):
        for spec, chain in zip(specs, chains, strict=True):
            status, breaker = spec["status_path"], spec["breaker_path"]
            status.parent.mkdir(parents=True, exist_ok=True)
            status.write_text(canonical_json({
                "heartbeat_ms": now_ms - 1000, "mode": "DRY_RUN", "chain": chain,
                "operator_balance_native": "2.4", "operator_gas_burn_native_1h": "0.10",
            }), encoding="utf-8")
            breaker.write_text(canonical_json({
                "updated_ms": now_ms - 1000, "tripped": False, "consecutive_reverts": 0,
                "rolling_revert_gas_usd_1h": "0.02", "rolling_revert_gas_limit_usd": "5",
            }), encoding="utf-8")
        events = [
            {"event_id": "sample-01", "chain": "hyperevm", "strategy": "arb",
             "gross_profit_usd": "1.27", "gas_spent_usd": "0.10", "revert_gas_usd": "0.02",
             "swept_to_treasury_usd": "1.15", "treasury_received_usd": "1.15"},
            {"event_id": "sample-02", "chain": "sui", "strategy": "ptb",
             "gross_profit_usd": "0.21", "gas_spent_usd": "0.01", "operator_topup_usd": "0.20"},
        ]
        return build_fleet_preflight_snapshot(
            specs, now_ms=now_ms, events=events, opening_treasury_usd="2.00",
            observed_operator_working_capital_usd="2.20",
        )


def _halt_commands():
    print("Run from the deployed repository root. Each command preserves existing HALT contents.")
    for spec in default_bot_specs(Path(".")):
        halt = spec["halt_path"].as_posix()
        parent = spec["halt_path"].parent.as_posix()
        print(f"\n{spec['bot_id']}")
        print(f"  Windows  New-Item -ItemType Directory -Force -Path '{parent}' | Out-Null; "
              f"if (-not (Test-Path -LiteralPath '{halt}')) {{ New-Item -ItemType File -Path '{halt}' | Out-Null }}")
        print(f"  Linux    mkdir -p -- {shlex.quote(parent)} && touch -- {shlex.quote(halt)}")


def _print_snapshot(snapshot):
    fleet = snapshot["fleet"]
    print(f"{fleet['fleet_verdict']}  [{EXECUTION_MODE}]")
    print(f"{'Bot':22} {'State':17} {'Revert $ / limit':21} {'Streak':>6} {'Runway h':>12}")
    for bot in fleet["bots"]:
        burn = bot["rolling_revert_gas_usd_1h"]
        limit = bot["rolling_revert_gas_limit_usd"]
        streak = bot["consecutive_reverts"]
        runway = bot["runway_hours"]
        budget = "-" if burn is None else f"{burn:f} / {limit:f}"
        print(f"{bot['bot_id']:22} {bot['state']:17} {budget:21} "
              f"{str(streak) if streak is not None else '-':>6} "
              f"{format(runway, 'f') if runway is not None else '-':>12}")
        if bot["alerts"]:
            print(f"  {', '.join(bot['alerts'])}")
    total = fleet["total_rolling_revert_gas_usd_1h"]
    print(f"Fleet revert gas (1h): {total if total is not None else 'unknown'} USD")
    if snapshot["launch_lock"] is not None:
        lock = snapshot["launch_lock"]
        print(f"Launch lock: {lock['status']} ({lock['checked_files']} files, artifact {lock['artifact']})"
              + (f" [{lock['code']}]" if "code" in lock else ""))
    if snapshot["treasury"] is not None:
        ledger = snapshot["treasury"]
        if not ledger["conservation_ok"]:
            status = "DISCREPANCY"
        elif ledger["observed_operator_working_capital_usd"] is None:
            status = "CALCULATED (closing balance unverified)"
        else:
            status = "RECONCILED"
        print(f"Treasury: {status}"
              f"  net USD {ledger['totals']['net_profit_usd']:f}"
              f"  expected capital USD {ledger['expected_operator_working_capital_usd']:f}")
        print(f"Ledger SHA-256: {ledger['ledger_sha256']}")
    print(f"Snapshot SHA-256: {snapshot['snapshot_sha256']}")


def _live_probe():
    endpoints = [{"chain": chain, "url": spec["public_rpc"]} for chain, spec in CHAIN_SPECS.items()
                 if spec["public_rpc"] is not None]
    probes = probe_rpc_endpoints(endpoints)
    print(f"{'Chain':12} {'Status':18} {'ID':>9} {'Height':>12} {'Latency ms':>11}  Endpoint")
    for result in probes:
        print(f"{result['chain']:12} {result['status']:18} {str(result['chain_id']):>9} "
              f"{str(result['block_height']):>12} {result['latency_ms']:>11}  {result['endpoint']}")
    print("sui          SKIPPED            Foundation mainnet JSON-RPC retired")
    return 0 if all(result["ok"] for result in probes) else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit", action="store_true", help="audit local files (default)")
    mode.add_argument("--sample", action="store_true", help="run the deterministic offline fixture")
    mode.add_argument("--live-probe", action="store_true", help="probe built-in public EVM RPCs")
    mode.add_argument("--show-halt-commands", action="store_true", help="print emergency stop commands")
    parser.add_argument("--root", type=Path, default=ROOT, help="deployed repository root")
    parser.add_argument("--out", type=Path, help="atomic audit or sample JSON output path")
    parser.add_argument("--ledger", type=Path, help="reconcile a local JSON treasury receipt export")
    args = parser.parse_args(argv)
    if args.out and (args.live_probe or args.show_halt_commands):
        parser.error("--out requires --audit or --sample")
    if args.ledger and (args.sample or args.live_probe or args.show_halt_commands):
        parser.error("--ledger requires --audit")
    if args.show_halt_commands:
        _halt_commands()
        return 0
    if args.live_probe:
        return _live_probe()

    try:
        root = args.root.resolve()
        specs = default_bot_specs(root)
        if args.out:
            path = args.out.resolve()
            protected = {spec[key].resolve() for spec in specs for key in ("status_path", "breaker_path", "halt_path")}
            if args.ledger:
                protected.add(args.ledger.resolve())
            if (args.out.suffix != ".json" or path != args.out.absolute() or path in protected
                    or (root / "mev_bot") in path.parents or (root / "state/mainnet") in path.parents):
                parser.error("--out requires a separate .json report path")
        if args.sample:
            snapshot = _sample_snapshot()
        else:
            ledger = {}
            if args.ledger:
                ledger = read_fleet_json(args.ledger)
                if not isinstance(ledger, dict) or not isinstance(ledger.get("events"), list):
                    raise ValueError("Expected a treasury receipt export")
            snapshot = build_fleet_preflight_snapshot(
                specs, now_ms=time.time_ns() // 1_000_000, events=ledger.get("events"),
                opening_treasury_usd=ledger.get("opening_treasury_usd", "0"),
                observed_operator_working_capital_usd=ledger.get("observed_operator_working_capital_usd"),
                launch_lock=audit_launch_lock(root),
            )
        if args.out:
            write_durable(path, canonical_json(snapshot) + "\n", backup=False)
        _print_snapshot(snapshot)
    except (OSError, ValueError, RecursionError):
        print("Fleet report failed: unreadable file or invalid data", file=sys.stderr)
        return 2
    fleet_ok = snapshot["fleet"]["fleet_verdict"] in {"READY_DRY_RUN", "LIVE_ACTIVE"}
    lock_ok = args.sample or snapshot["launch_lock"]["status"] == "VERIFIED"
    treasury_ok = snapshot["treasury"] is None or snapshot["treasury"]["conservation_ok"]
    return 0 if fleet_ok and lock_ok and treasury_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
