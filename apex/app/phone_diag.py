"""Read-only, secret-redacting phone-access diagnostic for APEX Control Center.

Checks every layer between the PC Control Center and a phone on Tailscale without ever
printing tokens, tailnet hostnames, IPs, emails, or full 0x addresses:
  1. Local Control Center server (`127.0.0.1:<port>/api/ping`).
  2. Tailscale daemon state, Serve HTTPS proxy target, DNS match with `remote.json`, and peer OS/online summary.
  3. HTTPS TLS certificate validity and asset delivery (`/api/ping`, `/sw.js`, `/manifest.webmanifest`, `/v2/app.js`).
  4. Service worker `/v2/` asset caching readiness.

Run: `python -m apex.app.phone_diag [--json]`
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from . import kill_status as KS
from . import remote as R

_RE_TOKEN = re.compile(r"([?&]t=)[A-Za-z0-9_-]+")
_RE_HOST = re.compile(r"[A-Za-z0-9_.-]+\.ts\.net", re.IGNORECASE)
_RE_ADDR = re.compile(r"0x[0-9a-fA-F]{16,}")
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_RE_TG_URL_TOK = re.compile(r"/bot[0-9]{6,14}:[A-Za-z0-9_-]{16,80}/")
_RE_TG_TOK = re.compile(r"\b[0-9]{6,14}:[A-Za-z0-9_-]{20,80}\b")
_RE_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)


def redact(text: str) -> str:
    """Strip tokens, Telegram bot tokens, Bearer tokens, tailnet hostnames, emails, and long hex addresses."""
    s = str(text or "")
    s = _RE_TG_URL_TOK.sub("/botREDACTED/", s)
    s = _RE_TG_TOK.sub("<TG_TOKEN_REDACTED>", s)
    s = _RE_BEARER.sub("Bearer REDACTED", s)
    s = _RE_TOKEN.sub(r"\1REDACTED", s)
    s = _RE_HOST.sub("<TAILNET_HOST>", s)
    s = _RE_EMAIL.sub("<EMAIL>", s)
    s = _RE_ADDR.sub("0xREDACTED", s)
    return s


def summarize_peers(ts_status: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return strictly redacted peer reachability rows (OS, online, active, last_seen, expired)."""
    peers = ts_status.get("Peer") or {}
    out: List[Dict[str, Any]] = []
    for p in peers.values():
        if not isinstance(p, dict):
            continue
        out.append({
            "os": str(p.get("OS") or "unknown"),
            "online": bool(p.get("Online")),
            "active": bool(p.get("Active")),
            "last_seen": p.get("LastSeen") if not p.get("Online") else None,
            "expired": bool(p.get("Expired")),
        })
    out.sort(key=lambda r: (not r["online"], r["os"]))
    return out


def check_local_server(port: Optional[int] = None, timeout: float = 5.0) -> Dict[str, Any]:
    p = port if port is not None else R._port()
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{p}/api/ping", timeout=timeout) as r:
            body = json.loads(r.read().decode("utf-8"))
        return {
            "ok": body.get("app") == "apex-control-center",
            "port": p,
            "ms": int((time.monotonic() - t0) * 1000),
            "started": body.get("started"),
            "code_changed_since_start": bool(body.get("code_changed_since_start")),
            "last_error": body.get("last_error"),
        }
    except Exception as e:
        return {"ok": False, "port": p, "error": redact(f"{type(e).__name__}: {e}")[:200]}


def check_https_cert(host: str, timeout: float = 8.0) -> Dict[str, Any]:
    try:
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(socket.socket(), server_hostname=host) as s:
            s.settimeout(timeout)
            s.connect((host, 443))
            cert = s.getpeercert() or {}
            cipher = s.cipher()[0] if s.cipher() else None
        return {
            "ok": True,
            "not_before": cert.get("notBefore"),
            "not_after": cert.get("notAfter"),
            "cipher": cipher,
        }
    except Exception as e:
        return {"ok": False, "error": redact(f"{type(e).__name__}: {e}")[:200]}


