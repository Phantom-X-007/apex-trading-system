"""Phone access for the Control Center (HL_EDGE section 83).

The server still listens on 127.0.0.1 only. Phones reach it through Tailscale: `tailscale serve` on this PC answers
https://<this-pc>.<tailnet>.ts.net/ inside the owner's private network and passes each request to the local server, so
nothing is open to the internet and only devices the owner lets into the tailnet can connect at all.

Three kinds of link get past the lock:
- the owner link (state/app/token): every page and every control, as on the PC;
- team links (state/app/viewers.json), one per person: every page, no controls. The server refuses their posts, so a
  team link cannot switch a strategy, approve a share or arm, halt or flatten mainnet whatever the page shows;
- licensed seats (state/app/viewers.json, role "licensed" / edition "terminal", Wave 42-F): the commercial APEX TERMINAL.
  The server answers them the public market routes only, scrubbed on the wire (server.py for_licensed), and refuses every post.
A team link is revoked by deleting it in the app; the next request with it gets the lock page.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

from . import data as D

REMOTE = D.APP / "remote.json"          # {"hosts": ["apex-pc.tail1234.ts.net"], "on": true}
VIEWERS = D.APP / "viewers.json"        # {"viewers": [{"id", "name", "token", "created"}]}
WIN_TS = Path(r"C:\Program Files\Tailscale\tailscale.exe")
_cache: dict = {}


def _load(p: Path) -> dict:
    try:
        m = p.stat().st_mtime
    except OSError:
        return {}
    hit = _cache.get(p)
    if hit and hit[0] == m:
        return hit[1]
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        v = {}
    _cache[p] = (m, v)
    return v


def _save(p: Path, v: dict) -> None:
    """Atomic write enforcing 0o600 on POSIX before replace (Audit M-07; safe fallback on Windows)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{secrets.token_hex(4)}.tmp")
    body = json.dumps(v, indent=1)
    try:
        if os.name == "posix":
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
        else:
            tmp.write_text(body, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, p)
        _cache.pop(p, None)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ------------------------------------------------------------------------------------------------ who is asking
def hosts() -> List[str]:
    """Extra host names the server answers to: the tailnet name, while phone access is on."""
    r = _load(REMOTE)
    return [h.lower() for h in (r.get("hosts") or [])] if r.get("on") else []


def viewers() -> List[dict]:
    return list(_load(VIEWERS).get("viewers") or [])


def role(tok: str, owner: str) -> Optional[str]:
    """'owner', 'viewer' or None, compared in constant time."""
    if not tok:
        return None
    if hmac.compare_digest(tok.encode(), owner.encode()):
        return "owner"
    for v in viewers():
        if hmac.compare_digest(tok.encode(), str(v.get("token", "")).encode()):
            return "viewer"
    return None


def viewer_name(tok: str) -> Optional[str]:
    for v in viewers():
        if hmac.compare_digest(tok.encode(), str(v.get("token", "")).encode()):
            return v.get("name")
    return None


# ------------------------------------------------------------------------------------------------ team links
# Wave 42-F: a link is either a team link ("viewer", every page, no controls) or a commercial APEX TERMINAL seat ("licensed",
# edition "terminal"). server.py's Wave 42-A wire firewall reads the record's role / edition on every request: a licensed seat gets
# the public market routes only, each through for_licensed(), and can never act. A plain team link's record is exactly as before.
LINK_ROLES = ("viewer", "licensed")
LICENSED_EDITION = "terminal"
TEAM_EDITION = "prime"                  # what the Wave 43-C Seat Manager sends for a team seat: a plain team link, stored as before


def _link_kind(v: dict) -> tuple:
    """('licensed', 'terminal') when the record is a licensed seat (role "licensed" or edition "terminal", as server.py reads it),
    else ('viewer', None)."""
    role = str(v.get("role") or "").strip().lower()
    edition = str(v.get("edition") or "").strip().lower()
    if role == "licensed" or edition == LICENSED_EDITION:
        return "licensed", LICENSED_EDITION
    return "viewer", None


