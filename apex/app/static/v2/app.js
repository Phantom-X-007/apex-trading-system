/* APEX Control Center 2.0 — front end. Plain JS, no libraries, no build step and nothing fetched from outside this PC: the page reads
   only the Control Center's own /api/ answers, with the token from the page's meta tag, exactly as the classic page does.
   Rules this file keeps (owner-approved App plan):
   - one switch picks the money (Live / Testnet / Paper) and every page answers for that money only;
   - every figure says where and when it was read; nothing is shown that was not read, and a system with no data says "not connected yet";
   - it opens from the copy kept on this device, then refreshes;
   - it adds no control: the only actions it can send are listed in V2_ACTIONS, each one the classic page already has, with the classic
     page's own confirmation text and typed phrases. */
"use strict";

const meta = (n) => (document.querySelector(`meta[name="${n}"]`) || {}).content || "";
const TOKEN = meta("apex-token");
const ROLE = meta("apex-role") || "owner";
const VIEWER = ROLE === "viewer", WHO = meta("apex-who");
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const view = $("#view");
if (VIEWER) document.body.classList.add("viewer");

/* ------------------------------------------------------------------------------------------ formatting */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const isNum = (v) => typeof v === "number" && isFinite(v);
const DASH = '<span class="faint">–</span>';
function usd(v, d = 0) { return isNum(v) ? (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }) : DASH; }
function susd(v, d = 0) { if (!isNum(v)) return DASH; const s = (v > 0 ? "+" : v < 0 ? "−" : "") + "$" + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }); return `<span class="${v > 0 ? "up" : v < 0 ? "down" : ""}">${s}</span>`; }
function kusd(v) { if (!isNum(v)) return DASH; const a = Math.abs(v), s = v < 0 ? "−$" : "$"; return a >= 1e6 ? s + (a / 1e6).toFixed(2) + "M" : a >= 1e4 ? s + (a / 1e3).toFixed(1) + "k" : s + a.toLocaleString("en-US", { maximumFractionDigits: 0 }); }
function pct(v, d = 2, signed = true) { if (!isNum(v)) return DASH; const s = (signed && v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v * 100).toFixed(d) + "%"; return signed ? `<span class="${v > 0 ? "up" : v < 0 ? "down" : ""}">${s}</span>` : s; }
const upct = (v, d = 1) => (isNum(v) ? (v * 100).toFixed(d) + "%" : DASH);
function num(v, d = 2) { return isNum(v) ? v.toLocaleString("en-US", { maximumFractionDigits: d }) : DASH; }
function qty(v) { if (!isNum(v)) return DASH; const a = Math.abs(v); return v.toLocaleString("en-US", { maximumFractionDigits: a >= 1000 ? 0 : a >= 1 ? 3 : 6 }); }
function px(v) { if (!isNum(v)) return DASH; const a = Math.abs(v); return v.toLocaleString("en-US", { maximumFractionDigits: a >= 100 ? 2 : a >= 1 ? 4 : 6 }); }
function tms(stamp) {                                   // a stamp as epoch ms; a stamp with no zone is UTC, as the server writes them
  if (stamp === null || stamp === undefined || stamp === "") return null;
  if (isNum(stamp)) return stamp > 1e11 ? stamp : stamp * 1000;
  let t = String(stamp).replace(" ", "T");
  if (!/[zZ]|[+-]\d\d:?\d\d$/.test(t)) t += "Z";
  const ms = Date.parse(t);
  return isFinite(ms) ? ms : null;
}
function agoText(ms) {
  if (!isNum(ms)) return "time unknown";
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 60) return Math.round(s) + " s ago";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 172800) return (s / 3600).toFixed(1) + " h ago";
  return (s / 86400).toFixed(1) + " d ago";
}
const ago = (ms) => (isNum(ms) ? `<time data-at="${ms}" title="${esc(new Date(ms).toISOString().replace("T", " ").slice(0, 19))} UTC">${agoText(ms)}</time>` : "time unknown");
function when(stamp) {
  const ms = tms(stamp);
  if (!isNum(ms)) return DASH;
  return `<span title="${esc(String(stamp))} UTC">${new Date(ms).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</span>`;
}
const day = (stamp) => { const ms = tms(stamp); return isNum(ms) ? new Date(ms).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : DASH; };
const tip = (text, t) => `<abbr title="${esc(t)}">${text}</abbr>`;
function pill(text, k = "") { return `<span class="pill ${k}">${esc(text)}</span>`; }
function src(label, at, cached) { return `<span class="src${cached ? " cached" : ""}">${esc(label)} · ${ago(at)}</span>`; }
function nc(what, how) { return `<div class="nc"><b>Not connected yet: ${esc(what)}</b><span class="how">${esc(how)}</span></div>`; }
const rule = (t) => `<span class="chip-rule" title="${esc(t)}">rule</span>`;
function statusPill(s) {
  if (!s) return pill("none");
  const k = /^(ok|traded|watched|flat|resized|exited|running|ready|PASS|done|passes|green)$/i.test(s) ? "ok" : /held|skipped|COLLECTING|waiting|handed|queued|idle/i.test(s) ? "warn" : /flatten|error|refused|fail|bad|not installed|disabled|stopped/i.test(s) ? "bad" : "";
  return pill(s, k);
}
function verdictPill(v) { const k = { CANDIDATE: "ok", PASSED: "ok", FAILED: "bad", COLLECTING: "warn" }[v] || ""; return v ? pill(v, k) : DASH; }
const sidePill = (s) => pill(s === "long" || s === "buy" ? (s === "buy" ? "Buy" : "Long") : s === "sell" ? "Sell" : "Short", s === "long" || s === "buy" ? "long" : "short");

/* ------------------------------------------------------------------------------------------ the copy kept on this device */
const store = {
  get(k, d) { try { const v = localStorage.getItem("apex2." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem("apex2." + k, JSON.stringify(v)); } catch (e) { } },
  del(k) { try { localStorage.removeItem("apex2." + k); } catch (e) { } },
};
const CACHE_MAX = 900000;                                 // characters per answer: larger answers are slimmed or not kept
function slim(k, body) {                                  // what the pages read of the desk; the rest (full history, exports) stays on the PC
  if (!k.startsWith("/api/desk") || !body || typeof body !== "object") return body;
  const acct = (a) => {
    if (!a || typeof a !== "object") return a;
    const o = {};
    for (const [kk, v] of Object.entries(a)) if (!["history", "closed_all", "raw", "transfers"].includes(kk)) o[kk] = v;
    if (Array.isArray(o.closed)) o.closed = o.closed.slice(-60);
    if (Array.isArray(o.feed)) o.feed = o.feed.slice(0, 80);
    if (o.curves) o.curves = { track: o.curves.track };
    return o;
  };
  return { ...body, live: acct(body.live), mainnet: acct(body.mainnet), closed: (body.closed || []).slice(0, 80), trades: (body.trades || []).slice(0, 120),
    curves: {}, full: body.full ? { ok: body.full.ok, error: body.full.error, attribution: body.full.attribution } : body.full,
    benchmark: body.benchmark ? { since: body.benchmark.since, btc: body.benchmark.btc, btc_return: body.benchmark.btc_return } : body.benchmark };
}
function saveCache(k, body) {
  if (VIEWER && /^\/api\/(audit|log)\b/.test(k)) return;
  try {
    const s = JSON.stringify({ at: Date.now(), body: slim(k, body) });
    if (s.length <= CACHE_MAX) localStorage.setItem("apex2.c:" + k, s);
  } catch (e) { }
}
function loadCache() {
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const name = localStorage.key(i);
      if (!name || !name.startsWith("apex2.c:")) continue;
      try { const v = JSON.parse(localStorage.getItem(name)); DATA[name.slice(8)] = { body: v.body, at: v.at, cached: true }; } catch (e) { }
    }
  } catch (e) { }
}

/* ------------------------------------------------------------------------------------------ network: the Control Center's own API only */
const DATA = {}, INFLIGHT = {};
const keyOf = (path, params) => path + (params ? "?" + new URLSearchParams(params).toString() : "");
async function api(path, params) {
  const q = params ? "?" + new URLSearchParams(params).toString() : "";
  const r = await fetch(path + q, { headers: { "X-APEX-Token": TOKEN }, cache: "no-store" });
  const body = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (!r.ok) throw new Error(body.error || `HTTP ${r.status}`);
  return body;
}
async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "X-APEX-Token": TOKEN, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
}
function load(path, params) {
  const k = keyOf(path, params);
  if (INFLIGHT[k]) return INFLIGHT[k];
  const p = api(path, params)
    .then((body) => { DATA[k] = { body, at: Date.now() }; saveCache(k, body); return body; })
    .catch((e) => { DATA[k] = { ...(DATA[k] || {}), err: e.message, errAt: Date.now() }; return null; })
    .finally(() => { delete INFLIGHT[k]; scheduleRender(); });
  INFLIGHT[k] = p;
  return p;
}
const MAX_AGE = { "/api/apex2": 60000, "/api/candles": 60000, "/api/ideas": 120000, "/api/shocks": 60000, "/api/strategies": 60000, "/api/research": 120000, "/api/docs": 300000, "/api/controls": 15000, "/api/portfolio": 30000, "/api/guide": 3600000 };
function ensure(path, params) {                           // ask the PC again when the answer is older than its age limit
  const k = keyOf(path, params), d = DATA[k];
  if (INFLIGHT[k] || document.hidden) return;
  if (d && d.errAt && Date.now() - d.errAt < 15000) return;
  if (!d || d.cached || !d.at || Date.now() - d.at > (MAX_AGE[path] || 20000)) load(path, params);
}
const D = (path, params) => { const d = DATA[keyOf(path, params)]; return d ? d.body : undefined; };
const M = (path, params) => DATA[keyOf(path, params)] || {};
function failNote(path, params, what) {
  const m = M(path, params);
  if (m.body !== undefined) return "";
  if (m.err) return `<div class="err">${esc(what || path)} could not be read: ${esc(m.err)}${/view-only/.test(m.err) ? " (owner only)" : ""}</div>`;
  return `<div class="muted small">Reading ${esc(what || path)}…</div>`;
}

/* ------------------------------------------------------------------------------------------ controls: the classic page's, unchanged */
// The only actions this page can send. Each is in the classic page already, with the same confirmation text and phrase.
const V2_ACTIONS = ["runner.halt", "runner.flatten", "mainnet.halt", "mainnet.flatten", "job.run", "health.refresh"];
const PHRASE = {
  "runner.flatten": (p) => (p.value === true ? `FLATTEN ${p.target}` : null),
  "mainnet.flatten": (p) => (p.value ? "FLATTEN MAINNET" : null),
};
const runnerLabel = (n) => n.endsWith("/testnet") ? `${n.split("/")[0]} · testnet` : n;
function describe(action, p) {
  const t = p.target ? runnerLabel(p.target) : "";
  const dir = p.target ? `state/hl_core_exec/${p.target}/` : "";
  switch (action) {
    case "runner.halt":
      return p.value
        ? { title: `Halt ${t}`, level: "caution", effect: `Creates <code>${dir}HALT</code>. The runner sends no orders at all from its next pass — no entries, no rebalancing, no exits by its own rules. Its drawdown and day-loss flattens still fire.`, ok: "Halt" }
        : { title: `Resume ${t}`, level: "safe", effect: `Removes <code>${dir}HALT</code>. The runner trades to its targets again on its next pass.`, ok: "Resume" };
    case "runner.flatten":
      return p.value
        ? { title: `Flatten ${t}`, level: "danger", effect: `Creates <code>${dir}FLATTEN</code>. The 5-minute watch fires a cycle that closes every position (the hourly pass at the latest), and the runner stays flat while the file exists.${t.includes("testnet") ? " <b>This sends real testnet orders.</b>" : ""}`, ok: "Flatten" }
        : { title: `Lift flatten on ${t}`, level: "caution", effect: `Removes <code>${dir}FLATTEN</code>. The runner rebuilds its book toward its targets on its next scheduled pass.`, ok: "Lift flatten" };
    case "job.run":
      return { title: p._title || `Run ${p.target}`, level: p._level || "safe", effect: esc(p._desc || ""), ok: "Run" };
    case "mainnet.halt":
      return p.value ? { title: "Halt the real-money copy", level: "safe", effect: "Creates <code>state/mainnet/HALT</code>: nothing new is opened until lifted. The 10% / 3% limits are still checked every 5 minutes, and a limit trip or a Flatten still closes positions.", ok: "Halt" }
        : { title: "Lift the mainnet halt", level: "caution", effect: "Removes <code>state/mainnet/HALT</code>; the next pass trades to its targets.", ok: "Lift" };
    case "mainnet.flatten":
      return p.value ? { title: "Flatten the real-money account", level: "danger", effect: "Creates <code>state/mainnet/book/FLATTEN</code>: the next pass (within 5 minutes) <b>closes every position with real orders</b> and holds the book flat while the file exists.", ok: "Flatten" }
        : { title: "Lift the mainnet flatten", level: "caution", effect: "Removes the flatten; the book rebuilds toward its targets at the next full pass.", ok: "Lift" };
    default:
      return { title: action, level: "caution", effect: "", ok: "Confirm" };
  }
}
function confirmDialog(d, phrase) {
  return new Promise((resolve) => {
    const dlg = $("#confirm");
    dlg.className = d.level === "danger" ? "danger" : "";
    $("#cf-title").textContent = d.title;
    $("#cf-body").innerHTML = `<div class="effect">${d.effect}</div><div class="small muted">Recorded in the control log${d.real ? ". <b>This touches the real-money account.</b>" : "."}</div>`;
    $("#cf-ok").textContent = d.ok || "Confirm";
    const wrap = $("#cf-phrase-wrap"), input = $("#cf-input");
    wrap.hidden = !phrase;
    input.value = "";
    $("#cf-phrase").textContent = phrase || "";
    const okBtn = $("#cf-ok");
    const sync = () => { okBtn.disabled = !!phrase && input.value.trim() !== phrase; };
    input.oninput = sync;
    sync();
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? input.value.trim() : null);
    dlg.returnValue = "";
    dlg.showModal();
    (phrase ? input : okBtn).focus();
  });
}
async function control(action, params) {
  if (VIEWER) { toast("View only", "This link can look but not change anything.", true); return { ok: false }; }
  if (!V2_ACTIONS.includes(action)) { toast("Not available here", "Use the classic view for this control.", true); return { ok: false }; }
  const d = { ...describe(action, params), real: /^mainnet\.(arm|approve|flatten|halt)$/.test(action) };
  const phrase = PHRASE[action] ? PHRASE[action](params) : null;
  const typed = await confirmDialog(d, phrase);
  if (typed === null) return null;
  const clean = Object.fromEntries(Object.entries(params).filter(([k]) => !k.startsWith("_")));
  if (phrase) clean.confirm = typed;
  const res = await post("/api/control", { action, params: clean });
  if (res.ok) {
    const r = res.result || {};
    toast(d.title, r.note || (r.file ? `${r.file}: done` : "done"));
  } else toast(`${d.title}: not done`, res.error, true);
  refreshNow();
  return res;
}
const act = (action, params, label, cls = "ghost", extra = "") => VIEWER || !V2_ACTIONS.includes(action) ? "" : `<button class="${cls}" data-act="${action}" data-params='${esc(JSON.stringify(params))}' ${extra}>${label}</button>`;
function toast(title, msg, bad) {
  const el = document.createElement("div");
  el.className = "toast" + (bad ? " bad" : "");
  el.innerHTML = `<b>${esc(title)}</b><span>${esc(msg || "")}</span>`;
  $("#toasts").appendChild(el);
  setTimeout(() => el.remove(), bad ? 9000 : 5000);
}