def check_https_assets(host: str, paths: Optional[List[str]] = None, timeout: float = 8.0) -> Dict[str, Any]:
    targets = paths or ["/api/ping", "/sw.js", "/manifest.webmanifest", "/v2/app.js", "/v2/app.css", "/v2/live.js"]
    ctx = ssl.create_default_context()
    results: Dict[str, Any] = {}
    all_ok = True
    for path in targets:
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(f"https://{host}{path}", timeout=timeout, context=ctx) as r:
                nbytes = len(r.read())
            ok = r.status == 200 and nbytes > 0
            results[path] = {"ok": ok, "status": r.status, "bytes": nbytes, "ms": int((time.monotonic() - t0) * 1000)}
            all_ok = all_ok and ok
        except Exception as e:
            all_ok = False
            results[path] = {"ok": False, "error": redact(f"{type(e).__name__}: {e}")[:160]}
    return {"ok": all_ok, "assets": results}


def check_sw_v2_support(sw_path: Optional[Path] = None) -> Dict[str, Any]:
    p = sw_path or (Path(__file__).resolve().parent / "static" / "sw.js")
    if not p.is_file():
        return {"ok": False, "error": "sw.js missing"}
    txt = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'const\s+SHELL\s*=\s*"([^"]+)"', txt)
    caches_v2 = 'startsWith("/v2/")' in txt
    return {"ok": caches_v2, "shell": m.group(1) if m else None, "caches_v2": caches_v2}