def add_viewer(name: str, *, role: str = "viewer", edition: Optional[str] = None) -> dict:
    """Issue a link. ``role="viewer"`` (the default, or with ``edition="prime"`` as the Wave 43-C Seat Manager sends it) is the team
    link exactly as before; ``role="licensed"`` or ``edition="terminal"`` issues a commercial APEX TERMINAL seat (stored as role
    "licensed", edition "terminal"). Anything else, a licensed seat asking for the prime edition included, is refused (ValueError)
    before viewers.json is touched."""
    if not isinstance(role, str) or role.strip().lower() not in LINK_ROLES:
        raise ValueError(f"role must be one of {', '.join(LINK_ROLES)}")
    kind = role.strip().lower()
    if edition is not None:
        ed = edition.strip().lower() if isinstance(edition, str) else None
        if ed == LICENSED_EDITION:
            kind = "licensed"
        elif ed != TEAM_EDITION or kind == "licensed":
            raise ValueError(f"edition must be {LICENSED_EDITION!r} (the licensed APEX TERMINAL), {TEAM_EDITION!r} for a team link, "
                             "or left out")
    name = " ".join(str(name or "").split())[:40]
    if not name:
        raise ValueError("give the team member a name")
    vs = viewers()
    if any(v.get("name", "").lower() == name.lower() for v in vs):
        raise ValueError(f"{name} already has a link: remove it first to make a new one")
    v = {"id": secrets.token_hex(4), "name": name, "token": secrets.token_urlsafe(32), "created": D.iso_now()}
    if kind == "licensed":
        v.update(role="licensed", edition=LICENSED_EDITION)
    _save(VIEWERS, {"viewers": vs + [v]})
    out = {"id": v["id"], "name": name}
    if kind == "licensed":
        out.update(role="licensed", edition=LICENSED_EDITION)
    return out


def list_viewers() -> List[dict]:
    """Every link without its token: id, name, created, role ("viewer" | "licensed") and edition ("terminal" | None)."""
    out = []
    for v in viewers():
        kind, edition = _link_kind(v)
        out.append({"id": v.get("id"), "name": v.get("name"), "created": v.get("created"), "role": kind, "edition": edition})
    return out


def remove_viewer(vid: str) -> dict:
    vs = viewers()
    keep = [v for v in vs if v.get("id") != vid]
    if len(keep) == len(vs):
        raise KeyError(f"no team link {vid!r}")
    _save(VIEWERS, {"viewers": keep})
    return {"removed": vid}


# ------------------------------------------------------------------------------------------------ Tailscale
def tailscale_exe() -> Optional[str]:
    found = shutil.which("tailscale")
    if found:
        return found
    return str(WIN_TS) if WIN_TS.exists() else None


def _ts(args: List[str], timeout: float = 15) -> subprocess.CompletedProcess:
    exe = tailscale_exe()
    if not exe:
        raise FileNotFoundError("Tailscale is not installed on this PC")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, creationflags=flags)


def tailscale() -> dict:
    """What the Phones page needs to know: installed, signed in, this PC's tailnet name, whether the app is being served."""
    out = {"installed": bool(tailscale_exe()), "state": None, "dns": None, "user": None, "serving": False}
    if not out["installed"]:
        return out
    try:
        st = json.loads(_ts(["status", "--json"], 8).stdout or "{}")
        out["state"] = st.get("BackendState")
        me = st.get("Self") or {}
        out["dns"] = (me.get("DNSName") or "").rstrip(".") or None
        uid = str(me.get("UserID", ""))
        out["user"] = ((st.get("User") or {}).get(uid) or {}).get("LoginName")
    except (OSError, ValueError, subprocess.SubprocessError):
        return out
    try:
        sv = _ts(["serve", "status", "--json"], 8).stdout or "{}"
        out["serving"] = f"127.0.0.1:{_port()}" in sv or f"localhost:{_port()}" in sv
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def _port() -> int:
    return int(os.environ.get("APEX_APP_PORT", "8765"))


