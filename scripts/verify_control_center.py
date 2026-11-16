"""End-to-end check of every Control Center control against a sandbox copy of the real state.

Run from the checkout root: python scripts/verify_control_center.py [sandbox-dir]   (default state/app/verify_sandbox)
The Control Center's Services page runs it as the job "Verify every control (sandbox)".
The real state/ is only read (copied); every write goes to the sandbox. The system's own code then reads what the app wrote:
apex.live.control executes the inbox commands, stack_testnet.gear reads the gear, fast_watch.check sees FLATTEN and REFUSED,
and hl_core_exec.cycle (paper venue, sandbox folder, offline prices) obeys HALT and FLATTEN.
"""
import json
import shutil
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import os
os.chdir(Path(__file__).resolve().parents[1])
sys.path.insert(0, ".")
from apex import singleton
singleton.held = lambda n, root=None: None            # never probe the PC's live loop locks from here
from apex.app import controls as C, data as D, server as S

SBX = Path(sys.argv[1] if len(sys.argv) > 1 else "state/app/verify_sandbox").resolve()
REAL = Path("state")
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


# ------------------------------------------------------------------------------------------------ sandbox
if SBX.exists():
    shutil.rmtree(SBX)
st = SBX / "state"
ign = shutil.ignore_patterns("run.ps1", "*.log", "journal.jsonl.lock")
shutil.copytree(REAL / "hl_core_exec", st / "hl_core_exec", ignore=ign)
shutil.copytree(REAL / "testnet", st / "testnet", ignore=ign)
for b in ("fund", "crypto_book"):
    (st / b / "control" / "commands" / "done").mkdir(parents=True)
    for f in ("health.json", "state.json", "paper_venue.json", "paper.json"):
        if (REAL / b / f).exists():
            shutil.copy2(REAL / b / f, st / b / f)
D.ROOT, D.STATE, D.EXEC, D.TESTNET, D.APP = SBX, st, st / "hl_core_exec", st / "testnet", st / "app"
D.BOOKS = {"fund": st / "fund", "crypto_book": st / "crypto_book"}
C.AUDIT, C.JOBS_DIR = st / "app" / "audit.jsonl", st / "app" / "jobs"
active = D._first_line(st / "testnet" / "runner.txt")
check("sandbox has no testnet key file", not (st / "testnet" / "run.ps1").exists())

# ------------------------------------------------------------------------------------------------ the real server, over HTTP
TOK = "v" * 40
srv = S.App(("127.0.0.1", 0), TOK)
srv.port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()