def check_kill_switch_bridge(
    root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Read-only, secret-redacting check of unified kill-switch state and Telegram kill bridge posture."""
    repo_root = Path(root) if root is not None else Path(__file__).resolve().parents[2]
    snap = KS.snapshot(repo_root)
    uni = snap.get("unified") or {}
    from apex.ops.telegram_kill_bridge import BridgeConfig

    cfg = BridgeConfig.from_env(repo_root, env=env)
    hb_path = repo_root / "state" / "paper" / "telegram_killswitch" / "heartbeat.json"
    hb_ok = None
    hb_utc = None
    try:
        if hb_path.is_file() and not hb_path.is_symlink():
            hb_doc = json.loads(hb_path.read_text(encoding="utf-8"))
            if isinstance(hb_doc, dict):
                hb_ok = bool(hb_doc.get("last_poll_ok"))
                raw_utc = hb_doc.get("updated_at_utc")
                hb_utc = str(raw_utc)[:40] if isinstance(raw_utc, str) else None
    except Exception:
        hb_ok = False

    return {
        "ok": not bool(uni.get("fail_closed_unknown")) and uni.get("overall_severity") != "critical",
        "overall_severity": uni.get("overall_severity", "unknown"),
        "fail_closed_unknown": bool(uni.get("fail_closed_unknown")),
        "unknown_targets": list(uni.get("unknown_targets") or []),
        "global_halt_active": bool(uni.get("global_halt_active")),
        "zero_cap_bots_total": int(uni.get("zero_cap_bots_total", 11)),
        "zero_cap_bots_halted": int(uni.get("zero_cap_bots_halted", 0)),
        "zero_cap_bots_unknown": int(uni.get("zero_cap_bots_unknown", 0)),
        "mainnet_armed": bool((snap.get("mainnet") or {}).get("armed")),
        "carry_exec_state": (snap.get("carry_exec") or {}).get("state", "unknown"),
        "telegram_bridge": cfg.sanitized_summary(),
        "telegram_heartbeat": {"present": hb_ok is not None, "last_poll_ok": hb_ok, "updated_at_utc": hb_utc},
    }


def diagnose(
    *,
    ts_runner: Optional[Callable[[List[str], float], subprocess.CompletedProcess]] = None,
    skip_network: bool = False,
    root: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Run all read-only phone-access checks and return a strictly redacted diagnostic report."""
    local = {"ok": None, "skipped": True} if skip_network else check_local_server()
    ts_info = R.tailscale()
    hs = R.hosts()
    dns = (ts_info.get("dns") or "").lower()
    dns_match = bool(dns and dns in hs)

    peers: List[Dict[str, Any]] = []
    ts_health: List[str] = []
    if ts_info.get("installed"):
        try:
            runner = ts_runner or R._ts
            raw = runner(["status", "--json"], 8).stdout or "{}"
            st = json.loads(raw)
            peers = summarize_peers(st)
            ts_health = [redact(x) for x in (st.get("Health") or [])]
        except Exception:
            pass

    cert: Dict[str, Any] = {"ok": None, "skipped": True}
    https_assets: Dict[str, Any] = {"ok": None, "skipped": True}
    if not skip_network and hs:
        cert = check_https_cert(hs[0])
        https_assets = check_https_assets(hs[0])

    sw = check_sw_v2_support()
    kill_bridge = check_kill_switch_bridge(root=root, env=env)

    issues: List[str] = []
    if local.get("ok") is False:
        issues.append("Local Control Center server is not answering on 127.0.0.1")
    if not ts_info.get("installed"):
        issues.append("Tailscale is not installed on this PC")
    elif ts_info.get("state") != "Running":
        issues.append(f"Tailscale backend state is {ts_info.get('state')!r} (expected 'Running')")
    if not ts_info.get("serving"):
        issues.append("tailscale serve is not forwarding HTTPS to the local Control Center port")
    if not hs:
        issues.append("Phone access is turned off in state/app/remote.json")
    elif not dns_match:
        issues.append("Tailscale DNS name does not match state/app/remote.json")
    if peers and not any(p["online"] and p["os"].lower() in ("ios", "android") for p in peers):
        issues.append("No mobile (iOS/Android) Tailscale peer is currently online")
    if any(not p["online"] and p["os"].lower() in ("ios", "android") for p in peers):
        issues.append("At least one mobile Tailscale peer is offline (check Tailscale VPN toggle on phone)")
    if cert.get("ok") is False:
        issues.append(f"HTTPS certificate check failed: {cert.get('error')}")
    if https_assets.get("ok") is False:
        issues.append("One or more HTTPS assets failed to load over Tailscale Serve")
    if not sw.get("caches_v2"):
        issues.append("Service worker sw.js does not cache /v2/ assets")
    if kill_bridge.get("fail_closed_unknown"):
        issues.append(f"Kill-switch state has fail-closed unknown target(s): {', '.join(kill_bridge['unknown_targets'][:4])}")

    return {
        "ok": len([i for i in issues if "At least one mobile" not in i]) == 0,
        "local": local,
        "tailscale": {
            "installed": bool(ts_info.get("installed")),
            "state": ts_info.get("state"),
            "serving": bool(ts_info.get("serving")),
            "remote_on": bool(hs),
            "dns_matches_remote": dns_match,
            "health": ts_health,
            "peers": peers,
        },
        "tls": cert,
        "https_assets": https_assets,
        "sw": sw,
        "kill_bridge": kill_bridge,
        "issues": issues,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only phone-access diagnostic for APEX Control Center")
    ap.add_argument("--json", action="store_true", help="print raw JSON report")
    ap.add_argument("--offline", action="store_true", help="skip local/HTTPS network checks")
    args = ap.parse_args(argv)
    rep = diagnose(skip_network=args.offline)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"Phone access overall OK: {rep['ok']}")
        print(f"  Local server : {rep['local']}")
        print(f"  Tailscale    : state={rep['tailscale']['state']} serving={rep['tailscale']['serving']} remote_on={rep['tailscale']['remote_on']} dns_match={rep['tailscale']['dns_matches_remote']}")
        print(f"  Peers        : {rep['tailscale']['peers']}")
        print(f"  TLS cert     : {rep['tls']}")
        print(f"  SW v2 cache  : {rep['sw']}")
        if rep["issues"]:
            print("  Issues:")
            for item in rep["issues"]:
                print(f"    - {item}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