def enable() -> dict:
    """Serve the app on this PC's tailnet address (https, inside the tailnet only, never Funnel) and answer to that name."""
    ts = tailscale()
    if not ts["installed"]:
        raise RuntimeError("install Tailscale on this PC first (tailscale.com/download), then sign in")
    if ts["state"] != "Running" or not ts["dns"]:
        raise RuntimeError("Tailscale is installed but not signed in: open Tailscale from the tray and log in")
    try:
        r = _ts(["serve", "--bg", f"http://127.0.0.1:{_port()}"], 25)
        said, ok = (r.stdout or "") + (r.stderr or ""), r.returncode == 0
    except subprocess.TimeoutExpired as e:        # Tailscale waits while the owner has not yet allowed Serve (and HTTPS) on the tailnet
        said, ok = _text(e.stdout) + _text(e.stderr), False
    if not ok:
        url = (re.findall(r"https://login\.tailscale\.com/\S+", said) or [None])[0]
        _save(REMOTE, {**_load(REMOTE), "on": False, "needs": url, "said": said.strip()[-400:], "at": D.iso_now()})
        if url:
            raise RuntimeError("Tailscale needs your OK once: open the link on the Phones page, click Enable, then press Turn on phone access again")
        raise RuntimeError("tailscale serve failed: " + said.strip()[:300])
    _save(REMOTE, {"on": True, "hosts": [ts["dns"]], "since": D.iso_now()})
    return {"url": f"https://{ts['dns']}/", "note": f"phone access on at https://{ts['dns']}/"}


def _text(b) -> str:
    return b.decode("utf-8", "replace") if isinstance(b, bytes) else (b or "")


def disable() -> dict:
    cur = _load(REMOTE)
    _save(REMOTE, {**cur, "on": False, "off_since": D.iso_now()})       # the server stops answering the tailnet name at once
    try:
        _ts(["serve", "--https=443", "off"], 30)
    except (OSError, subprocess.SubprocessError):
        pass
    return {"note": "phone access off: the tailnet address no longer reaches the app"}


# ------------------------------------------------------------------------------------------------ the owner's page
def links_url(tok: str) -> Optional[str]:
    hs = hosts()
    return f"https://{hs[0]}/v2/?t={tok}" if hs else None


def qr_svg(text: str) -> Optional[str]:
    """A QR code to scan from the PC screen with a phone camera, as svg; None when no QR library is installed."""
    try:
        import segno
        import io
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="svg", scale=4, border=2, dark="#000", light="#fff", xmldecl=False, svgns=True)
        return buf.getvalue().decode("utf-8")
    except ImportError:
        pass
    try:
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
        import io
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue().decode("utf-8")
    except ImportError:
        return None


def page(owner_token: str) -> dict:
    """Everything the Phones page shows. Owner only: it carries the links."""
    ts = tailscale()
    on = bool(_load(REMOTE).get("on"))
    out = {"tailscale": ts, "on": on, "host": (hosts() or [None])[0], "qr": True, "viewers": [], "needs": None if on else _load(REMOTE).get("needs")}
    me = links_url(owner_token)
    out["owner"] = {"url": me, "qr": qr_svg(me) if me else None} if me else None
    for v in viewers():
        u = links_url(v["token"])
        kind, edition = _link_kind(v)
        out["viewers"].append({"id": v["id"], "name": v["name"], "created": v.get("created"), "role": kind, "edition": edition,
                               "url": u, "qr": qr_svg(u) if u else None})
    out["qr"] = qr_svg("apex") is not None
    out["check"] = self_check() if on else None
    from apex import alert_config as AC
    ac = AC.load()
    url = AC.alert_url()
    out["alerts"] = {"url": url or None, "topic": ac.get("topic"), "qr": qr_svg(url) if url else None, "daily": ac.get("daily", True),
                     "last_daily": ac.get("last_daily"), "heartbeat_url": ac.get("heartbeat_url") or "", "env": bool(os.environ.get("APEX_ALERT_URL"))}
    return out


def self_check() -> dict:
    """Fetch this app through its own tailnet address, as a phone would: proves the name, the certificate and the forward."""
    hs = hosts()
    if not hs:
        return {"ok": False, "why": "phone access is off"}
    import ssl
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://{hs[0]}/api/ping", timeout=8, context=ssl.create_default_context()) as r:
            body = json.loads(r.read().decode("utf-8"))
        return {"ok": body.get("app") == "apex-control-center", "why": "reached the app over https"}
    except Exception as e:
        return {"ok": False, "why": f"{type(e).__name__}: {str(e)[:200]}"}