/* ------------------------------------------------------------------------------------------ small parts */
function tbl(cols, rows, o = {}) {
  if (!rows || !rows.length) return `<div class="muted small">${o.empty || "Nothing to show."}</div>`;
  const head = cols.map((c) => `<th class="${c.n ? "n" : ""}">${c.tip ? tip(esc(c.h), c.tip) : esc(c.h)}</th>`).join("");
  const body = rows.map((r, i) => `<tr${o.click ? ` class="click" tabindex="0" ${o.click(r, i)}` : ""}>${cols.map((c) => `<td class="${c.n ? "n" : ""}">${c.f(r, i)}</td>`).join("")}</tr>`).join("");
  return `<div class="tw"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function kpi(label, value, note, source) { return `<div class="card kpi"><span class="lbl">${label}</span><span class="big">${value}</span>${note ? `<span class="note">${note}</span>` : ""}${source || ""}</div>`; }
function gauge(label, value, limit, fmt, o = {}) {
  const frac = isNum(value) && isNum(limit) && limit > 0 ? Math.max(0, value) / limit : null;
  const w = isNum(frac) ? Math.min(100, frac * 100) : 0;
  if (o.barOnly) return `<div class="bar ${frac >= 1 ? "over" : frac >= 0.7 ? "hi" : ""}" aria-hidden="true"><i style="width:${w}%"></i></div>`;
  return `<div class="gauge"><div class="gl"><span>${label}</span><span class="num">${isNum(value) ? fmt(value) : o.none || "not read"} <span class="muted">/ ${isNum(limit) ? fmt(limit) : "no limit read"}</span>${o.rule ? rule(o.rule) : ""}</span></div>
    <div class="bar ${frac >= 1 ? "over" : frac >= 0.7 ? "hi" : ""}" role="img" aria-label="${esc(label)}: ${isNum(frac) ? Math.round(frac * 100) + "% of its limit" : "unknown"}"><i style="width:${w}%"></i></div>${o.note ? `<span class="small muted">${o.note}</span>` : ""}</div>`;
}
const line = (a, b) => `<div class="line"><span>${a}</span><span class="r">${b}</span></div>`;
function lineChart(pts, o = {}) {
  // The line is drawn in a stretched SVG; the axis labels are HTML, so they stay readable at any width (phone or desk).
  pts = (pts || []).filter((p) => p && isNum(p[0]) && isNum(p[1]));
  if (pts.length < 2) return `<div class="muted small">${o.empty || "Not enough readings to draw a line yet."}</div>`;
  const W = 1000, H = o.h || 180;
  let x0 = pts[0][0], x1 = pts[pts.length - 1][0];
  if (x1 === x0) x1 = x0 + 1;
  const ys = pts.map((p) => p[1]).concat(o.zero ? [0] : []);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (y1 - y0 < 1e-12) { y0 -= 1; y1 += 1; }
  const pad = (y1 - y0) * 0.08; y0 -= pad; y1 += pad;
  const X = (t) => ((t - x0) / (x1 - x0)) * W, Y = (v) => (1 - (v - y0) / (y1 - y0)) * H;
  const fmt = o.fmt || ((v) => num(v, 2));
  let grid = "", labels = "";
  for (let i = 0; i <= 3; i++) {
    const v = y0 + ((y1 - y0) * i) / 3, y = Y(v);
    grid += `<line x1="0" x2="${W}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}"/>`;
    labels += `<span class="yl" style="top:${((y / H) * 100).toFixed(2)}%">${esc(fmt(v))}</span>`;
  }
  const span = x1 - x0, tf = (t) => new Date(t).toLocaleString(undefined, span > 2 * 86400e3 ? { month: "short", day: "numeric" } : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const d = pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("");
  const neg = o.sign && pts[pts.length - 1][1] < 0;
  const zero = o.zero && y0 < 0 && y1 > 0 ? `<line class="zero" x1="0" x2="${W}" y1="${Y(0).toFixed(1)}" y2="${Y(0).toFixed(1)}"/>` : "";
  return `<div class="chartbox" style="height:${H}px" role="img" aria-label="${esc(o.label || "line chart")}: from ${esc(fmt(pts[0][1]))} to ${esc(fmt(pts[pts.length - 1][1]))}">
    <div class="plot"><svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><g class="grid">${grid}</g>${zero}<path class="area" d="${d}L${W},${H}L0,${H}Z"/><path class="ln${neg ? " neg" : ""}" d="${d}"/></svg>${labels}</div>
    <span class="xl l">${esc(tf(x0))}</span><span class="xl r">${esc(tf(x1))}</span></div>`;
}

/* ------------------------------------------------------------------------------------------ the money switch and the account it picks */
const MONEY = { live: "Live", testnet: "Testnet", paper: "Paper" };
const MONEY_TIP = { live: "Real money: the Hyperliquid mainnet pilot", testnet: "Hyperliquid's practice exchange: real orders, demo money", paper: "Simulated books at real market prices" };
const UI = { money: MONEY[store.get("money")] ? store.get("money") : "testnet", paper: store.get("paper", null), stage: store.get("stage", "all"), drawer: null, healthOpen: false,
  logName: null, logGrep: "", docName: null, interval: ["15m", "1h", "4h", "1d"].includes(store.get("interval")) ? store.get("interval") : "1h" };
const tnName = () => { const d = D("/api/desk"), o = D("/api/overview"); return (d && d.testnet_runner) || (o && o.testnet && o.testnet.runner) || null; };
function runnerRows() { const r = D("/api/runners"); return r && Array.isArray(r.runners) ? r.runners : []; }
const runnerRow = (name) => runnerRows().find((x) => x.name === name);
const paperBooks = () => runnerRows().filter((x) => !x.testnet && !x.error).map((x) => x.name);
function paperSel() { const b = paperBooks(), tn = tnName(); if (UI.paper && b.includes(UI.paper)) return UI.paper; return b.includes(tn) ? tn : b[0] || UI.paper || null; }

function acc() {
  const m = UI.money, dk = D("/api/desk"), dm = M("/api/desk");
  if (m === "paper") {
    const name = paperSel(), r = name ? runnerRow(name) : null, rm = M("/api/runners");
    if (!r) return { money: m, ok: false, name, loading: !rm.at && !rm.err, error: rm.err || (rm.at ? (name ? `${name} is not in the runner list` : "no paper books were found") : null), venue: "Paper" };
    const at = rm.at && isNum(r.ran_age_s) ? Date.now() - r.ran_age_s * 1000 - (Date.now() - rm.at) : rm.at;
    const curve = r.curve || [], start = r.start_equity;
    return { money: m, ok: true, name, venue: "Paper book (simulated at real prices)", src: `Paper runner ${name}, last pass`, at, cached: rm.cached,
      equity: r.equity, since: curve.length ? curve[0][0] : null, pnl: isNum(r.equity) && isNum(start) ? r.equity - start : null, ret: r.return,
      day: r.day_pnl, dayRet: r.day_return, curve: isNum(start) ? curve.map((p) => [p[0], p[1] - start]) : [],
      open: dk ? (dk.open || []).filter((p) => p.book === name) : null, openAt: dm.at, openSrc: "Paper book ledger",
      fills: dk ? (dk.trades || []).filter((t) => t.book === name).map((t) => ({ ...t, dir: t.reduce ? "reduce only" : "" })) : null,
      closed: dk ? (dk.closed || []).filter((c) => c.book === name) : null, r };
  }
  const a = dk ? (m === "live" ? dk.mainnet : dk.live) : null;
  const venue = m === "live" ? "Hyperliquid mainnet" : "Hyperliquid testnet";
  if (!a) return { money: m, ok: false, venue, loading: !dm.at && !dm.err, error: dm.err };
  if (!a.ok) return { money: m, ok: false, venue, error: a.error, notConnected: /no account address|not connected/i.test(String(a.error || "")) };
  const w = (a.windows || {}).track || {}, w1 = (a.windows || {})["1d"] || {};
  return { money: m, ok: true, name: a.book, venue: a.venue || venue, src: `${a.venue || venue} account`, at: a.read_ms || dm.at, cached: dm.cached,
    equity: a.equity, equityErr: a.equity_error, since: a.track_since, pnl: w.total_pnl, pnlErr: a.total_error, day: w1.total_pnl,
    curve: (((a.curves || {}).track || {}).pnl) || [], open: a.open, openAt: a.read_ms || dm.at, openSrc: `${a.venue || venue} account`,
    fills: a.feed, closed: a.closed, a };
}
function expo(open, equity) {
  if (!Array.isArray(open)) return null;
  const perps = open.filter((p) => !String(p.coin).includes("spot"));
  let long = 0, short = 0, top = null;
  for (const p of perps) {
    const v = Math.abs(p.value || 0);
    if (p.side === "long") long += v; else short += v;
    if (!top || v > top.v) top = { coin: p.coin, v };
  }
  const eq = isNum(equity) && equity > 0 ? equity : null;
  return { long, short, gross: long + short, net: long - short, n: perps.length, gx: eq ? (long + short) / eq : null, nx: eq ? (long - short) / eq : null,
    top: top && eq ? { coin: top.coin, share: top.v / eq } : null };
}
// Limits the API does not serve as a number: the rule as the system states it, always marked "rule" with where it is set.
const RULES = {
  stack: { dd: 0.25, day: 0.08, why: "The stack runners' own rule: each flattens itself at a 25% drawdown or a −8% day (as the classic view states it). The runner does not serve the number." },
  paper: { dd: 0.10, day: 0.03, why: "hl_core's paper runner rule: it flattens itself at a 10% drawdown or a −3% day (as the classic view states it). The runner does not serve the number." },
  mainnet: { gross: 2, coin: 0.25, margin: 0.80, why: "Set in apex/live/mainnet.py: at most 80% of the margin used (MARGIN_MAX), the book scaled to 2x gross and 25% a coin. Not served as a number." },
};
const ruleFor = (name) => (String(name || "").startsWith("stack") ? RULES.stack : name === "paper" ? RULES.paper : null);
function riskOf(A) {
  const dk = D("/api/desk"), mn = D("/api/mainnet");
  const out = { at: A.at, src: A.src };
  const e = expo(A.open, A.equity);
  Object.assign(out, e ? { gross: e.gross, net: e.net, long: e.long, short: e.short, gx: e.gx, top: e.top, n: e.n } : {});
  const deskRisk = dk && dk.risk && ((A.money === "testnet" && dk.active === "testnet") || (A.money === "live" && dk.active === "mainnet")) ? dk.risk : null;
  if (A.money === "paper") {
    const r = A.r || {}, rl = ruleFor(A.name);
    Object.assign(out, { dd: r.drawdown, day: r.day_return, ddLimit: rl && rl.dd, dayLimit: rl && rl.day, ruleWhy: rl && rl.why, margin: r.margin_use, marginTrigger: r.margin_trigger, liq: null });
  } else if (A.money === "testnet") {
    const tn = tnName(), rl = ruleFor(tn), o = D("/api/overview"), t = (o && o.testnet) || {};
    Object.assign(out, { dd: deskRisk ? deskRisk.drawdown : t.drawdown, day: deskRisk ? deskRisk.day : null, ddLimit: rl && rl.dd, dayLimit: rl && rl.day, ruleWhy: rl && rl.why,
      margin: t.margin_use, marginTrigger: t.margin_trigger, liq: deskRisk ? deskRisk.liquidation : null, stopDd: (runnerRow(`${tn}/testnet`) || {}).stop_drawdown });
  } else {
    const c = (mn && mn.config) || {};
    Object.assign(out, { dd: deskRisk ? deskRisk.drawdown : null, day: deskRisk ? deskRisk.day : null, ddLimit: c.max_dd, dayLimit: c.max_day, liq: deskRisk ? deskRisk.liquidation : null,
      limitsAt: M("/api/mainnet").at, armed: mn && mn.armed });
  }
  return out;
}

// The exchange stops of the money chosen, as its copy last recorded them (/api/apex2 "stops"). Paper books rest nothing on an exchange: null.
const STOPS_OF = { live: "mainnet", testnet: "testnet" };
function stopsFor(m) { const a2 = D("/api/apex2"), k = STOPS_OF[m]; return a2 && a2.stops && k ? a2.stops[k] || null : null; }

/* ------------------------------------------------------------------------------------------ sections */
const ICON = {
  home: '<path d="M3 11 12 4l9 7v9H3Z"/>', trade: '<path d="M3 20h18"/><path d="M6 16v-5M10 16V6M14 16v-4M18 16V8"/>', markets: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/>',
  strategies: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/>', risk: '<path d="M12 2 4 5v6c0 5 3.4 9.3 8 11 4.6-1.7 8-6 8-11V5Z"/>',
  treasury: '<rect x="3" y="6" width="18" height="13" rx="2"/><path d="M3 10h18M16 15h2"/>', system: '<rect x="3" y="4" width="18" height="7" rx="1.5"/><rect x="3" y="13" width="18" height="7" rx="1.5"/>',
};
const SECTIONS = [
  { id: "home", label: "Home", title: "Fund", q: "How is the fund" },
  { id: "trade", label: "Trade", title: "Trade", q: "What do we hold" },
  { id: "markets", label: "Markets", title: "Markets", q: "What is moving", tabs: [["moving", "What is moving"], ["memes", "Memes"], ["options", "Options"], ["outcomes", "Outcome markets"]] },
  { id: "strategies", label: "Strategies", title: "Strategies", q: "What earns", tabs: [["pipeline", "Pipeline"], ["research", "Research lab"], ["copy", "Copy trading"]] },
  { id: "risk", label: "Risk", title: "Risk", q: "What can hurt us" },
  { id: "treasury", label: "Treasury", title: "Treasury", q: "Where is the money", tabs: [["balances", "Balances"], ["venues", "Venues and accounts"], ["desk", "Exchange desk"]] },
  { id: "system", label: "System", title: "System", q: "Is everything running", tabs: [["status", "Status"], ["jobs", "Jobs"], ["logs", "Logs"], ["control", "Control log"], ["docs", "Docs"]] },
];
const GO_KEYS = { h: "home", t: "trade", m: "markets", s: "strategies", r: "risk", y: "treasury", x: "system" };    // g then one of these
const keyOfSection = (id) => Object.keys(GO_KEYS).find((k) => GO_KEYS[k] === id);
function route() {
  const parts = (location.hash || "#/home").replace(/^#\/?/, "").split("/").map((x) => decodeURIComponent(x));
  if (parts[0] === "coin" && parts[1]) return { sec: "coin", tab: null, coin: parts[1] };
  const s = SECTIONS.find((x) => x.id === parts[0]) || SECTIONS[0];
  const tab = s.tabs ? (s.tabs.find((t) => t[0] === parts[1]) || s.tabs[0])[0] : null;
  return { sec: s.id, tab, rest: parts.slice(2) };
}
const icon = (id) => `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${ICON[id] || ""}</svg>`;
function drawChrome(R) {
  $("#rail-links").innerHTML = SECTIONS.map((s) => `<a class="nav ${R.sec === s.id ? "on" : ""}" href="#/${s.id}" ${R.sec === s.id ? 'aria-current="page"' : ""} title="${esc(s.q)}">${icon(s.id)}${s.label}</a>`).join("");
  $("#tabbar").innerHTML = SECTIONS.map((s) => `<a class="${R.sec === s.id ? "on" : ""}" href="#/${s.id}" ${R.sec === s.id ? 'aria-current="page"' : ""}>${icon(s.id)}<span>${s.label}</span></a>`).join("");
  const s = SECTIONS.find((x) => x.id === R.sec);
  $("#tabs").innerHTML = s && s.tabs ? s.tabs.map(([k, t]) => `<a href="#/${s.id}/${k}" class="${R.tab === k ? "on" : ""}" ${R.tab === k ? 'aria-current="page"' : ""}>${esc(t)}</a>`).join("") : "";
  $("#money").innerHTML = Object.entries(MONEY).map(([k, t]) => `<button data-money="${k}" aria-pressed="${UI.money === k}" title="${esc(MONEY_TIP[k])}">${t}</button>`).join("");
  const pick = $("#book-pick"), sel = $("#book-select");
  pick.hidden = UI.money !== "paper";
  if (UI.money === "paper") {
    const books = paperBooks(), cur = paperSel();
    const html = (books.length ? books : cur ? [cur] : []).map((b) => `<option value="${esc(b)}" ${b === cur ? "selected" : ""}>${esc(b)}</option>`).join("") || "<option>reading…</option>";
    if (sel.innerHTML !== html) sel.innerHTML = html;
  }
  $("#halt-slot").innerHTML = haltButton("top-halt");
  $("#who").textContent = VIEWER ? `View-only link${WHO ? " · " + WHO : ""}` : "";
}
function haltTarget() {                                   // which HALT the switch at the top means: the runner (or mainnet copy) of the money chosen
  if (UI.money === "live") { const mn = D("/api/mainnet"); return mn ? { action: "mainnet.halt", on: !!mn.halt, params: { value: !mn.halt }, fl: { action: "mainnet.flatten", on: !!mn.flatten, params: { value: !mn.flatten } } } : null; }
  const name = UI.money === "testnet" ? (tnName() ? `${tnName()}/testnet` : null) : paperSel();
  const r = name && runnerRow(name);
  if (!r) return null;
  const f = r.flags || {};
  return { action: "runner.halt", on: !!f.HALT, params: { target: name, value: !f.HALT }, fl: { action: "runner.flatten", on: !!f.FLATTEN, params: { target: name, value: !f.FLATTEN } }, name };
}
function haltButton(cls) {
  const h = haltTarget();
  if (!h || VIEWER) return "";
  return act(h.action, h.params, h.on ? "HALTED · lift" : "HALT", `${cls} ${h.on ? "on" : ""}`, `title="${h.on ? "Halted: no new orders. Press to lift the halt." : "Reductions only: no new orders from the next pass. Asks you first."}"`);
}

/* ------------------------------------------------------------------------------------------ health in one line until something is wrong */
function healthLine() {
  const o = D("/api/overview"), om = M("/api/overview");
  if (!o) return om.err ? `<span class="dot bad"></span>Status could not be read: ${esc(om.err)}` : `<span class="dot"></span>Reading status…`;
  const bad = (o.health && o.health.bad) || [];
  const stopped = (o.loops || []).filter((l) => l.running === false);
  const items = bad.map((b) => esc(b)).concat(stopped.map((l) => `${esc(l.label)} has stopped (${esc(l.note)})`));
  const at = tms(o.health && o.health.at);
  if (!items.length) return `<span class="dot ok"></span>All running · status check ${ago(at)}${om.cached ? " · saved copy" : ""}`;
  return `<span class="dot warn"></span><b>${items.length} thing${items.length === 1 ? "" : "s"} to look at</b> · status check ${ago(at)}
    <button class="ghost" data-health-toggle aria-expanded="${UI.healthOpen}">${UI.healthOpen ? "Hide" : "Show"}</button><a href="#/system/status">System ›</a>
    ${UI.healthOpen ? `<div class="health-detail">${items.map((x) => `<div>${x}</div>`).join("")}</div>` : ""}`;
}

/* ------------------------------------------------------------------------------------------ pages */
const PAGES = {};
const accNote = (A) => A.loading ? `<div class="card empty">Reading the ${esc(A.venue || "account")}…</div>`
  : A.notConnected ? `<div class="card">${nc(A.venue + " account", "Turns on when the mainnet account address is entered on Go live (classic view). It is read publicly; no key is needed to watch it.")}</div>`
  : `<div class="card"><div class="err">${esc(A.venue || "The account")} could not be read: ${esc(A.error || "no answer yet")}</div></div>`;
const moneyWord = () => ({ live: "Real money", testnet: "Testnet (demo money)", paper: "Paper (simulated)" }[UI.money]);

// ---------------------------------------------------------------- Home: how is the fund
PAGES.home = {
  needs() {
    const n = [["/api/overview"], ["/api/desk"], ["/api/runners"], ["/api/mainnet"], ["/api/apex2"]];
    if (!VIEWER) n.push(["/api/audit", { n: 40 }]);
    const tn = tnName();
    if (UI.money === "testnet" && tn) n.push(["/api/runner", { name: `${tn}/testnet` }]);
    if (UI.money === "paper" && paperSel()) n.push(["/api/runner", { name: paperSel() }]);
    return n;
  },
  render() {
    const A = acc();
    let top;
    if (!A.ok) top = accNote(A);
    else {
      const R = riskOf(A), sinceTxt = A.since ? `Since ${day(A.since)}${A.money === "paper" ? " (first pass)" : " reset"}` : "Since the count began";
      const s = src(A.src, A.at, A.cached);
      top = `<section class="kpis" aria-label="Headline numbers">
        ${kpi(tip("Net asset value", "What the account is worth now: cash plus open positions at today's prices."), A.equity === null || A.equity === undefined ? DASH : usd(A.equity), esc(A.equityErr || moneyWord()), s)}
        ${kpi(esc(sinceTxt), isNum(A.pnl) ? susd(A.pnl) : DASH, A.pnlErr ? `<span class="warn-t">${esc(A.pnlErr)}</span>` : isNum(A.day) ? `Last 24 h ${susd(A.day)}` : "", s)}
        ${kpi(tip("Drawdown · limit", "How far the account is below its highest point, against the drop at which it stops itself."), isNum(R.dd) ? `${upct(R.dd)} <span class="of">/ ${isNum(R.ddLimit) ? upct(R.ddLimit, 0) : "?"}</span>` : DASH,
          `${gauge("", R.dd, R.ddLimit, (v) => upct(v), { barOnly: true })}${R.ruleWhy ? `<span>limit ${rule(R.ruleWhy)}</span>` : ""}${UI.money === "live" && !R.armed ? "Not armed: nothing trades" : ""}`, s)}
        ${kpi(tip("Exposure", "Gross: everything held, long plus short, as a multiple of the account. Net: long minus short."), isNum(R.gx) ? `${num(R.gx, 2)}x` : DASH,
          R.gross !== undefined ? `<span class="num">L ${kusd(R.long)} · S ${kusd(R.short)} · net ${kusd(R.net)}</span>` : "positions not read", src(A.openSrc || A.src, A.openAt || A.at, A.cached))}
      </section>
      <div class="card"><h2>${A.money === "paper" ? "Profit since the first pass" : "Profit and loss since the reset"}<span class="aside">${s}</span></h2>${lineChart(A.curve, { zero: true, sign: true, fmt: (v) => kusd(v), label: "P&L since the reset" })}</div>`;
    }
    return top + `<div class="row">
      <section class="card" aria-labelledby="needs"><h2 id="needs">What needs you <span class="aside">${needs().length ? pill(needs().length + " open", "warn") : pill("nothing", "ok")}</span></h2>${needsHtml()}</section>
      <section class="card wide" aria-labelledby="venues-h"><h2 id="venues-h">Venues</h2>${venuesHtml()}</section></div>
      <div class="row"><section class="card wide" aria-labelledby="books-h">${booksHtml()}</section>
      <section class="card" aria-labelledby="ev-h"><h2 id="ev-h">What happened</h2>${eventsHtml()}</section></div>`;
  },
};
function needs() {
  const out = [], o = D("/api/overview"), dk = D("/api/desk"), mn = D("/api/mainnet");
  if (o) {
    for (const b of (o.health && o.health.bad) || []) out.push({ text: b, go: "#/system/status", where: "System" });
    for (const f of o.flags || []) {
      const m = f.runner === "testnet" || String(f.runner).endsWith("/testnet") ? "testnet" : "paper";
      if (m === UI.money) out.push({ text: `${f.flag} is in force on ${runnerLabel(f.runner)}`, go: "#/risk", where: "Risk" });
    }
    for (const n of o.notices || []) out.push({ text: n.text, go: "#/strategies/pipeline", where: "Strategies" });
    if (UI.money === "testnet" && o.testnet && o.testnet.refused) out.push({ text: "The testnet copy is holding after a refusal: read the reason before clearing it (classic view)", go: "#/risk", where: "Risk" });
  }
  if (UI.money === "live") {
    const rd = dk && dk.mainnet_readiness;
    if (rd && rd.need_you) out.push({ text: `Mainnet: ${rd.need_you} go-live step${rd.need_you === 1 ? "" : "s"} need you (${rd.green} of ${rd.total} green)`, go: "#/treasury/balances", where: "Treasury" });
    const props = mn && mn.allocation && mn.allocation.proposals;
    if (props && Object.keys(props).length) out.push({ text: `${Object.keys(props).length} share increase(s) wait for your approval (classic view › Go live)`, go: "#/treasury/balances", where: "Treasury" });
  }
  const A = acc();
  if (A.ok && A.a && A.a.reset_warning) out.push({ text: A.a.reset_warning, go: "#/trade", where: "Trade" });
  return out;
}
function needsHtml() {
  const n = needs(), om = M("/api/overview");
  if (!om.at && !om.cached) return failNote("/api/overview", null, "the status");
  return n.length ? n.map((x) => `<a class="need" href="${x.go}"><span class="txt">${esc(x.text)}</span><span class="go">${x.where} ›</span></a>`).join("") + src("Status check, flags and notices", om.at, om.cached)
    : `<div class="muted">Nothing waits for you.</div>${src("Status check, flags and notices", om.at, om.cached)}`;
}
function venuesHtml() {
  const dk = D("/api/desk"), mn = D("/api/mainnet"), a2 = D("/api/apex2"), rr = runnerRows();
  const tiles = [];
  if (dk) {
    const e = dk.engine || {}, L = dk.live || {};
    tiles.push(`<div class="venue"><b>Hyperliquid testnet</b>${L.ok ? pill(`Trading · ${dk.testnet_runner || "?"}`, "ok") : pill("Not read", "bad")}<span class="small muted">${e.status ? `Last pass ${esc(e.status)} ${ago(tms(e.at))}` : esc(L.error || "")}</span></div>`);
    const rd = dk.mainnet_readiness;
    tiles.push(`<div class="venue"><b>Hyperliquid mainnet</b>${dk.mainnet_armed ? pill("Armed: real money", "bad") : pill(`Not armed${mn && mn.config && isNum(mn.config.cap_usd) ? " · " + usd(mn.config.cap_usd) + " cap" : ""}`, "warn")}<span class="small muted">${rd ? `${rd.green} of ${rd.total} go-live checks green` : ""}</span></div>`);
  } else tiles.push(`<div class="venue">${failNote("/api/desk", null, "the trading desk")}</div>`);
  if (rr.length) tiles.push(`<div class="venue"><b>Paper books</b>${pill(`${paperBooks().length} running`, "")}<span class="small muted">simulated at real prices</span></div>`);
  for (const v of (a2 && a2.venues) || []) if (v.name !== "hyperliquid" && v.order_path !== "live") tiles.push(`<div class="venue"><b>${esc(v.label)}</b>${pill(v.order_path === "read-only" ? "Read-only" : "Not connected", "")}<span class="small muted">${v.now ? (v.now.open ? "market open now" : "market closed now") : ""}</span></div>`);
  if (!a2) tiles.push(`<div class="venue">${failNote("/api/apex2", null, "the venue list")}</div>`);
  return `<div class="venues">${tiles.join("")}</div>${src("Desk, mainnet config and venue profiles", M("/api/desk").at, M("/api/desk").cached)}`;
}
function booksHtml() {
  const rr = runnerRows().filter((r) => !r.testnet && !r.error), tn = tnName(), rm = M("/api/runners");
  return `<h2 id="books-h">Paper books, simulated at real prices <a class="aside" href="#/strategies/pipeline">All strategies ›</a></h2>
    ${!rr.length ? failNote("/api/runners", null, "the runners") : tbl([
      { h: "Book", f: (r) => `<b>${esc(r.name)}</b>` },
      { h: "Role", f: (r) => (r.name === tn ? pill("Testnet copies it", "ok") : r.name === ((D("/api/mainnet") || {}).config || {}).runner ? pill("Mainnet pilot would run it", "warn") : '<span class="soft">Paper</span>') },
      { h: "Since", f: (r) => (r.curve && r.curve.length ? day(r.curve[0][0]) : DASH) },
      { h: "Return", n: 1, f: (r) => pct(r.return) },
      { h: "Worst drop", n: 1, tip: "The largest fall from a high point so far", f: (r) => upct(r.max_dd, 2) },
    ], rr)}${rr.length ? `<span class="small muted">Paper books are simulations, not the ${esc(MONEY[UI.money])} money.</span> ${src("Runner files", rm.at, rm.cached)}` : ""}`;
}
function eventsHtml() {
  const ev = [], dk = D("/api/desk");
  if (UI.money === "testnet" && dk && dk.engine && dk.engine.at) ev.push({ t: tms(dk.engine.at), x: `Testnet pass: ${dk.engine.status || "?"}${isNum(dk.engine.failed) ? `, ${dk.engine.failed} failed` : ""}${dk.engine.real_legs ? `, ${dk.engine.real_legs} legs on the account` : ""}${dk.engine.reason ? ` (${dk.engine.reason})` : ""}`, warn: !!dk.engine.failed });
  const rn = UI.money === "testnet" ? (tnName() ? `${tnName()}/testnet` : null) : UI.money === "paper" ? paperSel() : null;
  const rd = rn ? D("/api/runner", { name: rn }) : null;
  for (const c of ((rd && rd.cycles) || []).slice(0, 8)) ev.push({ t: tms(c.ran), x: `${runnerLabel(rn)}: ${c.status || "pass"}${c.orders ? `, ${c.orders} orders` : ""}${c.failed ? `, ${c.failed} failed` : ""}${c.reason ? ` (${c.reason})` : ""}`, warn: !!c.failed });
  if (UI.money === "live") for (const j of (((D("/api/mainnet") || {}).book || {}).journal || [])) ev.push({ t: tms(j.ran), x: `Mainnet pass: ${j.status || "?"}`, warn: /error|refused/.test(j.status || "") });
  for (const a of ((D("/api/audit", { n: 40 }) || {}).audit || []).filter((x) => !String(x.action).startsWith("app.")).slice(0, 8)) ev.push({ t: tms(a.t), x: `Control: ${a.action}${a.params && a.params.target ? " " + a.params.target : ""} ${a.ok ? "done" : "not done"}`, warn: !a.ok });
  ev.sort((a, b) => (b.t || 0) - (a.t || 0));
  if (!ev.length) return `<div class="muted small">No passes or controls on record yet for this money.</div>`;
  return `<div class="events">${ev.slice(0, 8).map((e) => `<div class="ev"><span class="t ${e.warn ? "warn-t" : ""}">${isNum(e.t) ? new Date(e.t).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "–"}</span><span class="x">${esc(e.x)}</span></div>`).join("")}</div>
    <span class="src">Runner journal${VIEWER ? "" : " and the control log"} · newest first</span>`;
}

// ---------------------------------------------------------------- Trade: what do we hold
PAGES.trade = {
  needs: () => [["/api/desk"], ["/api/runners"], ["/api/overview"], ["/api/apex2"]],
  render() {
    const A = acc();
    if (!A.ok) return accNote(A);
    const dk = D("/api/desk") || {}, e = expo(A.open, A.equity), s = src(A.openSrc || A.src, A.openAt || A.at, A.cached);
    const eng = UI.money === "testnet" ? dk.engine || {} : null;
    const kp = `<section class="kpis">
      ${kpi("Positions", e ? e.n : DASH, esc(A.venue), s)}
      ${kpi(tip("Long", "Value of everything held that gains when prices rise"), e ? kusd(e.long) : DASH, "", s)}
      ${kpi(tip("Short", "Value of everything held that gains when prices fall"), e ? kusd(e.short) : DASH, e ? `net ${kusd(e.net)}` : "", s)}
      ${eng ? kpi("Last pass", esc(eng.status || "–"), `${isNum(eng.failed) ? eng.failed + " failed · " : ""}${eng.real_legs ?? "?"} legs on the account, ${eng.shadow_legs ?? "?"} carried on paper`, src("Testnet loop log", tms(eng.at)))
        : kpi("Open P&L", isNum(A.a && A.a.upnl) ? susd(A.a.upnl) : e ? susd((A.open || []).reduce((x, p) => x + (p.upnl || 0), 0)) : DASH, "unrealised, at current prices", s)}
    </section>`;
    const ST = stopsFor(UI.money), stopBy = {};
    for (const r of (ST && ST.resting) || []) stopBy[r.coin] = r;
    const showStops = !!ST && !ST.error && (ST.on || (ST.resting || []).length > 0);
    const cols = [
      { h: "Coin", f: (p) => `<a href="#/coin/${encodeURIComponent(p.coin)}"><b>${esc(p.coin)}</b></a>` },
      { h: "Side", f: (p) => sidePill(p.side) },
      { h: "Size", n: 1, f: (p) => qty(p.qty) },
      { h: "Entry", n: 1, tip: "Average price paid (counted from the reset when there was one)", f: (p) => px(p.entry) },
      { h: "Mark", n: 1, tip: "The price now", f: (p) => px(p.mark) },
      { h: "Value", n: 1, f: (p) => kusd(p.value) },
      { h: "P&L", n: 1, tip: "Unrealised profit or loss at the mark", f: (p) => susd(p.upnl) },
      { h: "Funding paid", n: 1, tip: "The exchange's funding total since this position opened: positive means funding paid, negative means received. Funding is the hourly payment between longs and shorts.", f: (p) => (isNum(p.funding) ? usd(p.funding, 2) : DASH) },
      { h: "Liq. distance", n: 1, tip: "How far the price must move against the position before the exchange would close it", f: (p) => (isNum(p.liq) && isNum(p.mark) && p.mark ? upct(Math.abs(p.mark - p.liq) / p.mark) : DASH) },
    ];
    if (showStops) cols.push({ h: "Stop", n: 1, tip: "The reduce-only stop resting on the exchange for this position, and how far the price is from it. It works while the PC is off.",
      f: (p) => { const x = stopBy[p.coin]; if (!x) return String(p.coin).includes("spot") ? DASH : pill("none", "warn");
        return `${px(x.trigger)} <span class="small muted">${isNum(p.mark) && isNum(x.trigger) && p.mark ? upct(Math.abs(p.mark - x.trigger) / p.mark) : ""}</span>`; } });
    const pos = `<section class="card wide"><h2>Open positions <span class="aside">${s}</span></h2>${A.open === null ? '<div class="err">The open positions could not be read just now.</div>' : tbl(cols, (A.open || []).slice().sort((a, b) => Math.abs(b.value || 0) - Math.abs(a.value || 0)), { empty: "No open positions." })}
      ${stopNote(ST, showStops)}</section>`;
    const at = UI.money === "testnet" ? attributionHtml(dk) : `<section class="card"><h2>Closed positions</h2>${tbl([
      { h: "Coin", f: (c) => `<b>${esc(c.coin)}</b>` }, { h: "Side", f: (c) => sidePill(c.side) }, { h: "Closed", f: (c) => when(c.closed) }, { h: "P&L", n: 1, f: (c) => susd(c.pnl) }], (A.closed || []).slice(-12).reverse(), { empty: "No closed positions yet." })}${s}</section>`;
    const fills = `<section class="card wide"><h2>Recent fills <span class="aside">${s}</span></h2>${tbl([
      { h: "Time", f: (f) => when(f.t) }, { h: "Coin", f: (f) => `<a href="#/coin/${encodeURIComponent(f.coin)}">${esc(f.coin)}</a>` }, { h: "Side", f: (f) => sidePill(f.side) },
      { h: "Size", n: 1, f: (f) => qty(f.qty) }, { h: "Price", n: 1, f: (f) => px(f.px) }, { h: "Value", n: 1, f: (f) => kusd(f.usd) },
      { h: "Realised", n: 1, tip: "Profit or loss this fill closed", f: (f) => susd(f.pnl) }, { h: "Fee", n: 1, f: (f) => (isNum(f.fee) ? usd(f.fee, 2) : DASH) }], (A.fills || []).slice(0, 15), { empty: "No fills since the reset." })}</section>`;
    const ex = A.a && A.a.execution;
    const exec = ex ? `<section class="card"><h2>How orders filled since the reset</h2>
      ${line("Fills", num(ex.fills, 0))}${line("Traded value", kusd(ex.notional))}${line(tip("Fees", "Exchange fee as basis points of traded value (1 bp = 0.01%)"), isNum(ex.fee_bp) ? num(ex.fee_bp, 2) + " bp" : DASH)}
      ${line(tip("Taker share", "Share of fills that crossed the spread instead of resting on the book"), upct(ex.taker_share, 0))}${line("Average fill", kusd(ex.avg_fill_usd))}
      ${dk.slippage && UI.money === "testnet" ? line(tip("Slippage vs mid", "Distance of fills from the mid price when the order was sent, from the copy's journals"), isNum(dk.slippage.mean_bp) ? `${num(dk.slippage.mean_bp, 2)} bp mean · ${dk.slippage.n} orders` : DASH) : ""}
      ${s}<span class="small muted">No order panel: APEX trades by its own rules; this app never sends orders.</span></section>` : "";
    return kp + `<div class="row">${pos}${at}</div><div class="row">${fills}${exec}</div>`;
  },
};
function stopNote(ST, shown) {
  if (UI.money === "paper") return "";
  if (!ST) return failNote("/api/apex2", null, "the exchange stop record");
  if (ST.error && !ST.source) return `<div class="err">Exchange stops could not be read: ${esc(ST.error)}</div>`;
  const a2m = M("/api/apex2");
  if (!shown) return `<span class="small muted">No exchange stop rests for this money: they are off (turned on by ${esc(ST.switch)}, the owner's switch outside this app).</span> ${src("Stop record " + ST.source, a2m.at, a2m.cached)}`;
  const bad = Object.keys(ST.failed || {});
  return `<span class="small muted">Stops as the last sync recorded them ${ST.ran ? ago(tms(ST.ran)) : "(none yet)"}${ST.on ? "" : "; switched off, so the next pass cancels them"}.</span>${bad.length ? ` <span class="small warn-t">Not placed or not cancelled: ${esc(bad.join(", "))}</span>` : ""} ${src("Stop record " + ST.source, a2m.at, a2m.cached)}`;
}
function attributionHtml(dk) {
  const at = dk.full && dk.full.attribution;
  if (!at || !at.ok) return `<section class="card"><h2>Where the P&L came from</h2><div class="muted small">${esc((at && at.error) || (dk.full && dk.full.error) || "Not available for this read.")}</div></section>`;
  return `<section class="card"><h2>Where the P&L came from, since the reset</h2>
    ${at.groups.map((g) => line(`${esc(g.name)}${g.simulated ? ` ${tip(pill("simulated"), "Carried on a paper book at mainnet prices beside the account: not money")}` : ""}`, susd(g.total))).join("")}
    ${line("<b>Total</b>", `<b>${susd(at.total)}</b>`)}${src("Testnet account and its carried legs", M("/api/desk").at, M("/api/desk").cached)}</section>`;
}

// ---------------------------------------------------------------- Markets: what is moving
PAGES.markets = {
  needs() { const n = [["/api/desk"], ["/api/overview"], ["/api/strategies"], ["/api/shocks"], ["/api/apex2"]]; if (UI.money === "testnet") n.push(["/api/testnet/markets"]); return n; },
  render(R) {
    if (R.tab === "memes") return `<div class="card"><h2>Meme book</h2>${nc("meme scanner and burner wallet", "Turns on when a Solana wallet and a token data feed are set up and the meme book is registered. Until then nothing is scanned, bought or shown here.")}
      <h2>Safety filters every buy will need</h2><div class="muted small">Mint and freeze authority revoked, pool liquidity locked, holder concentration under your limit, a test sell, a liquidity floor, no bundled launch wallets. These are the plan; no filter runs yet.</div></div>`;
    if (R.tab === "options") return `<div class="card"><h2>Options and volatility</h2>${nc("options venue", "Needs a Deribit or OKX account and the venue layer. Implied against realised volatility and crash insurance paid from funding are planned, not running.")}</div>`;
    if (R.tab === "outcomes") return outcomesHtml();
    const dk = D("/api/desk"), A = acc(), b = dk && dk.benchmark;
    const btc = b && b.btc ? `<section class="card wide"><h2>Bitcoin since ${b.since ? day(b.since) : "the count began"} <span class="aside">${isNum(b.btc_return) ? pct(b.btc_return) : ""}</span></h2>${lineChart(b.btc, { fmt: (v) => kusd(v), label: "BTC price" })}${src("Hyperliquid mainnet public candles", M("/api/desk").at, M("/api/desk").cached)}</section>`
      : `<section class="card wide"><h2>Bitcoin</h2>${dk ? `<div class="muted small">${esc((b && b.btc_error) || "No candles in this read.")}</div>` : failNote("/api/desk", null, "the desk")}</section>`;
    let mine = "";
    if (A.ok && Array.isArray(A.open)) {
      const f = A.open.filter((p) => isNum(p.funding)).sort((x, y) => Math.abs(y.funding) - Math.abs(x.funding)).slice(0, 8);
      mine = `<section class="card"><h2>${tip("Funding on what we hold", "Funding is the hourly payment between longs and shorts. The exchange's figure since open: positive means paid, negative received.")}</h2>${tbl([
        { h: "Coin", f: (p) => `<a href="#/coin/${encodeURIComponent(p.coin)}"><b>${esc(p.coin)}</b></a>` }, { h: "Side", f: (p) => sidePill(p.side) }, { h: "Paid since open", n: 1, f: (p) => usd(p.funding, 2) }], f, { empty: "No funding on the open positions yet." })}${src(A.src, A.at, A.cached)}</section>`;
    }
    const bc = A.ok && A.a && A.a.by_coin;
    const movers = bc && bc.length ? `<section class="card"><h2>What moved our book, since the reset</h2>${tbl([
      { h: "Coin", f: (r) => `<a href="#/coin/${encodeURIComponent(r.coin)}"><b>${esc(r.coin)}</b></a>` }, { h: "Closed", n: 1, f: (r) => susd(r.realized) }, { h: "Open", n: 1, f: (r) => susd(r.open) }, { h: "Total", n: 1, f: (r) => susd(r.total) }],
      bc.slice(0, 5).concat(bc.length > 10 ? bc.slice(-5) : bc.slice(5)))}${src(A.src, A.at, A.cached)}</section>` : "";
    const tm = UI.money === "testnet" ? D("/api/testnet/markets") : null;
    const gaps = tm && tm.ok ? `<section class="card wide"><h2>${tip("Testnet against mainnet prices", "How far the practice exchange's price is from the real one, and how much its order book can take: why some legs are carried on paper")}</h2>${tbl([
      { h: "Coin", f: (r) => `<a href="#/coin/${encodeURIComponent(r.coin)}"><b>${esc(r.coin)}</b></a>` }, { h: "Where", f: (r) => (r.where === "account" ? pill("on the account", "ok") : pill("on paper")) },
      { h: "Gap", n: 1, tip: "Testnet price against mainnet's, in basis points (100 bp = 1%)", f: (r) => (isNum(r.gap_bp) ? num(r.gap_bp, 0) + " bp" : DASH) }, { h: "Spread", n: 1, f: (r) => (isNum(r.spread_bp) ? num(r.spread_bp, 1) + " bp" : DASH) },
      { h: "Why", f: (r) => esc(r.why || "") }], (tm.rows || []).slice().sort((x, y) => Math.abs(y.gap_bp || 0) - Math.abs(x.gap_bp || 0)).slice(0, 12))}${src("Hyperliquid testnet and mainnet public books", tms(tm.at))}</section>`
      : UI.money === "testnet" ? `<section class="card wide"><h2>Testnet against mainnet prices</h2>${tm ? `<div class="muted small">${esc(tm.error || "")}</div>` : failNote("/api/testnet/markets", null, "the testnet markets")}</section>` : "";
    return `<div class="row">${btc}${mine}</div><div class="row">${movers}${gaps}</div>
      <div class="row"><section class="card full"><h2>${tip("Shock feed, last 48 hours", "When someone who knows more, or must act, moves in one place, the move travels through everything linked to it. Each shock is recorded once; every book reads it.")}</h2>${shocksHtml()}
      <span class="small muted">Top movers across the whole market are not served by the API yet; this page shows only what APEX itself reads.</span></section></div>`;
  },
};
const COIN_RE = /^[A-Za-z0-9]{1,20}(:[A-Za-z0-9]{1,20})?$/;
const coinLink = (c) => `<a href="#/coin/${encodeURIComponent(c)}"><b>${esc(c)}</b></a>`;
function linksHtml(l) {                                  // what a shock is linked to: coins open their page; anything else is shown as text
  if (l === null || l === undefined || l === "") return DASH;
  if (!Array.isArray(l) && typeof l === "object" && !l.coin) {   // apex/shocks.py: {link kind: [coins]}, e.g. {"sector": ["SOL"], "held_with": ["ETH"]}
    const parts = Object.entries(l).filter(([, v]) => Array.isArray(v) && v.length)
      .map(([k, v]) => `<span class="small muted">${esc(k.replace(/_/g, " "))}:</span> ${v.slice(0, 6).map((c) => COIN_RE.test(String(c)) ? coinLink(String(c)) : esc(String(c))).join(", ")}`);
    return parts.length ? parts.join(" · ") : DASH;
  }
  return (Array.isArray(l) ? l : [l]).slice(0, 8).map((x) => typeof x === "string" ? (COIN_RE.test(x) ? coinLink(x) : `<span class="small soft">${esc(x)}</span>`)
    : x && typeof x === "object" ? (x.coin ? `${coinLink(String(x.coin))}${x.why || x.link || x.delay ? ` <span class="small muted">${esc(x.why || x.link || x.delay)}</span>` : ""}` : `<span class="small soft">${esc(JSON.stringify(x))}</span>`)
    : esc(String(x))).join(", ");
}
function shocksHtml() {
  const sh = D("/api/shocks"), sm = M("/api/shocks"), a2 = D("/api/apex2"), rec = a2 && a2.shock_recorder;
  if (sh === undefined) return failNote("/api/shocks", null, "the shock feed");
  if (!Array.isArray(sh)) return `<div class="err">The shock feed answered something other than a list: ${esc(sh && sh.error)}</div>`;
  if (!sh.length && !(rec && rec.files)) return nc("the shock recorder runs from the hourly tick", "apex/shocks.py writes each shock it detects to state/shocks/<date>.jsonl. Until it has written one, there is nothing to list.");
  if (!sh.length) return `<div class="muted small">No shock detected in the last 48 hours.</div>${src(`Shock recorder, ${rec.files} day file${rec.files === 1 ? "" : "s"}, newest ${rec.newest}`, sm.at, sm.cached)}`;
  return tbl([
    { h: "Detected", f: (e) => when(e.detected_at) }, { h: "Shock", f: (e) => `<b>${esc(e.type || "?")}</b>` },
    { h: "Coin", f: (e) => (e.coin && COIN_RE.test(String(e.coin)) ? coinLink(String(e.coin)) : esc(e.coin || "–")) },
    { h: "Size", n: 1, tip: "The shock's size as the recorder measures it for its type", f: (e) => (isNum(e.size) ? num(e.size, 4) : esc(e.size ?? "–")) },
    { h: "Source", f: (e) => `<span class="small soft">${esc(e.source || "")}</span>` }, { h: "Linked to", f: (e) => linksHtml(e.links) }], sh.slice(0, 60))
    + src(`Shock recorder (state/shocks), ${sh.length} in 48 h, newest first`, sm.at, sm.cached);
}
function outcomesHtml() {
  const o = D("/api/overview"), S = D("/api/strategies");
  const loops = ((o && o.loops) || []).filter((l) => /outcome/.test(l.name));
  const row = S && S.rows && S.rows.outcome_taker;
  return `<div class="row"><section class="card"><h2>Outcome markets</h2>
    ${loops.length ? loops.map((l) => line(esc(l.label), l.running === true ? pill("running", "ok") : l.running === false ? pill("stopped", "bad") : pill("unknown"))).join("") : failNote("/api/overview", null, "the loops")}
    ${row ? line(`${esc(row.name)}: ${esc(row.what)}`, row.forward ? `${num(row.forward.trades, 0)} settled · ${verdictPill(row.forward.verdict)}` : pill("no record yet")) : ""}
    ${src("Session loops and strategy records", M("/api/overview").at, M("/api/overview").cached)}</section>
    <section class="card">${nc("Polymarket and Kalshi", "Eligibility is still to be checked; no account or feed exists.")}${nc("outcome against perp", "Same event, two prices: to be registered as a strategy before anything is read.")}</section></div>`;
}

// ---------------------------------------------------------------- Strategies: what earns
const STAGES = [["all", "All active"], ["idea", "Ideas"], ["registered", "Registered"], ["paper", "Paper"], ["testnet", "Testnet"], ["live", "Live"], ["retired", "Retired"]];
const STAGE_PILL = { idea: "", registered: "info", paper: "", testnet: "ok", live: "warn", retired: "bad" };
function pipeline() {
  const S = D("/api/strategies");
  if (!S) return null;
  const Rs = D("/api/research"), mn = D("/api/mainnet");
  const tnStack = (S.stacks || []).find((s) => s.testnet), tnParts = new Set((tnStack && tnStack.parts) || []);
  const mnRunner = mn && mn.config && mn.config.runner, armed = !!(mn && mn.armed);
  const mnParts = new Set(armed ? (((S.stacks || []).find((s) => s.name === mnRunner) || {}).parts || []) : []);
  const rows = Object.values(S.rows || {}).map((r) => ({ ...r, stage: r.where === "retired" ? "retired" : mnParts.has(r.name) ? "live" : tnParts.has(r.name) ? "testnet" : "paper" }));
  const have = new Set(rows.map((r) => r.name));
  for (const p of (Rs && Rs.registry) || []) {
    if (have.has(p.name) || !["strategy", "model", "llm_signal", "discretionary", "concept"].includes(p.kind) || p.status === "retired") continue;
    rows.push({ name: p.name, kind: p.kind, where: "registry", tested: "none", what: p.evidence, stage: "registered", registry: p });
    have.add(p.name);
  }
  const I = D("/api/ideas");                              // the idea mill's queues: hypotheses, each a trial only once registered
  for (const x of (I && I.ideas) || []) {
    if (!x.name || have.has(x.name)) continue;
    rows.push({ name: x.name, kind: x.lens || "idea", where: "idea mill", tested: "none", what: x.premise, stage: "idea", idea: x });
    have.add(x.name);
  }
  const order = { live: 0, testnet: 1, paper: 2, registered: 3, idea: 4, retired: 5 };
  rows.sort((a, b) => order[a.stage] - order[b.stage] || ((b.forward || {}).return || 0) - ((a.forward || {}).return || 0) || a.name.localeCompare(b.name));
  return { rows, tnStack, armed, mnRunner };
}
PAGES.strategies = {
  needs: (R) => [["/api/strategies"], ["/api/apex2"], ["/api/mainnet"], ["/api/papers"]].concat(R.tab === "research" || R.tab === "pipeline" ? [["/api/research"], ["/api/ideas"]] : []).concat(R.tab === "research" ? [["/api/controls"]] : []),
  render(R) {
    if (R.tab === "research") return researchHtml();
    if (R.tab === "copy") return `<div class="row"><section class="card wide"><h2>Copy trading sources</h2>${nc("wallet, vault and lead-trader following", "No copy source is read through the API yet. Hyperliquid wallets and vaults, exchange lead traders, PAMM/MT5 signals and Solana wallets turn on one at a time, each after its own registration.")}</section>
      <section class="card"><h2>Vetting before a dollar</h2><div class="small soft">No martingale or adding into losses; a record that includes a bad month; our size and delay still profit; beats random traders on paper; stops when the copy drifts. These are the rules a source must pass; none is being followed today.</div></section></div>`;
    const P = pipeline(), a2 = D("/api/apex2"), sm = M("/api/strategies");
    if (!P) return `<div class="card">${failNote("/api/strategies", null, "the strategies")}</div>`;
    const active = (r) => r.stage !== "retired" && r.stage !== "idea";          // an idea is not a strategy yet: it shows under Ideas only
    const count = (st) => (st === "all" ? P.rows.filter(active).length : P.rows.filter((r) => r.stage === st).length);
    const shown = UI.stage === "all" ? P.rows.filter(active) : P.rows.filter((r) => r.stage === UI.stage);
    const I = D("/api/ideas"), im = M("/api/ideas");
    const lanes = `<div class="lanes">${STAGES.slice(1).map(([k, t]) => { const rs = P.rows.filter((r) => r.stage === k);
      return `<button class="lane ${UI.stage === k ? "on" : ""}" data-stage="${k}" aria-pressed="${UI.stage === k}"><span class="lane-h"><b>${t}</b>${pill(String(rs.length), STAGE_PILL[k])}</span>${rs.slice(0, 3).map((r) => `<span class="lane-i"><b>${esc(r.name)}</b><span>${r.forward && isNum(r.forward.return) ? pct(r.forward.return) : esc(r.kind)}</span></span>`).join("") || `<span class="lane-i muted">${k === "idea" ? (I ? (I.missing ? "the idea mill has not run" : "no idea queued") : "reading the idea mill…") : k === "live" ? (P.armed ? "nothing live" : "mainnet not armed") : "none"}</span>`}</span></button>`; }).join("")}</div>`;
    const kp = `<section class="kpis">
      ${kpi("On the testnet", count("testnet"), P.tnStack ? `parts of ${esc(P.tnStack.name)}` : "", src("Strategy records", sm.at, sm.cached))}
      ${kpi("On paper", count("paper"), "scored forward, no real orders", src("Strategy records", sm.at, sm.cached))}
      ${kpi("Live", count("live"), P.armed ? `parts of ${esc(P.mnRunner)}` : "mainnet pilot not armed", src("Mainnet config", M("/api/mainnet").at))}
      ${kpi(tip("Trial count", "Every test ever run counts, so a lucky result among many tries is not mistaken for an edge"), a2 ? num(a2.trials, 0) : DASH, "every test ever run", a2 ? src("Registry trial count", M("/api/apex2").at, M("/api/apex2").cached) : failNote("/api/apex2", null, "the trial count"))}
    </section>`;
    const chips = `<div class="chips" role="group" aria-label="Stage">${STAGES.map(([k, t]) => `<button data-stage="${k}" class="${UI.stage === k ? "on" : ""}" aria-pressed="${UI.stage === k}">${t}<span class="c">${count(k)}</span></button>`).join("")}</div>`;
    const ideaNote = UI.stage !== "idea" ? "" : !I ? failNote("/api/ideas", null, "the idea mill") : I.missing ? nc("idea mill", "No state/ideas folder yet: the idea mill job (System › Jobs) writes its queue there.")
      : `<span class="small muted">Hypotheses from the idea mill (apex/idea_mill.py): none is a trial until it is registered in the research log. Triage is the hostile reviewer's score where it ran; it orders reading and passes or kills nothing.</span>${src(`Idea mill, ${(I.runs || []).length} run${(I.runs || []).length === 1 ? "" : "s"} in ${I.source}`, im.at, im.cached)}`;
    const table = UI.stage === "idea" ? tbl([
      { h: "Idea", f: (r) => `<b>${esc(r.name)}</b>` }, { h: "Lens", f: (r) => esc(r.kind) },
      { h: "Premise", f: (r) => `<span class="small soft">${esc(String(r.what || "").slice(0, 220))}${String(r.what || "").length > 220 ? "…" : ""}</span>` },
      { h: "Triage", tip: "The triage recorded for the idea, or the hostile reviewer's 0 to 10 score that it deserves a test", f: (r) => ideaTriage(r.idea) },
      { h: "Run", f: (r) => (r.idea.created ? day(r.idea.created) : esc(r.idea.file || "")) },
    ], shown, { empty: "No idea queued.", click: (r) => `data-strategy="${esc(r.name)}"` }) : tbl([
      { h: "Strategy", f: (r) => `<b>${esc(r.name)}</b>` }, { h: "Family", f: (r) => esc(r.kind) }, { h: "Stage", f: (r) => pill(r.stage, STAGE_PILL[r.stage]) },
      { h: "Tested", tip: "How it did on history it had never seen, before any paper trading", f: (r) => pill(r.tested, { passed: "ok", promising: "info", weak: "warn", failed: "bad" }[r.tested] || "") },
      { h: "Forward return", n: 1, tip: "Its record since it started paper trading at real prices", f: (r) => pct((r.forward || {}).return) },
      { h: "Weeks", n: 1, f: (r) => num((r.forward || {}).weeks, 1) }, { h: "Verdict", f: (r) => verdictPill((r.forward || {}).verdict) },
    ], shown, { empty: "Nothing at this stage.", click: (r) => `data-strategy="${esc(r.name)}"` });
    const stacks = `<section class="card full"><h2>Combined books (stacks)</h2>${tbl([
      { h: "Stack", f: (s) => `<b>${esc(s.name)}</b> ${s.testnet ? pill("testnet copies it", "ok") : ""}` }, { h: "Started", f: (s) => (s.started ? day(s.started) : DASH) },
      { h: "Return", n: 1, f: (s) => pct(s.return) }, { h: "Last 24 h", n: 1, f: (s) => pct(s.last_24h) }, { h: "Parts", n: 1, f: (s) => `${s.fully_tested}/${s.n} passed` }], D("/api/strategies").stacks || [])}
      ${a2 && a2.runners ? `<span class="small muted">Runners: ${esc((a2.runners.stack || []).join(", "))}</span>` : ""}${src("Strategy records and paper runners", sm.at, sm.cached)}</section>`;
    return kp + lanes + chips + `<div class="row"><section class="card full"><h2>Pipeline: idea to live <span class="aside">${src("Strategy records, registry and mainnet config", sm.at, sm.cached)}</span></h2>${ideaNote}${table}<span class="small muted">Tap a row for its record. Short paper records are a direction, not proof.</span></section></div><div class="row">${stacks}</div>`;
  },
};
function ideaTriage(x) {
  const t = (x && x.triage) || {}, st = String(t.status || "not triaged");
  const k = /^reviewed/.test(st) ? (isNum(t.survival) ? (t.survival >= 6 ? "ok" : t.survival >= 4 ? "warn" : "bad") : "info") : /not triaged/.test(st) ? "" : /reject|kill|drop/i.test(st) ? "bad" : "info";
  return pill(st, k);
}
function strategyDrawer(name) {
  const P = pipeline(), r = P && P.rows.find((x) => x.name === name);
  if (!r) return `<div class="muted">Not in this read.</div>`;
  if (r.idea) {
    const x = r.idea, t = x.triage || {};
    return `<div class="chips">${pill("idea", STAGE_PILL.idea)} ${pill(x.lens || "idea")} ${ideaTriage(x)}</div><p class="md">${esc(x.premise || "")}</p>
      <div class="card"><h2>The rule as proposed</h2>${[["Signal", x.signal], ["Who loses", x.counterparty], ["Universe", x.universe], ["Horizon", x.horizon], ["Cost", x.cost_estimate], ["What would prove it wrong", x.falsifier]]
        .filter((p) => p[1]).map((p) => line(esc(p[0]), `<span class="small soft">${esc(p[1])}</span>`)).join("")}</div>
      ${t.why ? `<div class="card"><h2>Triage</h2>${line("Status", ideaTriage(x))}${line("Strongest objection", `<span class="small soft">${esc(t.why)}</span>`)}${t.restates ? line("Restates", esc(t.restates)) : ""}</div>` : ""}
      ${src(`Idea mill run ${x.file}`, M("/api/ideas").at, M("/api/ideas").cached)}<span class="small muted">A hypothesis, not a trial: it is tested only after it is registered.</span>`;
  }
  const f = r.forward || {}, S = D("/api/strategies") || {}, papers = D("/api/papers"), pb = papers && (papers.books || []).find((b) => b.name === name);
  const shares = (S.stacks || []).filter((s) => s.shares && s.shares[name]).map((s) => line(`Share in ${esc(s.name)}`, `${num(s.shares[name].share, 3)} <span class="small muted">${esc(s.shares[name].why || "")}</span>`)).join("");
  return `<div class="chips">${pill(r.stage, STAGE_PILL[r.stage])} ${pill(r.kind)} ${pill("tested: " + r.tested)}</div>
    <p class="md">${esc(r.what || "")}</p>${r.guide ? `<p class="small soft">${esc(typeof r.guide === "string" ? r.guide : r.guide.plain || r.guide.what || JSON.stringify(r.guide))}</p>` : ""}
    <div class="card"><h2>Forward record</h2>${line("Return", pct(f.return))}${line("Weeks", num(f.weeks, 1))}${line("Worst drop", upct(f.dd, 2))}${line("Trades", num(f.trades, 0))}${line("Verdict", verdictPill(f.verdict))}${line("Verdict due", f.due ? day(f.due) : DASH)}
      ${pb && pb.curve && pb.curve.length > 1 ? lineChart(pb.curve.map((p) => [p[0], p[1] - 1]), { zero: true, sign: true, fmt: (v) => upct(v, 1), label: "growth" }) : ""}${src("Paper scoring and strategy records", M("/api/strategies").at)}</div>
    ${r.stacks && r.stacks.length ? `<div class="card"><h2>In stacks</h2><div class="small">${esc(r.stacks.join(", "))}</div>${shares}</div>` : ""}
    ${r.registry ? `<div class="card"><h2>Registry</h2>${line("Status", pill(r.registry.status))}${line("Source", `<span class="mono">${esc(r.registry.source)}</span>`)}</div>` : ""}`;
}
function researchHtml() {
  const R = D("/api/research"), S = D("/api/strategies"), a2 = D("/api/apex2"), rm = M("/api/research");
  if (!R) return `<div class="card">${failNote("/api/research", null, "the research records")}</div>`;
  const c = R.counts || {}, desk = (S && S.desk) || {};
  const job = (((D("/api/controls") || {}).jobs) || []).find((j) => j.id === "research_queue");
  return `<section class="kpis">
    ${kpi("Registered", num((c.shadow || 0) + (c.funded || 0) + (c.no_venue || 0), 0), "in the registry, not retired", src("Registry", rm.at, rm.cached))}
    ${kpi("Retired", num(c.retired || 0, 0), "tested and dropped", src("Registry", rm.at, rm.cached))}
    ${kpi("Studies run", num((R.studies || []).length, 0), "research queue runs", src("reports/research", rm.at, rm.cached))}
    ${kpi("Trial count", a2 ? num(a2.trials, 0) : DASH, "every test ever run counts", a2 ? src("Registry trial count", M("/api/apex2").at) : "")}</section>
    <div class="row"><section class="card wide"><h2>Studies <span class="aside">${job ? jobButton(job) : ""}</span></h2>${tbl([
      { h: "Study", f: (s) => `<b>${esc(s.study)}</b>` }, { h: "Ran", f: (s) => when(s.ran) }, { h: "Verdict", f: (s) => statusPill(s.verdict) }, { h: "Last line", f: (s) => `<span class="small soft">${esc((s.lines || []).slice(-1)[0] || "")}</span>` }],
      (R.studies || []).slice(0, 12), { empty: "No research runs on record." })}</section>
    <section class="card"><h2>Estate ledger verdicts</h2>${(R.clusters || []).slice(0, 10).map((x) => line(`<b>${esc(x.clusters)}</b> ${esc(x.title)}`, pill(x.tag, { pass: "ok", fail: "bad" }[x.tag] || ""))).join("") || '<div class="muted small">No clusters recorded.</div>'}
      ${R.ledger ? src(`Tamper-evident ledger: ${R.ledger.entries ?? "?"} entries, last`, tms(R.ledger.last)) : ""}</section></div>
    <div class="row"><section class="card full"><h2>Signals being scored against their bar</h2>${tbl([
      { h: "Scorer", f: (x) => esc(x.scorer) }, { h: "Signal", f: (x) => `<b>${esc(x.signal)}</b>` }, { h: "Days", n: 1, f: (x) => num(x.days, 0) },
      { h: "t", n: 1, tip: "How many standard errors the result is from zero; the bar is the level it must clear", f: (x) => num(x.t, 2) }, { h: "Bar", n: 1, f: (x) => num(x.bar, 2) }], (desk.cells || []).slice(0, 12), { empty: "No signal cells in this read." })}
</section></div>
    <div class="row">${ideaRunsHtml()}</div>`;
}

function ideaRunsHtml() {
  const I = D("/api/ideas"), im = M("/api/ideas");
  if (!I) return `<section class="card full"><h2>Idea mill</h2>${failNote("/api/ideas", null, "the idea mill")}</section>`;
  if (I.missing) return `<section class="card full"><h2>Idea mill</h2>${nc("idea mill", "No state/ideas folder yet: the idea mill job (System › Jobs) writes its queue there.")}</section>`;
  return `<section class="card wide"><h2>Idea mill runs <a class="aside" href="#/strategies/pipeline" data-stage="idea">Ideas stage ›</a></h2>${tbl([
    { h: "Run", f: (r) => `<span class="mono small">${esc(r.file)}</span>` }, { h: "Made", f: (r) => when(r.created) }, { h: "Kind", f: (r) => esc(r.kind || (r.error ? "unreadable" : "")) },
    { h: "Queued", n: 1, f: (r) => num(r.queued, 0) }, { h: "Screened out", n: 1, f: (r) => num(r.rejected, 0) },
    { h: "Errors", f: (r) => (r.errors && r.errors.length ? `<span class="small warn-t">${esc(r.errors.join(", "))}</span>` : "") }], (I.runs || []).slice(0, 12), { empty: "No run saved yet." })}
    ${src(`Idea mill queues in ${I.source}: ${num(I.total, 0)} distinct ideas`, im.at, im.cached)}</section>
    <section class="card"><h2>Desk notes sent with the runs</h2>${(I.notes || []).length ? I.notes.map((n) => `<details><summary class="small"><span class="mono">${esc(n.file)}</span> · ${when(n.mtime)}</summary><pre class="block">${esc(n.text)}</pre></details>`).join("") : '<div class="muted small">No notes_*.md in the folder.</div>'}</section>`;
}

// ---------------------------------------------------------------- Risk: what can hurt us
PAGES.risk = {
  needs: () => [["/api/desk"], ["/api/overview"], ["/api/runners"], ["/api/mainnet"], ["/api/apex2"]],
  render() {
    const A = acc(), a2 = D("/api/apex2"), a2m = M("/api/apex2");
    const R = A.ok || UI.money === "live" ? riskOf(A) : null;
    const s = A.ok ? src(A.src, A.at, A.cached) : "";
    let limits;
    if (!A.ok && UI.money !== "live") limits = accNote(A);
    else {
      const mnc = ((D("/api/mainnet") || {}).config) || {};
      const title = UI.money === "live" ? `Mainnet limits${R && R.armed ? "" : ", not armed"}` : UI.money === "testnet" ? `Testnet limits, ${esc(tnName() || "")}` : `Paper limits, ${esc(A.name || "")}`;
      const g = [];
      if (R) {
        g.push(gauge(tip("Drawdown", "Fall from the highest point since the count began"), R.dd, R.ddLimit, (v) => upct(v), { rule: UI.money === "live" ? null : R.ruleWhy, none: UI.money === "live" && !R.armed ? "not trading" : "not read" }));
        g.push(gauge(tip("Day loss", "Loss over the last 24 hours, against the day-loss limit"), isNum(R.day) ? Math.max(0, -R.day) : null, R.dayLimit, (v) => upct(v), { rule: UI.money === "live" ? null : R.ruleWhy, none: UI.money === "live" && !R.armed ? "not trading" : "not read" }));
        if (UI.money === "live") {
          g.push(gauge(tip("Gross exposure", "Everything held as a multiple of the account"), R.gx, RULES.mainnet.gross, (v) => num(v, 2) + "x", { rule: RULES.mainnet.why, none: A.ok ? "nothing held" : "account not read" }));
          g.push(gauge(tip("Largest coin", "The biggest single position as a share of the account"), R.top ? R.top.share : null, RULES.mainnet.coin, (v) => upct(v, 0), { rule: RULES.mainnet.why, none: A.ok ? "nothing held" : "account not read" }));
        } else {
          g.push(gauge(tip("Gross exposure", "Everything held as a multiple of the account"), R.gx, null, (v) => num(v, 2) + "x", { note: "No gross limit is served for this book." }));
          g.push(gauge(tip("Model margin", "Margin the runner models against its trigger, where the hourly watch cuts the book back"), R.margin, R.marginTrigger, (v) => upct(v, 0), { none: "not read" }));
          if (R.top) g.push(line(`Largest coin: ${esc(R.top.coin)}`, upct(R.top.share, 1) + " of the account"));
        }
      }
      limits = `<section class="card"><h2>${title}</h2>${g.join("")}${UI.money === "live" ? src("Mainnet config", M("/api/mainnet").at, M("/api/mainnet").cached) + (A.ok ? s : "") : s}
        ${UI.money === "live" && isNum(mnc.cap_usd) ? `<span class="small muted">Sized on at most ${usd(mnc.cap_usd)} (hard cap ${usd((D("/api/mainnet") || {}).hard_cap)}).</span>` : ""}
        ${R && isNum(R.stopDd) ? `<span class="small muted">The runner's own stop counts from its all-time peak: ${upct(R.stopDd)} now.</span>` : ""}</section>`;
    }
    // liquidation distance
    let liq;
    if (UI.money === "paper") liq = `<div class="muted small">Paper books hold no exchange margin, so there is no liquidation price.</div>`;
    else if (R && Array.isArray(R.liq) && R.liq.length) liq = tbl([{ h: "Coin", f: (x) => `<b>${esc(x.coin)}</b>` }, { h: "Side", f: (x) => sidePill(x.side) }, { h: "Liquidation", n: 1, f: (x) => px(x.liq) }, { h: "Mark", n: 1, f: (x) => px(x.mark) }, { h: "Distance", n: 1, f: (x) => upct(x.dist) }], R.liq) + s;
    else if (UI.money === "live" && a2 && a2.liquidation) {
      const L = a2.liquidation, rows = Object.entries(L.liq || {}).map(([coin, v]) => ({ coin, ...v })).sort((x, y) => (x.dist ?? 9) - (y.dist ?? 9));
      liq = `${(L.near || []).length ? `<div class="warn-t">Near: ${esc(L.near.join(", "))}</div>` : ""}${tbl([{ h: "Coin", f: (x) => `<b>${esc(x.coin)}</b>` }, { h: "Liquidation", n: 1, f: (x) => px(x.liq_px) }, { h: "Mark", n: 1, f: (x) => px(x.mark) }, { h: "Distance", n: 1, f: (x) => upct(x.dist) }], rows, { empty: "No position has a liquidation price." })}${src("Mainnet liquidation watch", tms(L.at))}`;
    } else if (UI.money === "live") liq = nc("mainnet liquidation watch", "Written at each mainnet account read (state/mainnet/liq_watch.json); it appears once the mainnet loop runs.");
    else liq = R ? `<div class="muted small">No position has a liquidation price in this read.</div>${s}` : "";
    // clone groups
    const cg = a2 && a2.clone_groups;
    const clones = !a2 ? failNote("/api/apex2", null, "the clone guard") : cg && cg.error ? `<div class="err">The clone guard could not run: ${esc(cg.error)}</div>`
      : `${(cg.groups || []).length ? cg.groups.map((g) => line(esc(g.join(", ")), pill("one bet", "warn"))).join("") : '<div class="muted small">No group of books moves together over the window.</div>'}
        ${(cg.too_little_history || []).length ? `<span class="small muted">Too little shared history to judge: ${esc(cg.too_little_history.join(", "))}</span>` : ""}
        <span class="small muted">Books whose daily returns correlate ${num(cg.threshold, 2)} or more over ${cg.window_days} days count once: each group is capped at its largest member.</span>${src("Clone guard over " + (cg.source || "the shadow books"), tms(cg.at), a2m.cached)}`;
    // protection
    const o = D("/api/overview") || {}, t = o.testnet || {}, fast = t.fast || {};
    const prot = [];
    if (UI.money === "testnet") {
      prot.push(line(tip("5-minute limit watch", "Checks the limits every 5 minutes between the hourly passes"), fast.status ? `${statusPill(fast.status)} ${ago(tms(fast.ran))}` : pill("no record")));
      if ((fast.reasons || []).length) prot.push(`<div class="small warn-t">${esc(fast.reasons.join("; "))}</div>`);
      if (t.refused) prot.push(line("Refusal", pill("holding", "bad")));
    }
    prot.push(stopsProt(a2, a2m));
    prot.push(clockProt(a2, a2m));
    // stop everything
    const h = haltTarget();
    const stopAll = VIEWER ? '<div class="muted small">View-only link: no controls.</div>' : h ? `<div class="toolbar">${act(h.action, h.params, h.on ? "Lift HALT" : "HALT: reductions only", `halt ${h.on ? "on" : ""}`)}${act(h.fl.action, h.fl.params, h.fl.on ? "Lift FLATTEN" : "FLATTEN: close everything", h.fl.on ? "danger on" : "danger solid")}</div>
      <span class="small muted">For ${esc(UI.money === "live" ? "the mainnet copy" : runnerLabel(h.name || ""))}. Each asks you first; Flatten asks you to type a phrase. ${h.on ? pill("HALT is on", "warn") : ""} ${h.fl.on ? pill("FLATTEN is on", "bad") : ""}</span>`
      : `<div class="muted small">Reading which runner this money trades…</div>`;
    const flags = (o.flags || []).length ? `<div class="small">In force now: ${o.flags.map((f) => pill(`${f.flag} · ${runnerLabel(f.runner)}`, "warn")).join(" ")}</div>` : "";
    return `<div class="row">${limits}<section class="card"><h2>${tip("Liquidation distance", "How far prices must move before the exchange would close a position")}</h2>${liq}</section></div>
      <div class="row"><section class="card"><h2>Books that move together count once</h2>${clones}</section><section class="card"><h2>Protection when the machine is off</h2>${prot.join("")}</section></div>
      <div class="row"><section class="card full"><h2>Stop everything</h2>${stopAll}${flags}</section></div>`;
  },
};

function stopsProt(a2, a2m) {
  if (UI.money === "paper") return line("Exchange stops", '<span class="small muted">Paper books rest no order on an exchange</span>');
  if (!a2) return failNote("/api/apex2", null, "the exchange stop record");
  const ST = stopsFor(UI.money);
  if (!ST || (ST.error && !ST.source)) return `<div class="err">Exchange stops could not be read: ${esc((ST && ST.error) || "no record in this read")}</div>`;
  const n = (ST.resting || []).length, bad = Object.keys(ST.failed || {}), out = [];
  out.push(line(tip(`Exchange stop on every leg${isNum(ST.pct) ? `, ${upct(ST.pct, 0)} from price` : ""}`, "A reduce-only stop resting on Hyperliquid for each position (apex/live/exch_stops.py). It works while this PC is off. Wide on purpose: a normal hedged day does not close single legs."),
    ST.on ? pill("on", "ok") : n ? pill(`off · ${n} still resting`, "warn") : pill("off", "bad")));
  // Read-only (2026-11-20): how the per-leg sizing is set in the mainnet config. There is no control for it here or anywhere in this app.
  if (typeof ST.by_weight === "boolean") out.push(line(tip("Stops sized by weight", "Off: every stop sits the same distance from the price. On: each stop sits so that one position loses at most this share of the account if it triggers, never nearer than 10% from the price. Set outside this app."),
    `${ST.by_weight ? pill("on", "ok") : pill("off")} <span class="small muted">${isNum(ST.leg_loss) ? `at most ${upct(ST.leg_loss, 1)} of the account per position` : "the per-position share could not be read"}</span>`));
  if (ST.on || n) out.push(line("Resting now", `<span class="num">${n}</span> <span class="small muted">${ST.ran ? "recorded " + ago(tms(ST.ran)) : "none placed yet"}</span>`));
  if (bad.length) out.push(`<div class="small warn-t">Not placed or not cancelled: ${esc(bad.join(", "))}</div>`);
  if ((ST.gone || []).length) out.push(`<div class="small soft">Gone since the sync before (fired, or cancelled on the exchange): ${esc(ST.gone.join(", "))}</div>`);
  if (ST.error) out.push(`<div class="small warn-t">${esc(ST.error)}</div>`);
  if (!ST.on) out.push(`<span class="small muted">Off: while the PC is off nothing closes a position. The owner turns it on with ${esc(ST.switch)}; this app cannot.</span>`);
  return out.join("") + src(`Stop record ${ST.source}`, a2m.at, a2m.cached);
}
function clockProt(a2, a2m) {
  const label = tip("PC clock against Hyperliquid's", "Orders carry a time the exchange checks, and every age and limit check here uses this PC's clock. Measured hourly from the exchange's own time.");
  if (!a2) return "";
  const ck = a2.clock;
  if (!ck || ck.error) return `<div class="err">The clock check could not be read: ${esc((ck && ck.error) || "not in this read")}</div>`;
  if (!ck.measured) return line(label, pill("not measured yet", "warn")) + `<span class="small muted">The hourly tick measures it (hl_status.record_clock) into ${esc(ck.source)}.</span>`;
  const a = Math.abs(ck.skew_s), k = (ck.bad || []).length ? "bad" : isNum(ck.warn_s) && a > ck.warn_s ? "warn" : "ok";
  return line(label, `${pill(`${ck.skew_s > 0 ? "+" : ck.skew_s < 0 ? "−" : ""}${num(a, 1)} s`, k)} <span class="small muted">measured ${ago(tms(ck.at))}</span>`)
    + (ck.bad || []).map((b) => `<div class="small warn-t">${esc(b)}</div>`).join("")
    + `<span class="small muted">Plus means this PC is ahead. Alert past ${num(ck.warn_s, 0)} s twice in a row, or ${num(ck.hard_s, 0)} s once.</span>${src("Clock check in " + ck.source, a2m.at, a2m.cached)}`;
}

// ---------------------------------------------------------------- Treasury: where is the money
PAGES.treasury = {
  needs: (R) => (R.tab === "venues" ? [["/api/apex2"], ["/api/desk"], ["/api/mainnet"]] : R.tab === "desk" ? [] : [["/api/portfolio"], ["/api/mainnet"], ["/api/runners"], ["/api/apex2"], ["/api/desk"]]),
  render(R) {
    if (R.tab === "desk") return `<div class="row"><section class="card full"><h2>Exchange desk</h2><p class="md">When Intafaced's exchange runs, this shows what its users hold against the house: net client exposure by market, the hedge APEX holds on each venue, the insurance fund and reserves, and fee income.</p>
      ${nc("exchange desk", "Needs the venue layer and a decision on which client flow the house carries. No figure exists yet, so none is shown.")}</section></div>`;
    if (R.tab === "venues") return venuesPage();
    const pf = D("/api/portfolio"), pm = M("/api/portfolio"), mn = D("/api/mainnet"), a2 = D("/api/apex2");
    let bal;
    if (UI.money === "paper") {
      const rr = runnerRows().filter((r) => !r.testnet && !r.error), rm = M("/api/runners");
      bal = rr.length ? tbl([{ h: "Paper book", f: (r) => `<b>${esc(r.name)}</b>` }, { h: "Balance", n: 1, f: (r) => usd(r.equity) }, { h: "Return", n: 1, f: (r) => pct(r.return) }, { h: "Last pass", f: (r) => ago(isNum(r.ran_age_s) && rm.at ? rm.at - r.ran_age_s * 1000 : null) }], rr) + src("Paper runner files (simulated money)", rm.at, rm.cached) : failNote("/api/runners", null, "the paper books");
    } else {
      const venue = UI.money === "live" ? "mainnet" : "testnet";
      const rows = pf ? (pf.accounts || []).filter((a) => a.venue === venue) : null;
      bal = !rows ? failNote("/api/portfolio", null, "the accounts") : tbl([
        { h: "Account", f: (a) => `<b>${esc(a.name)}</b><div class="small muted">${esc(a.note || "")}</div>` },
        { h: "Balance", n: 1, f: (a) => (a.ok ? usd(a.equity) : a.address_short ? `<span class="err">${esc(a.error || "not read")}</span>` : "not connected") },
        { h: "State", f: (a) => statusPill(a.status) }, { h: "Runs", f: (a) => esc(a.stack || "–") }, { h: "Cap", n: 1, f: (a) => (isNum(a.cap_usd) ? usd(a.cap_usd) : DASH) }], rows, { empty: "No account for this money." }) + src(`Hyperliquid ${venue} accounts`, pm.at, pm.cached);
    }
    const accBy = Object.fromEntries((((a2 && a2.accounts) || {}).items || []).map((i) => [i.key, i.status]));
    const others = a2 ? (a2.venues || []).filter((v) => v.order_path !== "live").map((v) => line(`<b>${esc(v.label)}</b>`, pill(accBy[v.name] || "not set up", ACC_PILL[accBy[v.name]] || ""))).join("") : "";
    const rd = mn && mn.readiness, items = (rd && rd.items) || [];
    const who = { owner: pill("you", "warn"), system: pill("automatic") };
    const golive = !mn ? failNote("/api/mainnet", null, "the mainnet readiness") : `${line("State", mn.armed ? pill("Armed: real money trades", "bad") : pill("Not armed", "warn"))}
      ${items.length ? items.map((i) => line(`${esc(i.label || i.key)}${!i.ok && i.todo ? `<div class="small muted">${esc(i.todo)}</div>` : i.detail ? `<div class="small muted">${esc(i.detail)}</div>` : ""}`, i.ok ? pill("green", "ok") : who[i.who] || pill("red", "bad"))).join("") : '<div class="muted small">No readiness check saved yet: run "Check mainnet readiness" from System › Jobs.</div>'}
      ${rd && rd.ran ? src("Last readiness check", tms(rd.ran)) : ""}<span class="small muted">Only you arm a venue, from the classic view's Go live page. This page never arms it. APEX's keys trade but never withdraw.</span>`;
    const al = mn && mn.allocation;
    const rot = !mn ? "" : al ? tbl([{ h: "Sleeve", f: (r) => `<b>${esc(r[0])}</b>` }, { h: "Testnet share", n: 1, tip: "The share the allocator gives it on the testnet now", f: (r) => num(r[1].share, 3) },
      { h: "Mainnet share", n: 1, tip: "The share real money is allowed, as you approved it", f: (r) => num(r[1].mainnet, 3) }, { h: "Why", f: (r) => `<span class="small soft">${esc(r[1].why || "")}</span>` }],
      Object.entries(al.sleeves || {}).filter((r) => (r[1].share || 0) > 0 || (r[1].mainnet || 0) > 0)) + `${line("Carry lever, mainnet", isNum(al.mainnet_carry) ? num(al.mainnet_carry, 2) + "x" : DASH)}${src(`Allocator, ${al.day || ""}`, M("/api/mainnet").at)}`
      : `<div class="err">${esc(mn.allocation_error || "No allocation in this read.")}</div>`;
    return `<div class="row"><section class="card wide"><h2>Balances: ${esc(moneyWord())}</h2>${bal}${UI.money === "paper" ? "" : `<h2>Other venues and wallets</h2>${others || failNote("/api/apex2", null, "the venue list")}${others ? nc("balances on other venues, cold treasury and Solana wallets", "Each turns on when its account or wallet is set up and the venue layer reads it.") : ""}`}</section>
      <section class="card"><h2>Hyperliquid mainnet: go live</h2>${golive}</section></div>
      <div class="row"><section class="card wide"><h2>${tip("Capital rotation", "How the allocator spreads the money across strategies, and what real money is allowed")}</h2>${rot}</section>
      <section class="card"><h2>Transfers and profit sweeps</h2>${ledgerHtml(a2)}</section></div>`;
  },
};
const isTnRow = (r) => r.testnet === true || /testnet/i.test(String(r.network || r.venue || r.account || ""));
function ledgerHtml(a2) {
  if (UI.money === "paper") return '<div class="muted small">Paper books are simulated: no money is moved in or out of them.</div>';
  if (!a2) return failNote("/api/apex2", null, "the treasury ledger");
  const lg = a2.ledger, am = M("/api/apex2");
  if (!lg || lg.error) return `<div class="err">The treasury ledger could not be read: ${esc((lg && lg.error) || "not in this read")}</div>`;
  if (!(lg.files || []).length) return nc("profit sweep to the cold treasury and the transfers log", "Nothing is recorded in state/treasury yet. Sweeps are made by hand (phase 4); nothing moves money from this app.");
  const rows = (lg.rows || []).filter((r) => (UI.money === "testnet") === isTnRow(r));
  const amt = (r) => { const v = [r.usd, r.amount_usd, r.amount].find(isNum); return isNum(v) ? usd(v, 2) : DASH; };
  return tbl([
    { h: "Time", f: (r) => when(r.t || r.at || r.time || r.ts) }, { h: "What", f: (r) => `<b>${esc(r.kind || r.type || r.action || "transfer")}</b>` },
    { h: "From", f: (r) => `<span class="small soft">${esc(r.from || "")}</span>` }, { h: "To", f: (r) => `<span class="small soft">${esc(r.to || "")}</span>` },
    { h: "Amount", n: 1, f: amt }, { h: "Note", f: (r) => `<span class="small muted">${esc(r.note || r.why || "")}</span>` }], rows.slice(0, 40), { empty: `Nothing recorded for the ${esc(MONEY[UI.money])} money.` })
    + `${lg.unreadable ? `<span class="small warn-t">${lg.unreadable} line(s) could not be read.</span>` : ""}${src(`Ledger ${lg.source}: ${lg.files.join(", ")}`, am.at, am.cached)}<span class="small muted">A record only: this app moves no money.</span>`;
}
const ACC_PILL = { connected: "ok", demo: "info", "not set up": "" };
function checklistHtml(a2) {
  const ac = a2.accounts, m = M("/api/apex2");
  if (!ac || ac.error) return `<h2>Your setup checklist</h2><div class="err">The checklist could not be built: ${esc((ac && ac.error) || "not in this read")}</div>`;
  const c = ac.counts || {};
  return `<h2>Your setup checklist <span class="aside">${pill(`${c.connected || 0} of ${ac.total} connected`, c.connected === ac.total ? "ok" : "warn")}${c.demo ? " " + pill(`${c.demo} demo`, "info") : ""}</span></h2>
    ${(ac.items || []).map((i) => line(`<b>${esc(i.label)}</b><div class="small muted">${esc(i.status === "not set up" ? i.how : i.seen)}</div>`, pill(i.status, ACC_PILL[i.status] || ""))).join("")}
    <span class="small muted">Worked out from what this checkout can see: the mainnet config (only whether each address is set, never the address) and each venue profile's order path. Keys go into the launcher on the server or PC, never into this app. Every key: trading on, withdrawals off, IP allow-list.</span>
    ${src("Mainnet config, venue profiles and state files", m.at, m.cached)}`;
}
function venuesPage() {
  const a2 = D("/api/apex2"), m = M("/api/apex2");
  if (!a2) return `<div class="card">${failNote("/api/apex2", null, "the venue profiles")}</div>`;
  const unv = (v, field, html) => html + ((v.unverified || []).includes(field) ? `<span class="chip-unv" title="Not yet confirmed in the account: check before money moves">unverified</span>` : "");
  const carry = (v) => v.carry === "funding" ? (isNum(v.interval_h) ? `funding every ${v.interval_h} h` : "funding") : v.carry === "swap" ? `daily swap${isNum(v.triple_swap_weekday) ? `, triple on ${["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][v.triple_swap_weekday]}` : ""}` : esc(v.carry || "none");
  const cost = (v) => isNum(v.commission_per_lot_side) ? `$${num(v.commission_per_lot_side, 2)} a lot a side` : `${num(v.taker_bp, 1)} / ${num(v.maker_bp, 1)} bp`;
  return `<div class="row"><section class="card full"><h2>Venue profiles <span class="aside">${src("Venue profiles and market calendar", m.at, m.cached)}</span></h2>${tbl([
    { h: "Venue", f: (v) => `<b>${esc(v.label)}</b><div class="small muted">${esc((v.kinds || []).join(", "))}</div>` },
    { h: "Carry is paid", f: (v) => unv(v, v.carry === "swap" ? "triple_swap_weekday" : "interval_h", carry(v)) },
    { h: "Trading cost", tip: "Taker / maker fee in basis points (1 bp = 0.01%), or commission per lot", f: (v) => unv(v, "taker_bp", cost(v)) },
    { h: "Open now", f: (v) => (v.now ? `${v.now.open ? pill("open", "ok") : pill("closed", "warn")} <span class="small muted">${esc(v.now.why || "")}</span>` : DASH) },
    { h: "Order path", tip: "live: APEX can send orders there; none: no account connected", f: (v) => pill(v.order_path, v.order_path === "live" ? "ok" : "") },
    { h: "Notes", f: (v) => `<span class="small soft">${esc(v.notes || "")}</span>` }], a2.venues || [])}
    <span class="small muted">Fields marked unverified are confirmed in each account before money moves.</span></section></div>
    <div class="row"><section class="card">${checklistHtml(a2)}</section>
    <section class="card"><h2>Connected now</h2>${(a2.venues || []).map((v) => line(esc(v.label), v.order_path === "live" ? pill("connected", "ok") : pill("not connected"))).join("")}</section></div>`;
}

// ---------------------------------------------------------------- System: is everything running
function jobButton(j) {
  if (!j.available) return pill("PC only");
  if (j.running) return pill("running", "warn");
  return act("job.run", { target: j.id, _title: j.title, _desc: j.desc, _level: j.level }, "Run", j.level === "caution" ? "caution small" : "ghost small");
}
PAGES.system = {
  needs(R) {
    if (R.tab === "jobs") return [["/api/controls"]];
    if (R.tab === "logs") return [["/api/logs"]].concat(UI.logName ? [["/api/log", { name: UI.logName, n: 400, grep: UI.logGrep }]] : []);
    if (R.tab === "control") return [["/api/audit", { n: 300 }]];
    if (R.tab === "docs") return [["/api/docs"]].concat(UI.docName ? [["/api/doc", { name: UI.docName }]] : []);
    return [["/api/services"], ["/api/health"], ["/api/overview"], ["/api/controls"], ["/api/testnet"]];
  },
  render(R) {
    if (R.tab === "jobs") {
      const c = D("/api/controls"), cm = M("/api/controls");
      if (!c) return `<div class="card">${failNote("/api/controls", null, "the jobs")}</div>`;
      return `<div class="row"><section class="card full"><h2>Jobs <span class="aside">${src("Job list", cm.at, cm.cached)}</span></h2>${tbl([
        { h: "Job", f: (j) => `<b>${esc(j.title)}</b><div class="small muted">${esc(j.desc)}</div>` },
        { h: "Last run", f: (j) => (j.last ? `${j.last.status === "running" ? "started" : "ran"} ${when(j.last.started)} ${j.last.code == null ? "" : j.last.code === 0 ? pill("finished", "ok") : pill("exit " + j.last.code, "warn")}${j.last.log ? ` <a href="#/system/logs" data-log="${esc(j.last.log)}">output</a>` : ""}` : DASH) },
        { h: "", f: (j) => jobButton(j) }], c.jobs || [])}</section></div>`;
    }
    if (R.tab === "logs") {
      const l = D("/api/logs"), lm = M("/api/logs");
      const list = l ? `<div class="list">${(l.logs || []).slice(0, 60).map((x) => `<a href="#/system/logs" data-log="${esc(x.name)}" class="${UI.logName === x.name ? "on" : ""}"><span class="mono">${esc(x.name)}</span><span class="small muted">${isNum(x.age_s) ? agoText(lm.at - x.age_s * 1000) : ""}</span></a>`).join("")}</div>` : failNote("/api/logs", null, "the log list");
      const lt = UI.logName ? D("/api/log", { name: UI.logName, n: 400, grep: UI.logGrep }) : null;
      const body = !UI.logName ? '<div class="muted small">Pick a log.</div>' : lt ? `<pre class="block">${esc((lt.lines || []).slice().reverse().join("\n"))}</pre>${src(UI.logName + ", newest first, written", lm.at && isNum(lt.age_s) ? Date.now() - lt.age_s * 1000 : null)}` : failNote("/api/log", { name: UI.logName, n: 400, grep: UI.logGrep }, "this log");
      return `<div class="row"><section class="card"><h2>Logs</h2>${list}</section><section class="card wide"><h2>${esc(UI.logName || "Log")}</h2><div class="toolbar"><input class="field" id="log-grep" placeholder="Only lines containing…" value="${esc(UI.logGrep)}" aria-label="Filter lines"><button class="ghost small" id="log-go">Filter</button></div>${body}</section></div>`;
    }
    if (R.tab === "control") {
      const a = D("/api/audit", { n: 300 }), am = M("/api/audit", { n: 300 });
      return `<div class="row"><section class="card full"><h2>Control log <span class="aside">${a ? src("state/app/audit.jsonl", am.at, am.cached) : ""}</span></h2>${!a ? failNote("/api/audit", { n: 300 }, "the control log") : tbl([
        { h: "Time", f: (x) => when(x.t) }, { h: "Action", f: (x) => `<b>${esc(x.action)}</b>` }, { h: "Target", f: (x) => esc((x.params && (x.params.target ?? (typeof x.params.value === "object" ? JSON.stringify(x.params.value) : x.params.value))) ?? "") },
        { h: "Result", f: (x) => (x.ok ? pill("done", "ok") : pill("not done", "bad")) }, { h: "Detail", f: (x) => `<span class="small soft">${esc(x.error || (x.result && (x.result.note || x.result.file)) || "")}</span>` }, { h: "From", f: (x) => `<span class="small muted">${esc(x.client || "")}</span>` }], a.audit || [], { empty: "No controls used yet." })}</section></div>`;
    }
    if (R.tab === "docs") {
      const l = D("/api/docs"), d = UI.docName ? D("/api/doc", { name: UI.docName }) : null;
      const list = l ? `<div class="list">${(l.docs || []).map((x) => `<a href="#/system/docs" data-doc="${esc(x.name)}" class="${UI.docName === x.name ? "on" : ""}"><span class="mono">${esc(x.name)}</span></a>`).join("")}</div>` : failNote("/api/docs", null, "the documents");
      return `<div class="row"><section class="card"><h2>How APEX works</h2>${list}</section><section class="card wide"><h2>${esc(UI.docName || "Document")}</h2>${!UI.docName ? '<div class="muted small">Pick a document.</div>' : d ? `${src(d.name + ", changed", tms(d.mtime))}<pre class="block md" style="max-height:none">${esc(d.text)}</pre>` : failNote("/api/doc", { name: UI.docName }, "this document")}</section></div>`;
    }
    const s = D("/api/services"), sm = M("/api/services"), h = D("/api/health"), o = D("/api/overview"), tn = D("/api/testnet");
    if (!s) return `<div class="card">${failNote("/api/services", null, "the services")}</div>`;
    const loops = s.loops || [], run = loops.filter((l) => l.running === true).length, optIn = loops.filter((l) => /opt-in/.test(l.note || "")).length;
    const fund = (s.ticks || {}).fund || {}, steps = (fund.last || {}).steps || [], m = s.machine || {};
    const bad = (h && h.bad) || [];
    return `<section class="kpis">
      ${kpi("Loops", `${run} of ${loops.length}`, `running${optIn ? `; ${optIn} opt-in` : ""}`, src("Session loops", sm.at, sm.cached))}
      ${kpi("Hourly run", `${steps.length} steps`, fund.last && fund.last.at ? `last ${esc(fund.last.at)}${fund.errors ? ` · ${fund.errors} errors in a row` : ""}` : "no tick on record", src("logs/fund_tick.log", sm.at, sm.cached))}
      ${kpi("Status check", bad.length ? `${bad.length} to look at` : "all clear", h ? `${h.took_s ?? "?"} s, ${(h.lines || []).length} lines` : "", h ? src("hl_status check", tms(h.at)) : "")}
      ${kpi("Machine", isNum(m.disk_free_gb) ? `${num(m.disk_free_gb, 0)} GB free` : esc(m.platform || "–"), `${isNum(m.mem_used_pct) ? `memory ${num(m.mem_used_pct, 0)}% used · ` : ""}Python ${esc(m.python || "?")}`, src("This PC", sm.at, sm.cached))}</section>
      <div class="row"><section class="card wide"><h2>Always running</h2>${tbl([
        { h: "Loop", f: (l) => `<b>${esc(l.label)}</b>` }, { h: "State", f: (l) => (l.running === true ? pill("running", "ok") : l.running === false ? pill("stopped", "bad") : pill(/opt-in/.test(l.note || "") ? "off by design" : "unknown")) },
        { h: "Note", f: (l) => `<span class="small soft">${esc(l.note || "")}</span>` }], loops)}<span class="small muted">A stopped loop is restarted by the keepalive task within 15 minutes.</span></section>
      <section class="card"><h2>Status check ${act("health.refresh", {}, "Check again", "ghost small")}</h2>${bad.length ? bad.map((b) => `<div class="need"><span class="txt">${esc(b)}</span></div>`).join("") : '<div class="muted small">Every line clear.</div>'}
        ${h && (h.blocks || []).length ? `<details><summary class="small">All ${h.blocks.length} checks</summary>${h.blocks.map((b) => line(esc(b.title), `<span class="small soft">${esc(b.text)}</span>`)).join("")}</details>` : ""}</section></div>
      <div class="row"><section class="card wide"><h2>Last hourly run</h2>${tbl([{ h: "Step", f: (x) => esc(x.label) }, { h: "Result", f: (x) => `<span class="small">${esc(x.summary)}</span>` }, { h: "", f: (x) => pill(x.level, { ok: "ok", warn: "warn", bad: "bad", wait: "warn" }[x.level] || "") }], steps, { empty: "No hourly run on record." })}</section>
      <section class="card"><h2>Recorders and heartbeats</h2>${Object.entries(s.tape || {}).map(([k, v]) => line(`Market tape: ${esc(k)}`, isNum(v.age_s) ? agoText(sm.at - v.age_s * 1000) : pill("nothing today"))).join("")}
        ${(s.tasks || []).map((x) => line(esc(x.name), statusPill(x.status))).join("")}
        ${tn && (tn.keepalive || []).length ? `<h2>Keepalive</h2><pre class="block">${esc(tn.keepalive.slice(-6).join("\n"))}</pre>` : ""}</section></div>`;
  },
};

// ---------------------------------------------------------------- a coin: price, our positions and fills, funding, the books holding it
PAGES.coin = {
  needs: (R) => [["/api/desk"], ["/api/runners"], ["/api/candles", { coin: R.coin, interval: UI.interval }]].concat(UI.money === "testnet" ? [["/api/testnet/markets"]] : []),
  render(R) {
    const c = R.coin, A = acc(), dk = D("/api/desk");
    const fills = A.ok ? (A.fills || []).filter((f) => f.coin === c) : [];
    const price = priceHtml(c, fills);
    const tm = D("/api/testnet/markets"), mr = tm && tm.ok ? (tm.rows || []).find((r) => r.coin === c) : null;
    const pos = A.ok && Array.isArray(A.open) ? A.open.filter((p) => p.coin === c || p.coin === c + " spot") : [];
    const holders = dk ? (dk.open || []).filter((p) => p.coin === c) : [];
    const bc = A.ok && A.a && (A.a.by_coin || []).find((r) => r.coin === c);
    return `<div class="row"><section class="card wide"><h2>${esc(c)} price</h2>${price}
      ${mr ? `${line("Testnet price", px(mr.testnet_px))}${line("Mainnet price", px(mr.mainnet_px))}${line("Gap", isNum(mr.gap_bp) ? num(mr.gap_bp, 0) + " bp" : DASH)}${src("Hyperliquid public books", tms(tm.at))}` : ""}
      ${pos.length ? line("Mark on our position", px(pos[0].mark)) : ""}</section>
      <section class="card"><h2>Ours on ${esc(c)}: ${esc(moneyWord())}</h2>${!A.ok ? `<div class="muted small">${esc(A.error || "Reading…")}</div>` : tbl([{ h: "Side", f: (p) => sidePill(p.side) }, { h: "Size", n: 1, f: (p) => qty(p.qty) }, { h: "Entry", n: 1, f: (p) => px(p.entry) }, { h: "P&L", n: 1, f: (p) => susd(p.upnl) }, { h: "Funding paid", n: 1, f: (p) => (isNum(p.funding) ? usd(p.funding, 2) : DASH) }], pos, { empty: "Not held now." })}
        ${bc ? line("Since the reset", `${susd(bc.total)} <span class="small muted">closed ${susd(bc.realized)}, open ${susd(bc.open)}</span>`) : ""}${A.ok ? src(A.src, A.at, A.cached) : ""}</section></div>
      <div class="row"><section class="card wide"><h2>Fills on ${esc(c)}</h2>${tbl([{ h: "Time", f: (f) => when(f.t) }, { h: "Side", f: (f) => sidePill(f.side) }, { h: "Size", n: 1, f: (f) => qty(f.qty) }, { h: "Price", n: 1, f: (f) => px(f.px) }, { h: "Realised", n: 1, f: (f) => susd(f.pnl) }], fills.slice(0, 30), { empty: "No fills on this coin in this read." })}</section>
      <section class="card"><h2>Paper books holding it</h2>${tbl([{ h: "Book", f: (p) => `<b>${esc(p.book)}</b>` }, { h: "Side", f: (p) => sidePill(p.side) }, { h: "Value", n: 1, f: (p) => kusd(p.value) }, { h: "P&L", n: 1, f: (p) => susd(p.upnl) }], holders, { empty: "No paper book holds it." })}
        <span class="small muted">Paper books are simulations, listed here to show which strategies hold the coin.</span></section></div>`;
  },
};

function priceHtml(c, fills) {
  const q = { coin: c, interval: UI.interval }, cm = M("/api/candles", q), cd = cm.body;
  const chips = `<div class="chips" role="group" aria-label="Candle interval">${["15m", "1h", "4h", "1d"].map((i) => `<button data-interval="${i}" class="${UI.interval === i ? "on" : ""}" aria-pressed="${UI.interval === i}">${i}</button>`).join("")}</div>`;
  if (cd === undefined) return chips + (cm.err ? `<div class="nc"><b>Price history unavailable</b><span class="how">${esc(cm.err)}</span></div>` : '<div class="muted small">Reading the price history…</div>');
  if (!cd.ok) return chips + `<div class="nc"><b>Price history unavailable</b><span class="how">${esc(cd.error || "no reason given")}</span></div>${src("Hyperliquid mainnet public candles", cm.at, cm.cached)}`;
  return chips + candleChart(cd.candles, fills, { label: `${c} ${UI.interval} candles` })
    + `<span class="small muted">${fills.length ? `<span class="fm-key buy"></span> our buys <span class="fm-key sell"></span> our sells, ${esc(moneyWord())}, at their fill price. ` : ""}Mainnet prices: testnet fills can sit off the candles.</span>${src(cd.source || "Hyperliquid mainnet public candles", cm.at, cm.cached)}`;
}
function candleChart(rows, fills, o = {}) {
  // Candles in a stretched SVG, as lineChart draws its line; the axis labels and our fills are HTML on top, so they keep their shape.
  rows = (rows || []).filter((r) => Array.isArray(r) && r.slice(0, 5).every(isNum));
  if (rows.length < 2) return `<div class="muted small">Not enough candles to draw yet.</div>`;
  const W = 1000, H = o.h || 220, n = rows.length, step = rows[1][0] - rows[0][0] || 3600e3;
  const x0 = rows[0][0], x1 = rows[n - 1][0] + step;
  const marks = (fills || []).map((f) => ({ t: tms(f.t), px: f.px, side: f.side, qty: f.qty })).filter((f) => isNum(f.t) && isNum(f.px) && f.t >= x0 && f.t <= x1);
  let y0 = Math.min(...rows.map((r) => r[3]), ...marks.map((f) => f.px)), y1 = Math.max(...rows.map((r) => r[2]), ...marks.map((f) => f.px));
  if (y1 - y0 < 1e-12) { y0 -= 1; y1 += 1; }
  const pad = (y1 - y0) * 0.06; y0 -= pad; y1 += pad;
  const X = (t) => ((t - x0) / (x1 - x0)) * W, Y = (v) => (1 - (v - y0) / (y1 - y0)) * H, bw = Math.max(0.6, (W / n) * 0.66);
  let grid = "", labels = "", body = "";
  const dp = Math.min(8, Math.max(0, Math.ceil(-Math.log10((y1 - y0) / 3)) + 1));      // enough digits to tell the axis lines apart
  for (let i = 0; i <= 3; i++) {
    const v = y0 + ((y1 - y0) * i) / 3, y = Y(v);
    grid += `<line x1="0" x2="${W}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}"/>`;
    labels += `<span class="yl" style="top:${((y / H) * 100).toFixed(2)}%">${esc(v.toLocaleString("en-US", { maximumFractionDigits: dp }))}</span>`;
  }
  for (const [t, op, hi, lo, cl] of rows) {
    const xc = X(t + step / 2), k = cl >= op ? "cu" : "cdn", top = Y(Math.max(op, cl)), h = Math.max(0.8, Math.abs(Y(op) - Y(cl)));
    body += `<line class="wick ${k}" x1="${xc.toFixed(1)}" x2="${xc.toFixed(1)}" y1="${Y(hi).toFixed(1)}" y2="${Y(lo).toFixed(1)}"/><rect class="${k}" x="${(xc - bw / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}"/>`;
  }
  const fm = marks.map((f) => { const buy = f.side === "buy" || f.side === "long";
    return `<i class="fm ${buy ? "buy" : "sell"}" style="left:${((X(f.t) / W) * 100).toFixed(2)}%;top:${((Y(f.px) / H) * 100).toFixed(2)}%" title="${esc(`${buy ? "Buy" : "Sell"} ${qty(f.qty).replace(/<[^>]+>/g, "")} at ${px(f.px).replace(/<[^>]+>/g, "")}, ${new Date(f.t).toISOString().replace("T", " ").slice(0, 16)} UTC`)}"></i>`; }).join("");
  const span = x1 - x0, tf = (t) => new Date(t).toLocaleString(undefined, span > 2 * 86400e3 ? { month: "short", day: "numeric" } : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  return `<div class="chartbox" style="height:${H}px" role="img" aria-label="${esc(o.label || "candles")}: from ${esc(px(rows[0][1]).replace(/<[^>]+>/g, ""))} to ${esc(px(rows[n - 1][4]).replace(/<[^>]+>/g, ""))}${marks.length ? `, ${marks.length} of our fills marked` : ""}">
    <div class="plot"><svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><g class="grid">${grid}</g><g class="candles">${body}</g></svg>${labels}${fm}</div>
    <span class="xl l">${esc(tf(x0))}</span><span class="xl r">${esc(tf(x1))}</span></div>`;
}

/* ------------------------------------------------------------------------------------------ the command bar (Ctrl+K) */
function cmdItems() {
  const out = [];
  for (const s of SECTIONS) {
    out.push({ label: s.label, hint: `${s.q} · g ${keyOfSection(s.id)}`, go: `#/${s.id}` });
    for (const [k, t] of s.tabs || []) if (k !== s.tabs[0][0]) out.push({ label: `${s.label} › ${t}`, hint: "page", go: `#/${s.id}/${k}` });
  }
  out.push({ label: "Help for this page", hint: "?", help: true });
  out.push({ label: "Keyboard shortcuts", hint: "g h t m s r y x · ? · Esc", keys: true });
  for (const [k, t] of Object.entries(MONEY)) out.push({ label: `Show ${t} money`, hint: "switch", money: k });
  for (const b of paperBooks()) out.push({ label: `Paper book ${b}`, hint: "switch", money: "paper", paper: b });
  const coins = new Set(), A = acc(), dk = D("/api/desk"), tm = D("/api/testnet/markets");
  for (const p of (A.ok && A.open) || []) coins.add(String(p.coin).replace(/ spot$/, ""));
  for (const p of (dk && dk.open) || []) coins.add(String(p.coin).replace(/ spot$/, ""));
  for (const r of (tm && tm.rows) || []) coins.add(r.coin);
  coins.add("BTC");
  for (const c of [...coins].sort()) out.push({ label: c, hint: "coin", go: `#/coin/${encodeURIComponent(c)}` });
  const S = D("/api/strategies");
  for (const n of Object.keys((S && S.rows) || {}).sort()) out.push({ label: n, hint: "strategy", go: "#/strategies/pipeline", strategy: n });
  for (const j of ((D("/api/controls") || {}).jobs) || []) out.push({ label: j.title, hint: "job", go: "#/system/jobs", job: j });
  return out;
}
let CMD = { items: [], sel: 0 };
function cmdOpen() {
  ensure("/api/controls"); ensure("/api/strategies"); ensure("/api/guide");
  const dlg = $("#cmdk");
  if (!dlg.open) dlg.showModal();
  $("#cmdk-input").value = "";
  cmdFilter();
  $("#cmdk-input").focus();
}
function cmdFilter() {
  const q = $("#cmdk-input").value.trim().toLowerCase();
  const all = cmdItems();
  CMD.items = (q ? all.filter((x) => x.label.toLowerCase().includes(q) || x.hint.toLowerCase().includes(q)) : all).slice(0, 60);
  CMD.sel = Math.min(CMD.sel, Math.max(0, CMD.items.length - 1));
  $("#cmdk-list").innerHTML = CMD.items.map((x, i) => `<li role="option" data-i="${i}" class="${i === CMD.sel ? "sel" : ""}" aria-selected="${i === CMD.sel}"><span>${esc(x.label)}</span><span class="k">${esc(x.hint)}</span></li>`).join("") || '<li class="muted">Nothing matches.</li>';
}
function cmdRun(x) {
  $("#cmdk").close();
  if (!x) return;
  if (x.help) { openHelp(); return; }
  if (x.keys) { openDrawer("keys", "Keyboard shortcuts"); return; }
  if (x.money) { setMoney(x.money); if (x.paper) { UI.paper = x.paper; store.set("paper", x.paper); } scheduleRender(); return; }
  if (x.go) location.hash = x.go;
  if (x.strategy) openDrawer("strategy", x.strategy);
  if (x.job && !VIEWER && x.job.available && !x.job.running) control("job.run", { target: x.job.id, _title: x.job.title, _desc: x.job.desc, _level: x.job.level });
}

/* ------------------------------------------------------------------------------------------ drawer */
function openDrawer(kind, name) { UI.drawer = { kind, name }; renderDrawer(); }
function closeDrawer() { UI.drawer = null; renderDrawer(); }
// The "?" help: plain-English text served by /api/guide (apex/app/guide.py), one section for each page. The coin page uses Trade's.
const helpSection = () => { const r = route().sec; return r === "coin" ? "trade" : r; };
function openHelp() { ensure("/api/guide"); const s = SECTIONS.find((x) => x.id === helpSection()); openDrawer("help", `Help: ${s ? s.label : "this page"}`); $("#drawer-close").focus(); }
function keysHtml(g) {
  const keys = (g && g.keys) || [["g then h", "Home"], ["g then t", "Trade"], ["g then m", "Markets"], ["g then s", "Strategies"], ["g then r", "Risk"], ["g then y", "Treasury"], ["g then x", "System"], ["?", "Open help for this page"], ["Esc", "Close help, a drawer or a dialog"], ["Ctrl+K", "Search and jump"]];
  return `<div class="help"><h3>Keyboard shortcuts</h3>${keys.map((k) => line(`<span class="kbd">${esc(k[0])}</span>`, esc(k[1]))).join("")}<p class="small muted">Shortcuts work when you are not typing in a box. After g, press the second key within two seconds.</p></div>`;
}
function helpHtml() {
  const g = D("/api/guide"), id = helpSection(), h = g && g.sections && g.sections[id];
  if (!g) return failNote("/api/guide", null, "the help text");
  if (!h) return `<div class="muted">No help is written for this page yet.</div>`;
  return `<div class="help"><h3>What this page answers</h3><p>${esc(h.answers)}</p>
    ${h.money ? `<p class="soft">${esc(h.money)}</p>` : ""}
    <h3>What each panel means</h3><dl>${(h.panels || []).map((p) => `<dt>${esc(p[0])}</dt><dd>${esc(p[1])}</dd>`).join("")}</dl>
    <h3>When something is red</h3><dl class="red">${(h.red || []).map((p) => `<dt>${esc(p[0])}</dt><dd>${esc(p[1])}</dd>`).join("")}</dl>
    ${g.reading ? `<p class="small muted">${esc(g.reading)}</p>` : ""}<p class="small muted">Shortcuts: press ? for this help, g then h t m s r y x to jump, Esc to close.</p></div>`;
}
function renderDrawer() {
  const d = $("#drawer"), sc = $("#scrim");
  if (!UI.drawer) { d.hidden = true; sc.hidden = true; return; }
  d.hidden = false; sc.hidden = false;
  $("#drawer-title").textContent = UI.drawer.name;
  $("#drawer-body").innerHTML = UI.drawer.kind === "strategy" ? strategyDrawer(UI.drawer.name) : UI.drawer.kind === "help" ? helpHtml() : UI.drawer.kind === "keys" ? keysHtml(D("/api/guide")) : "";
}

/* ------------------------------------------------------------------------------------------ render loop */
let renderTimer = null;
function scheduleRender() { clearTimeout(renderTimer); renderTimer = setTimeout(render, 80); }
function busy() { return $("#confirm").open || (document.activeElement && document.activeElement.id === "log-grep"); }
function render() {
  if (busy()) { scheduleRender(); return; }
  const R = route(), P = PAGES[R.sec];
  ensure("/api/overview"); ensure("/api/runners");
  if (UI.money === "live") ensure("/api/mainnet");
  if (UI.money !== "paper") ensure("/api/desk");
  for (const [p, q] of P.needs(R)) ensure(p, q);
  drawChrome(R);
  const s = SECTIONS.find((x) => x.id === R.sec);
  $("#page-title").textContent = R.sec === "coin" ? R.coin : s.title;
  $("#page-sub").textContent = R.sec === "coin" ? `${moneyWord()} · every venue` : `${s.q}? · ${moneyWord()}${UI.money === "paper" && paperSel() ? " · " + paperSel() : ""}`;
  document.title = `${R.sec === "coin" ? R.coin : s.label} · APEX`;
  $("#health-line").innerHTML = healthLine();
  let html;
  try { html = P.render(R); } catch (e) { html = `<div class="card"><div class="err">This page could not be drawn: ${esc(e.message)}</div></div>`; console.error(e); }
  if (view.innerHTML !== html) view.innerHTML = html;
  if (UI.drawer) { if (UI.drawer.kind === "help") ensure("/api/guide"); renderDrawer(); }
}
function refreshNow() { for (const k of Object.keys(DATA)) if (DATA[k]) DATA[k].at = 0; scheduleRender(); }
function setMoney(m) { if (!MONEY[m]) return; UI.money = m; store.set("money", m); scheduleRender(); }

/* ------------------------------------------------------------------------------------------ events */
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (b && !b.disabled) { e.preventDefault(); let params = {}; try { params = JSON.parse(b.dataset.params || "{}"); } catch (_) { } control(b.dataset.act, params); return; }
  const mo = e.target.closest("[data-money]");
  if (mo) { setMoney(mo.dataset.money); return; }
  const iv = e.target.closest("[data-interval]");
  if (iv) { UI.interval = iv.dataset.interval; store.set("interval", UI.interval); scheduleRender(); return; }
  const st = e.target.closest("[data-stage]");
  if (st) { UI.stage = st.dataset.stage; store.set("stage", UI.stage); scheduleRender(); return; }
  const sr = e.target.closest("[data-strategy]");
  if (sr) { openDrawer("strategy", sr.dataset.strategy); return; }
  const lg = e.target.closest("[data-log]");
  if (lg) { UI.logName = lg.dataset.log; scheduleRender(); return; }
  const dc = e.target.closest("[data-doc]");
  if (dc) { UI.docName = dc.dataset.doc; scheduleRender(); return; }
  if (e.target.closest("[data-health-toggle]")) { UI.healthOpen = !UI.healthOpen; scheduleRender(); return; }
  if (e.target.closest("#log-go")) { UI.logGrep = ($("#log-grep") || {}).value || ""; scheduleRender(); return; }
  if (e.target.closest("#drawer-close") || e.target.closest("#scrim")) { closeDrawer(); return; }
  if (e.target.closest("#btn-cmdk")) { cmdOpen(); return; }
  if (e.target.closest("#btn-help")) { openHelp(); return; }
  const li = e.target.closest("#cmdk-list li[data-i]");
  if (li) { cmdRun(CMD.items[+li.dataset.i]); return; }
});
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); cmdOpen(); return; }
  if (e.key === "Escape" && UI.drawer) { closeDrawer(); return; }
  const t = e.target, typing = t && (t.isContentEditable || /^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName || "")) || $("#cmdk").open || $("#confirm").open;
  if (!typing && !e.ctrlKey && !e.metaKey && !e.altKey) {                  // g then a letter jumps to a section; ? opens this page's help
    const k = (e.key || "").toLowerCase();
    if (UI.goAt && Date.now() - UI.goAt < 2000 && GO_KEYS[k]) { e.preventDefault(); UI.goAt = 0; location.hash = `#/${GO_KEYS[k]}`; return; }
    if (k === "g" && e.key.length === 1) { UI.goAt = Date.now(); return; }
    UI.goAt = 0;
    if (e.key === "?") { e.preventDefault(); openHelp(); return; }
  }
  if (e.key === "Enter" && e.target.closest && e.target.closest("tr.click")) { e.target.closest("tr.click").click(); return; }
  if (e.key === "Enter" && e.target.id === "log-grep") { UI.logGrep = e.target.value; e.target.blur(); scheduleRender(); return; }
  if ($("#cmdk").open) {
    if (e.key === "ArrowDown") { e.preventDefault(); CMD.sel = Math.min(CMD.items.length - 1, CMD.sel + 1); cmdFilter(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); CMD.sel = Math.max(0, CMD.sel - 1); cmdFilter(); }
    else if (e.key === "Enter") { e.preventDefault(); cmdRun(CMD.items[CMD.sel]); }
  }
});
$("#cmdk-input").addEventListener("input", () => { CMD.sel = 0; cmdFilter(); });
$("#book-select").addEventListener("change", (e) => { UI.paper = e.target.value; store.set("paper", UI.paper); scheduleRender(); });
window.addEventListener("hashchange", () => { closeDrawer(); render(); view.focus({ preventScroll: true }); window.scrollTo(0, 0); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) scheduleRender(); });
setInterval(() => { $$("time[data-at]").forEach((t) => { t.textContent = agoText(+t.dataset.at); }); }, 5000);
setInterval(() => { if (!document.hidden) scheduleRender(); }, 20000);

loadCache();
render();
