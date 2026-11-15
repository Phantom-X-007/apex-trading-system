"""Read-only runtime and latest closed-hour tape audit. Never starts runners or sends orders.

python -m apex.ops_audit --out reports/ops_latest.json
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from apex.tape_io import hour_paths, csv_bytes


SERVICES = {
    "recorder": ("apex.hl_recorder", "run", ("apex/hl_recorder.py",)),
    "testnet": ("apex.live.stack_testnet", "--loop", ("apex/live/stack_testnet.py", "apex/live/order_gate.py", "apex/desk/execution.py", "apex/desk/risk.py", "apex/live/hl_core_exec.py", "apex/live/stack_exec.py", "apex/live/testnet_check.py")),
    "watch": ("apex.live.fast_watch", "--loop", ("apex/live/fast_watch.py", "apex/live/stack_testnet.py", "apex/live/order_gate.py", "apex/desk/execution.py", "apex/desk/risk.py", "apex/live/hl_core_exec.py", "apex/live/stack_exec.py", "apex/live/testnet_check.py")),
    "outcome_trades": ("apex.hl_outcomes", "trades", ("apex/hl_outcomes.py",)),
    "outcome_books": ("apex.hl_outcomes", "record", ("apex/hl_outcomes.py",)),
}


def process_snapshot():
    import psutil
    rows, denied = [], 0
    for p in psutil.process_iter(["pid", "name", "create_time"]):
        try:
            if "python" not in (p.info["name"] or "").lower():
                continue
            args = p.cmdline()
            # Keep only recognized service identities; no credentials/full command lines.
            for name, (module, mode, _) in SERVICES.items():
                if module in args and mode in args:
                    rows.append({"service": name, "pid": p.pid, "started": p.info["create_time"], "cwd": p.cwd()})
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            denied += 1
    return rows, denied


def runtime(root, rows):
    root = Path(root).resolve()
    out = {}
    for name, (_, _, sources) in SERVICES.items():
        matched = [r for r in rows if r["service"] == name and Path(r["cwd"]).resolve() == root]
        instances = []
        for row in matched:
            newer = [s for s in sources if (root / s).exists() and (root / s).stat().st_mtime > row["started"]]
            instance = {"pid": row["pid"], "started_utc": datetime.fromtimestamp(row["started"], timezone.utc).isoformat(),
                        "source_newer_than_process": newer}
            if name in ("watch", "testnet"):
                proof = root / "state/runtime_releases" / f"{name}-{row['pid']}.json"
                try:
                    data = json.loads(proof.read_text(encoding="utf-8"))
                    created = datetime.fromisoformat(data["created"])
                    if (data.get("version") != 1 or data["pid"] != row["pid"] or data["service"] != name
                            or created.tzinfo is None or created.timestamp() < row["started"]):
                        raise ValueError("release record is for an earlier process")
                    modules = data["modules"]
                    if not isinstance(modules, dict) or not modules:
                        raise ValueError("missing module inventory")
                    changed, verified_paths = [], set()
                    for label, m in modules.items():
                        if not isinstance(m, dict) or not isinstance(m.get("loaded_functions"), dict) or not m["loaded_functions"]:
                            raise ValueError("missing function inventory")
                        if m.get("mismatched_functions") != []:
                            raise ValueError("unverified loaded functions")
                        digests = [m.get("source_sha256")] + list(m["loaded_functions"].values())
                        if any(not isinstance(d, str) or len(d) != 64 or any(c not in '0123456789abcdef' for c in d) for d in digests):
                            raise ValueError("invalid source/function hash")
                        source = Path(m["path"]).resolve()
                        if not source.is_relative_to(root):
                            raise ValueError("module outside checkout")
                        verified_paths.add(source)
                        if hashlib.sha256(source.read_bytes()).hexdigest() != m["source_sha256"]:
                            changed.append(label)
                    if not {root / s for s in sources}.issubset(verified_paths):
                        raise ValueError("required service sources absent")
                    instance["release"] = {"status": "changed" if changed else "recorded", "changed_modules": changed,
                                           "scope": data["scope"]}
                except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                    instance["release"] = {"status": "unverified", "reason": type(e).__name__}
            instances.append(instance)
        out[name] = {"status": "missing" if not instances else "multiple" if len(instances) > 1 else "running", "instances": instances}
    return out


def tape_audit(root, now):
    """Validate one closed hour per kind; current-hour files are only stat'ed."""
    root = Path(root)
    hour = now.strftime("%Y-%m-%d/%H")
    result = {}
    for kind in ("bbo", "book", "ctx", "trades"):
        paths = hour_paths(root, kind)
        closed = [p for p in paths if f"{p.parent.name}/{p.name[:2]}" < hour]
        recent = paths[-1] if paths else None
        item = {"latest_file": str(recent) if recent else None,
                "latest_write_age_s": max(0, now.timestamp() - recent.stat().st_mtime) if recent else None,
                "status": "missing"}
        if closed:
            source = closed[-1]
            try:
                rows, coins, bad, last = 0, set(), 0, None
                with io.StringIO(csv_bytes(source).decode("utf-8"), newline="") as f:
                    reader = csv.DictReader(f)
                    if not {"time", "coin"}.issubset(reader.fieldnames or []):
                        raise ValueError("missing time/coin columns")
                    for row in reader:
                        rows += 1
                        try:
                            t = float(row["time"])
                            if not math.isfinite(t) or not row["coin"] or None in row or None in row.values():
                                raise ValueError("invalid row")
                            coins.add(row["coin"])
                            last = t if last is None else max(last, t)
                        except (TypeError, ValueError):
                            bad += 1
                item.update(status="ok" if rows and not bad else "invalid", validated_file=str(source), rows=rows,
                            coins=len(coins), malformed_rows=bad, latest_event_ms=last)
            except (OSError, EOFError, ValueError) as e:
                item.update(status="error", validated_file=str(source), error=f"{type(e).__name__}: {e}")
        result[kind] = item
    return result


def audit(root=Path("."), now=None, processes=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must include a timezone")
    now = now.astimezone(timezone.utc)
    root = Path(root).resolve()
    rows, denied = process_snapshot() if processes is None else (processes, 0)
    services = runtime(root, rows)
    if denied:
        for service in services.values():
            if service["status"] == "missing":
                service["status"] = "unverified"
    tape = tape_audit(root / "data/hl/tape", now)
    issues = [f"{name}: {s['status']}" for name, s in services.items() if s["status"] != "running"]
    for name, service in services.items():
        if any(i["source_newer_than_process"] for i in service["instances"]):
            issues.append(f"{name}: source changed since process start; verify loaded release before restart")
        if any(i.get("release", {}).get("status") in ("unverified", "changed") for i in service["instances"]):
            issues.append(f"{name}: loaded release is unverified or changed")
    for kind, item in tape.items():
        if item["status"] != "ok":
            issues.append(f"{kind}: closed-hour validation {item['status']}")
        if item["latest_write_age_s"] is not None and item["latest_write_age_s"] > 300:
            issues.append(f"{kind}: latest write is more than five minutes old")
    if denied:
        issues.append(f"{denied} Python processes inaccessible; process inventory may be incomplete")
    return {"at": now.isoformat(), "services": services, "tape": tape, "attention": issues,
            "scope": "Local processes and one closed hour per tape kind. Source mtimes indicate possible release drift, not proof of loaded code. Scheduler and research verdicts are checked separately."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", action="store_true", help="exit nonzero when attention items remain")
    args = parser.parse_args()
    report = audit(args.root)
    encoded = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    if args.check and report["attention"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
