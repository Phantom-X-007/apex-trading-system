"""Live call logger: click Long / Short / Close the moment you would act; APEX records it and keeps score.

Run:  python scripts/call_logger.py      then open http://127.0.0.1:8800
Every click is stamped with UTC time and the live Hyperliquid mid price (public API, no account, no orders).
state/calls.jsonl holds the raw log. The page shows each call's result since entry, at 15 / 60 / 240 minutes,
and at your own Close, net of a 13 bp round trip, so your real-time judgement gets an honest,
hindsight-free track record. Paper only: nothing is ever sent to an exchange.
"""
import json
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "state" / "calls.jsonl"
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI", "ADA", "HYPE", "WIF"]
COST_BP = 13.0
HL = "https://api.hyperliquid.xyz/info"


def hl(body):
    req = urllib.request.Request(HL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def mids():
    m = hl({"type": "allMids"})
    return {c: float(m[c]) for c in COINS if c in m}


def price_at(coin, t_ms):
    rows = hl({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1m", "startTime": t_ms, "endTime": t_ms + 60_000}})
    return float(rows[0]["c"]) if rows else None


def calls():
    if not LOG.exists():
        return []
    return [json.loads(x) for x in LOG.read_text(encoding="utf-8").splitlines() if x.strip()]


def log(rec):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def scored():
    rows, now = [], time.time() * 1000
    evs = calls()
    opens = [e for e in evs if e["action"] in ("long", "short")]
    for e in opens:
        side = 1 if e["action"] == "long" else -1
        r = {"time": e["iso"], "coin": e["coin"], "side": e["action"], "entry": e["px"]}
        for m in (15, 60, 240):
            t = e["t"] + m * 60_000
            if t < now - 60_000:
                p = e.setdefault("cache", {}).get(str(m)) or price_at(e["coin"], int(t))
                r[f"{m}m"] = round(side * (p / e["px"] - 1) * 1e4 - COST_BP, 1) if p else None
        close = next((x for x in evs if x["action"] == "close" and x["coin"] == e["coin"] and x["t"] > e["t"]), None)
        if close:
            r["your_exit"] = round(side * (close["px"] / e["px"] - 1) * 1e4 - COST_BP, 1)
            r["held_min"] = round((close["t"] - e["t"]) / 60_000, 1)
        rows.append(r)
    return rows


PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>APEX Call Logger</title><style>
:root{--bg:#0f1115;--fg:#e6e6e6;--mut:#8a8f98;--card:#181b22;--g:#2fbf71;--r:#e5534b;--b:#3b82f6}
body{background:var(--bg);color:var(--fg);font:14px system-ui;margin:0;padding:16px}
h1{font-size:18px;margin:0 0 4px}.mut{color:var(--mut)}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin:12px 0}
.c{background:var(--card);border-radius:8px;padding:8px}.c b{display:block;margin-bottom:6px}
button{border:0;border-radius:6px;padding:6px 8px;margin:2px;color:#fff;cursor:pointer;font-weight:600}
.L{background:var(--g)}.S{background:var(--r)}.X{background:#555}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}td,th{padding:4px 6px;border-bottom:1px solid #2a2e37;text-align:right}
th:first-child,td:first-child{text-align:left}.pos{color:var(--g)}.neg{color:var(--r)}#sum{margin:8px 0;font-weight:600}
</style></head><body><h1>APEX call logger</h1><div class="mut">Click the moment you would enter or exit. Live Hyperliquid mids, paper only, 13 bp round trip deducted.</div>
<div class="grid" id="g"></div><div id="sum"></div><div style="overflow-x:auto"><table id="t"></table></div>
<script>
const coins=%COINS%;
g.innerHTML=coins.map(c=>`<div class="c"><b>${c}</b><button class="L" onclick="act('long','${c}')">Long</button><button class="S" onclick="act('short','${c}')">Short</button><button class="X" onclick="act('close','${c}')">Close</button></div>`).join('');
async function act(a,c){const r=await fetch('/call',{method:'POST',body:JSON.stringify({action:a,coin:c})});const j=await r.json();
 document.getElementById('sum').textContent=j.ok?`${a.toUpperCase()} ${c} @ ${j.px}`:'error: '+j.error;load()}
const f=v=>v==null?'':`<span class="${v>=0?'pos':'neg'}">${v}</span>`;
async function load(){const r=await (await fetch('/scores')).json();const rows=r.rows;
 t.innerHTML='<tr><th>time (UTC)</th><th>coin</th><th>side</th><th>entry</th><th>15m bp</th><th>60m bp</th><th>240m bp</th><th>your exit bp</th><th>held min</th></tr>'+
 rows.slice().reverse().map(x=>`<tr><td>${x.time}</td><td>${x.coin}</td><td>${x.side}</td><td>${x.entry}</td><td>${f(x['15m'])}</td><td>${f(x['60m'])}</td><td>${f(x['240m'])}</td><td>${f(x.your_exit)}</td><td>${x.held_min??''}</td></tr>`).join('');
 const ex=rows.map(x=>x.your_exit).filter(v=>v!=null);
 if(ex.length)document.getElementById('sum').textContent=`${rows.length} calls | closed ${ex.length} | avg net ${(ex.reduce((a,b)=>a+b,0)/ex.length).toFixed(1)} bp | win ${(100*ex.filter(v=>v>0).length/ex.length).toFixed(0)}%`}
load();setInterval(load,60000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path == "/":
            return self._send(200, PAGE.replace("%COINS%", json.dumps(COINS)), "text/html; charset=utf-8")
        if self.path == "/scores":
            try:
                return self._send(200, {"rows": scored()})
            except Exception as e:
                return self._send(500, {"error": repr(e)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/call":
            return self._send(404, {"error": "not found"})
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0))
            if d.get("action") not in ("long", "short", "close") or d.get("coin") not in COINS:
                return self._send(400, {"ok": False, "error": "bad call"})
            px = mids()[d["coin"]]
            now = datetime.now(timezone.utc)
            log({"t": int(now.timestamp() * 1000), "iso": now.isoformat(timespec="seconds"), "action": d["action"],
                 "coin": d["coin"], "px": px})
            self._send(200, {"ok": True, "px": px})
        except Exception as e:
            self._send(500, {"ok": False, "error": repr(e)})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print("APEX call logger on http://127.0.0.1:8800  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", 8800), H).serve_forever()