def post(action, **params):
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}/api/control", method="POST", data=json.dumps({"action": action, "params": params}).encode(),
                                 headers={"Host": f"127.0.0.1:{srv.port}", "X-APEX-Token": TOK, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


E = st / "hl_core_exec"
for r in D.runner_names():
    for name in (r, r + "/testnet") if (E / r / "testnet").is_dir() else (r,):
        d = D.runner_dir(name)
        check(f"halt {name}", post("runner.halt", target=name, value=True)["ok"] and (d / "HALT").exists())
        check(f"resume {name}", post("runner.halt", target=name, value=False)["ok"] and not (d / "HALT").exists())
        check(f"flatten {name} refused without phrase", not post("runner.flatten", target=name, value=True)["ok"] and not (d / "FLATTEN").exists())
        check(f"flatten {name}", post("runner.flatten", target=name, value=True, confirm=f"FLATTEN {name}")["ok"] and (d / "FLATTEN").exists())
        check(f"lift flatten {name}", post("runner.flatten", target=name, value=False)["ok"] and not (d / "FLATTEN").exists())

T = st / "testnet"
from apex.live import stack_testnet as tn
for g in (1, 2.5, 5):
    check(f"gear {g} read back by stack_testnet.gear()", post("testnet.gear", value=g)["ok"] and tn.gear(T / "gear.txt") == g)
check("gear 6 refused", not post("testnet.gear", value=6)["ok"] and tn.gear(T / "gear.txt") == 5)
check("force", post("testnet.force")["ok"] and (T / "FORCE").exists())
check("cancel force", post("testnet.cancel_flag", value="FORCE")["ok"] and not (T / "FORCE").exists())
check("restart", post("testnet.restart")["ok"] and (T / "RESTART").exists())
check("cancel restart", post("testnet.cancel_flag", value="RESTART")["ok"] and not (T / "RESTART").exists())
other = next(r for r in D.TESTNET_RUNNERS if r != active)
check("switch runner refused without phrase", not post("testnet.runner", value=other)["ok"])
check(f"switch runner to {other}", post("testnet.runner", value=other, confirm=f"SWITCH {other}")["ok"] and D._first_line(T / "runner.txt") == other)
check(f"switch back to {active}", post("testnet.runner", value=active, confirm=f"SWITCH {active}")["ok"] and D._first_line(T / "runner.txt") == active)
check("runner.txt backups kept", len(list(T.glob("runner.txt.bak_2*"))) >= 2)

# REFUSED: the watch holds while it exists, the app moves it aside, the watch no longer holds
from apex.live import fast_watch as fw
ref = E / active / "testnet" / "REFUSED"
ref.write_text("2026-11-16 sandbox: account is not what this runner left\n", encoding="utf-8")
held = fw.check(active, testnet=True, state=E / active, mids={}, act=lambda *a: {}, rates_fn=lambda: {})
check("fast_watch holds the testnet copy while REFUSED exists", held.get("status") == "held", held.get("reason", ""))
check("clear refusal refused without phrase", not post("testnet.clear_refused", target=active)["ok"] and ref.exists())
check("clear refusal", post("testnet.clear_refused", target=active, confirm=f"CLEAR {active}")["ok"] and not ref.exists() and list(ref.parent.glob("REFUSED.cleared_*")))

# FLATTEN written by the app makes the system's 5-minute watch fire a limits pass
venue = json.loads((E / "stack_max" / "paper_venue.json").read_text(encoding="utf-8"))
mids = {k: v for k, v in venue["px"].items() if not k.startswith("#")}
fired = []
post("runner.flatten", target="stack_max", value=True, confirm="FLATTEN stack_max")
out = fw.check("stack_max", state=E / "stack_max", mids=mids, act=lambda *a: fired.append(a) or {"status": "flattened"}, rates_fn=lambda: {}, modes={})
check("fast_watch sees the app's FLATTEN and fires", "operator flatten" in out.get("reasons", []) and fired, str(out.get("reasons")))
post("runner.flatten", target="stack_max", value=False)
fired.clear()
out = fw.check("stack_max", state=E / "stack_max", mids=mids, act=lambda *a: fired.append(a) or {}, rates_fn=lambda: {}, modes={})
check("without FLATTEN the watch does not name an operator flatten", "operator flatten" not in out.get("reasons", []), str(out.get("reasons")))

# HALT and FLATTEN obeyed by the executor itself (hl_core_exec.cycle, paper venue in the sandbox, offline prices)
from apex.live import hl_core_exec as hx
from apex.desk.execution import PaperVenue
pdir = E / "paper"
pv = json.loads((pdir / "paper_venue.json").read_text(encoding="utf-8"))
pmids = {k: v for k, v in pv["px"].items() if not k.startswith("#")}
targets = hx.read_targets()
now = pd.Timestamp.now(tz="UTC").tz_localize(None)
post("runner.halt", target="paper", value=True)
rec = hx.cycle(PaperVenue(pdir, lambda: pmids, equity=hx.PAPER_EQUITY), hx.PaperSpot(pdir), targets, pdir, now, tag="-verify")
check("executor holds under the app's HALT (no orders)", rec.get("reason") == "operator_paused" and not rec.get("orders"), f"{rec.get('status')} {rec.get('reason')}")
post("runner.halt", target="paper", value=False)
post("runner.flatten", target="paper", value=True, confirm="FLATTEN paper")
rec = hx.cycle(PaperVenue(pdir, lambda: pmids, equity=hx.PAPER_EQUITY), hx.PaperSpot(pdir), targets, pdir, now, tag="-verify2")
check("executor flattens under the app's FLATTEN", rec.get("status") == "flattened" and rec.get("flatten") is True, f"{rec.get('status')} {rec.get('reason')}")
post("runner.flatten", target="paper", value=False)

# fund and crypto book: every command the page offers, executed by the system's own Control
from apex.live.control import Control
for book in ("fund", "crypto_book"):
    cmds = [{"cmd": "pause"}, {"cmd": "resume"}, {"cmd": "size_multiplier", "value": 0.5}, {"cmd": "circuit_level", "level": 2}, {"cmd": "circuit_reset"},
            {"cmd": "disable_strategy", "strategy": "xs_mom"}, {"cmd": "enable_strategy", "strategy": "xs_mom"}, {"cmd": "disable_strategy", "strategy": "ts_trend"},
            {"cmd": "disable_symbol", "symbol": "DOGE"}, {"cmd": "enable_symbol", "symbol": "DOGE"}, {"cmd": "disable_symbol", "symbol": "SEI"}]
    sent = all(post("book.command", target=book, value=c)["ok"] for c in cmds)
    flat = post("book.command", target=book, value={"cmd": "flatten_all"}, confirm=f"FLATTEN {book}")
    ctl = Control(st / book / "control", SimpleNamespace())
    flattened = []
    ctl.actions["flatten_all"] = lambda why: flattened.append(why) or "flattened"
    done = ctl.poll_inbox()
    s = ctl.state
    check(f"{book}: {len(cmds) + 1} commands queued", sent and flat["ok"])
    check(f"{book}: all executed by apex.live.control", len(done) == len(cmds) + 1 and all(x["ok"] for x in done), json.dumps([x for x in done if not x["ok"]])[:200])
    check(f"{book}: resulting state", (not s.paused) and s.size_multiplier == 0.5 and s.level == 0 and s.disabled_strategies == {"ts_trend"} and s.disabled_symbols == {"SEI"} and flattened,
          json.dumps(s.to_json()))

# readers on the sandbox after all of it, and the audit trail
for path in ("/api/overview", "/api/testnet", "/api/book?name=fund", "/api/book?name=crypto_book", "/api/audit", "/api/controls"):
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}{path}", headers={"Host": f"127.0.0.1:{srv.port}", "X-APEX-Token": TOK})
    with urllib.request.urlopen(req, timeout=60) as r:
        check(f"GET {path}", r.status == 200)
aud = C.audit_tail(1000)
check("every call is in the audit log", len(aud) >= sum(1 for n, *_ in results) // 2, f"{len(aud)} entries")
check("refusals are logged too", any(not a["ok"] for a in aud))
check("no confirmation phrase is stored", not any("confirm" in (a.get("params") or {}) for a in aud))
srv.shutdown()
bad = [r for r in results if not r[1]]
print(f"\n{len(results) - len(bad)} of {len(results)} checks passed")
sys.exit(1 if bad else 0)
