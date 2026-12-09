/* APEX Control Center 2.0 — front end. Plain JS, no libraries, no build step and nothing fetched from outside this PC: the page reads
   only the Control Center's own /api/ answers, with the token from the page's meta tag, exactly as the classic page does.
   Rules this file keeps (owner-approved App plan):
   - one switch picks the money (Live / Testnet / Paper) and every page answers for that money only;
   - every figure says where and when it was read; nothing is shown that was not read, and a system with no data says "not connected yet";
   - it opens from the copy kept on this device, then refreshes;
   - it sends exactly the classic page's controls and no other: V2_ACTIONS lists them, each with the classic page's own confirmation text and
     typed phrase (owner, 2026-11-20: "make sure nothing is lost from the first panel"). A view-only link sees what the classic page shows it
     and no control;
   - every classic page has a place here (OLD_PAGES), and an old classic address (#/desk, #/golive, ...) opened here goes to it. */
"use strict";

const meta = (n) => (document.querySelector(`meta[name="${n}"]`) || {}).content || "";
const TOKEN = meta("apex-token");
const ROLE = meta("apex-role") || "owner";
// W63 E2: the server marks the owner's page in preview mode (?preview=investor, or a team link opened in the owner's browser) with
// <meta name="apex-preview" content="investor">; the in-app "Preview Investor View" button keeps using sessionStorage. Owner only.
const IS_PREVIEW = ROLE === "owner" && (meta("apex-preview") === "investor" || (() => { try { return typeof sessionStorage !== "undefined" && sessionStorage.getItem("apexPreview") === "investor"; } catch (_) { return false; } })());
const VIEWER = ROLE === "viewer" || IS_PREVIEW, WHO = IS_PREVIEW ? "Investor preview" : meta("apex-who");
// A risk reduction: HALT or FLATTEN switched on, or mainnet disarmed (server.py _risk_reduction). In the owner's investor preview these
// stay reachable and are sent with the owner's authority (no X-APEX-View-As): a preview never blocks the kill switch (AGENTS.md).
const isRiskReduction = (action, params) => action === "mainnet.disarm" || (/^(mainnet|runner)\.(halt|flatten)$/.test(action) && !!params && params.value === true);
const KILL_IN_PREVIEW = (action, params) => IS_PREVIEW && isRiskReduction(action, params);
// W63 E8: a link opens the page as /?t=<token> (on a phone the server keeps it, on the PC it redirects). Once the page is loaded the
// token lives in the page and the cookie, so take it out of the address bar, the history entry and anything shared from this tab
// (history.replaceState on the current entry, so Back does not bring the token back either).
function stripLinkToken(loc, hist) {
  try {
    if (!loc || !hist || typeof hist.replaceState !== "function") return false;
    const u = new URL(loc.href);
    if (!u.searchParams.has("t")) return false;
    u.searchParams.delete("t");
    hist.replaceState(hist.state, "", u.pathname + u.search + u.hash);
    return true;
  } catch (_) { return false; }
}
if (typeof location !== "undefined" && typeof history !== "undefined") stripLinkToken(location, history);
// The address to leave the investor preview for: this page without ?preview / ?view_as (and never a token), or null when it has none.
function previewExitUrl(href) {
  try {
    const u = new URL(href);
    if (!u.searchParams.has("preview") && !u.searchParams.has("view_as")) return null;
    for (const k of ["preview", "view_as", "t"]) u.searchParams.delete(k);
    return u.pathname + u.search + u.hash;
  } catch (_) { return null; }
}
// Wave 57: Honor server-injected licensed-seat bootstrap lock (<meta name="apex-edition-lock" content="terminal">
// and <body data-edition-lock="terminal">) BEFORE first render, cache hydration, or any internal API fetch.
const EDITION_LOCK = (() => {
  const m = String(meta("apex-edition-lock") || "").trim().toLowerCase();
  if (m) return m;
  try {
    const b = typeof document !== "undefined" ? document.body : null;
    const d = (b && b.dataset && b.dataset.editionLock) || (b && b.getAttribute && b.getAttribute("data-edition-lock")) || "";
    return String(d).trim().toLowerCase();
  } catch (_) { return ""; }
})();
const EDITION_LOCKED_TERMINAL = EDITION_LOCK === "terminal";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const view = $("#view");
if (VIEWER) document.body.classList.add("viewer");
if (IS_PREVIEW) document.body.classList.add("investor-preview");
// W63 E2: in the owner's investor preview a banner over every page says so, keeps Exit one tap away, and says the kill switch still works.
function previewBanner(doc) {
  try {
    return previewBannerEl(doc);
  } catch (_) { return null; }                            // a missing banner never stops the page (or its HALT) from loading
}
function previewBannerEl(doc) {
  const main = doc && typeof doc.querySelector === "function" ? doc.querySelector(".main") : null;
  if (!main || typeof doc.getElementById !== "function" || typeof doc.createElement !== "function" || doc.getElementById("preview-banner")) return null;
  const el = doc.createElement("div");
  el.id = "preview-banner";
  el.className = "preview-banner";
  el.setAttribute("role", "status");
  const txt = doc.createElement("span");
  txt.className = "pb-text";
  const b = doc.createElement("b");
  b.textContent = "Investor preview";
  txt.appendChild(b);
  txt.appendChild(doc.createTextNode(" · what a team link sees. Your owner session is unchanged; HALT and FLATTEN still work."));
  const btn = doc.createElement("button");
  btn.className = "ghost small";
  btn.setAttribute("data-exit-preview", "1");
  btn.textContent = "Exit preview";
  el.appendChild(txt);
  el.appendChild(btn);
  main.insertBefore(el, main.firstChild);
  return el;
}
if (IS_PREVIEW && typeof document !== "undefined") previewBanner(document);
if (EDITION_LOCKED_TERMINAL && typeof document !== "undefined" && document.body) {
  if (document.body.dataset) document.body.dataset.edition = "terminal";
  if (document.body.hasAttribute && document.body.hasAttribute("data-at-env")) document.body.removeAttribute("data-at-env");
}

/* ------------------------------------------------------------------------------------------ formatting */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const isNum = (v) => typeof v === "number" && isFinite(v);
const DASH = '<span class="faint">–</span>';
function mainnetTag(mn) {                                 // [text, armed] from /api/mainnet; the cap is owner-only data
  if (!mn || typeof mn !== "object" || typeof mn.armed === "undefined") return ["MAINNET STATUS –", false];
  if (mn.armed) return ["MAINNET ARMED", true];
  const cap = mn.config && mn.config.cap_usd;
  return [!VIEWER && isNum(cap) ? `MAINNET DISARMED · ${usd(cap, 0)} CAP` : "MAINNET DISARMED", false];
}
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
  // the date and the time each keep one line, so a narrow table puts the time under the date instead of breaking it in four (2026-11-21)
  const d = new Date(ms);
  return `<span class="when" title="${esc(String(stamp))} UTC"><span>${d.toLocaleDateString(undefined, { month: "short", day: "numeric" })},</span> <span>${d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</span></span>`;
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
// Audit 2026-11-21 (A1): the copy used to be one shelf for every link opened in this browser, so a view-only link opened on a phone the
// owner had used loaded the owner's answers (the Phones page with the owner link, the control log on Home, unmasked accounts), and the
// owner link itself sat in localStorage. Now: only the owner's link keeps a copy, on its own shelf; answers that carry links, tokens,
// raw logs or the control log are never kept; a view-only link keeps nothing and clears every kept answer it finds; and a refused token
// (401: a link that was replaced or removed) clears the copy too.
const CACHE_NS = "apex2.c.owner:";
const NEVER_KEPT = /^\/api\/(phone|audit|logs?|docs?|services|account\/raw|latency|admin(?:\/[^?]*)?|candles|depth|live\/[a-z0-9_]+|desk\/[a-z0-9_]+)(\?|$)/;   // every OWNER_ONLY route in server.py, plus /api/phone; candles and depth (Wave 40-E: up to 900 KB a coin, they exhausted the storage quota) are read fresh; the Wave 61 /api/live/* status feeds too (a kept copy could show an old OK); the Wave 62 /api/desk/<feed> status feeds likewise
// The APEX TERMINAL edition, when this page has the Wave 42-F wire helpers (declared with the network code below; a test that runs only
// the storage functions has none, and is then the full edition, exactly as before).
function wireIsTerminal() {
  return typeof wireEdition === "function" && typeof WIRE_TERMINAL !== "undefined" && wireEdition() === WIRE_TERMINAL;
}
function saveCache(k, body) {
  if (VIEWER || NEVER_KEPT.test(k) || wireIsTerminal()) return;   // a licensed (APEX TERMINAL) answer is never kept
  try {
    const s = JSON.stringify({ at: Date.now(), body: slim(k, body) });
    if (s.length <= CACHE_MAX) localStorage.setItem(CACHE_NS + k, s);
  } catch (e) { }
}
function purgeCache(keep) {                               // every kept answer (old shelf "apex2.c:" included) but the shelf named
  try {
    const drop = [];
    for (let i = 0; i < localStorage.length; i++) {
      const name = localStorage.key(i);
      if (name && name.startsWith("apex2.c") && !(keep && name.startsWith(keep) && !NEVER_KEPT.test(name.slice(keep.length)))) drop.push(name);
    }
    for (const name of drop) localStorage.removeItem(name);
  } catch (e) { }
}
function loadCache() {
  const lockedTerm = typeof EDITION_LOCKED_TERMINAL !== "undefined" && EDITION_LOCKED_TERMINAL;
  purgeCache(VIEWER || lockedTerm ? null : CACHE_NS);
  if (VIEWER || lockedTerm || wireIsTerminal()) return;
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const name = localStorage.key(i);
      if (!name || !name.startsWith(CACHE_NS) || NEVER_KEPT.test(name.slice(CACHE_NS.length))) continue;
      try { const v = JSON.parse(localStorage.getItem(name)); DATA[name.slice(CACHE_NS.length)] = { body: v.body, at: v.at, cached: true }; } catch (e) { }
    }
  } catch (e) { }
}

/* ------------------------------------------------------------------------------------------ network: the Control Center's own API only */
const DATA = {}, INFLIGHT = {};
const keyOf = (path, params) => path + (params ? "?" + new URLSearchParams(params).toString() : "");
/* Wave 42-F: the APEX TERMINAL wire firewall, end to end. In the licensed edition every GET carries `X-APEX-Edition: terminal`, so the
   PC itself answers with its licensed projection (server.py for_licensed, Wave 42-A) for an owner, team or licensed link alike, and a
   path outside the licence (LICENSED_WIRE_PATHS mirrors server.py LICENSED_ALLOWED_GET_PATHS) is never asked for at all. Answers read in
   one edition are never shown in the other, a licensed answer is never kept on this device, and live.js reopens the stream with
   ?edition=terminal. A POST never carries the header: HALT, FLATTEN and every other risk reduction are exactly as they were. */
const WIRE_EDITION_HEADER = "X-APEX-Edition", WIRE_TERMINAL = "terminal", WIRE_FULL = "full";
const LICENSED_WIRE_PATHS = new Set(["/api/ping", "/api/candles", "/api/depth", "/api/options", "/api/stream", "/api/apex2", "/api/overview"]);
let WIRE_ED = EDITION_LOCKED_TERMINAL ? WIRE_TERMINAL : WIRE_FULL;   // what DATA holds now (loadCache fills it with the owner's full answers)
function wireEdition() {
  if (typeof EDITION_LOCKED_TERMINAL !== "undefined" && EDITION_LOCKED_TERMINAL) return WIRE_TERMINAL;
  return typeof UI === "object" && UI && UI.edition === "terminal" ? WIRE_TERMINAL : WIRE_FULL;
}
function wireHeaders(base) {
  const h = Object.assign({}, base || {});
  if (wireEdition() === WIRE_TERMINAL) h[WIRE_EDITION_HEADER] = WIRE_TERMINAL;
  return h;
}
function clearEditionTransientUi() {
  if (typeof document === "undefined") return;
  const toastsEl = $("#toasts");
  if (toastsEl) {
    Array.from(toastsEl.children || []).forEach((t) => { try { clearTimeout(t.__t); } catch (_) { } });
    toastsEl.innerHTML = "";
  }
  const cmdk = $("#cmdk");
  if (cmdk && cmdk.open && typeof cmdk.close === "function") { try { cmdk.close(); } catch (_) { } }
  const cmdkIn = $("#cmdk-input");
  if (cmdkIn) cmdkIn.value = "";
  const cmdkList = $("#cmdk-list");
  if (cmdkList) cmdkList.innerHTML = "";
  if (typeof CMD === "object" && CMD) { CMD.items = []; CMD.sel = 0; }
  if (typeof UI === "object" && UI) {
    UI.pendingDrawer = null;
    if (UI.drawer) {
      UI.drawer = null;
      if (typeof renderDrawer === "function") { try { renderDrawer(); } catch (_) { } }
    }
  }
}
function notifySwEdition(edition) {
  try {
    if (typeof navigator !== "undefined" && navigator.serviceWorker && navigator.serviceWorker.controller && typeof navigator.serviceWorker.controller.postMessage === "function") {
      navigator.serviceWorker.controller.postMessage({ type: "apex-edition", edition: String(edition || "") });
    }
  } catch (_) { }
}
// The edition changed since DATA was filled: drop every answer (and every read still in flight) of the other edition, refill the owner's
// kept copies when going back to the full edition, clear transient toasts/palette DOM, and reconnect the live stream under the new edition. True when it switched.
function syncWireEdition() {
  const ed = wireEdition();
  if (ed === WIRE_ED) return false;
  WIRE_ED = ed;
  for (const k of Object.keys(DATA)) delete DATA[k];
  for (const k of Object.keys(INFLIGHT)) delete INFLIGHT[k];
  clearEditionTransientUi();
  notifySwEdition(ed === WIRE_TERMINAL ? "terminal" : (typeof UI === "object" && UI ? UI.edition : "prime"));
  if (ed === WIRE_FULL) loadCache();
  const LV = typeof window !== "undefined" ? window.ApexLive : null;
  if (LV && typeof LV.reconnect === "function") { try { LV.reconnect(); } catch (e) { } }
  return true;
}
async function api(path, params) {
  // In this page every wire helper exists, so each check below always runs; the typeof guards only let a test evaluate this function
  // on its own (tests/test_app_cache_roles.py), where it then reads as the full edition, exactly as before Wave 42-F.
  if (typeof syncWireEdition === "function") syncWireEdition();
  const terminal = typeof wireEdition === "function" && typeof WIRE_TERMINAL !== "undefined" && wireEdition() === WIRE_TERMINAL;
  if (terminal && !LICENSED_WIRE_PATHS.has(path)) throw new Error("not part of the APEX TERMINAL licence");
  const q = params ? "?" + new URLSearchParams(params).toString() : "";
  const hdrs = { "X-APEX-Token": TOKEN };
  if (terminal) hdrs[WIRE_EDITION_HEADER] = WIRE_TERMINAL;      // the PC answers with its licensed projection (server.py for_licensed)
  if (typeof IS_PREVIEW !== "undefined" && IS_PREVIEW) hdrs["X-APEX-View-As"] = "viewer";
  const r = await fetch(path + q, { headers: hdrs, cache: "no-store" });
  const body = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (r.status === 401) purgeCache(null);                 // this page's link no longer opens the app: nothing it kept may be shown again
  if (!r.ok) throw new Error(body.error || `HTTP ${r.status}`);
  return body;
}
async function post(path, body) {                         // never the edition header: a control or risk reduction is never downgraded
  const hdrs = { "X-APEX-Token": TOKEN, "Content-Type": "application/json" };
  if (typeof IS_PREVIEW !== "undefined" && IS_PREVIEW && !POST_AS_OWNER) hdrs["X-APEX-View-As"] = "viewer";
  const r = await fetch(path, { method: "POST", headers: hdrs, body: JSON.stringify(body) });
  return r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
}
// W63 E2: a risk reduction sent from the owner's investor preview goes as the owner's, without X-APEX-View-As (a preview POST is
// otherwise read-only). Set only by sendControl() around one call: post() reads it before its first await, so it never leaks.
let POST_AS_OWNER = false;
function sendControl(body, asOwner) {
  POST_AS_OWNER = !!asOwner;
  try { return post("/api/control", body); } finally { POST_AS_OWNER = false; }
}
function load(path, params) {
  syncWireEdition();
  const k = keyOf(path, params), ed = WIRE_ED;
  if (INFLIGHT[k]) return INFLIGHT[k];
  const p = api(path, params)
    .then((body) => {
      if (ed !== WIRE_ED) return null;                    // read under the other edition: never shown in this one
      DATA[k] = { body, at: Date.now() };
      if (typeof UI === "object" && UI && UI.haltUnconfirmed) {
        if (path === "/api/mainnet" && body && (body.halt || body.flatten)) UI.haltUnconfirmed = null;
        else if (path === "/api/runners" && body && Array.isArray(body.runners)) {
          const curName = typeof paperSel === "function" ? paperSel() : null;
          const r = curName ? body.runners.find((x) => x && x.name === curName) : null;
          if (r && r.flags && (r.flags.HALT || r.flags.FLATTEN)) UI.haltUnconfirmed = null;
        }
      }
      saveCache(k, body);
      if (typeof document !== "undefined" && (path === "/api/strategies" || path === "/api/controls")) {
        const dlg = $("#cmdk");
        if (dlg && dlg.open && typeof cmdFilter === "function") cmdFilter();
      }
      return body;
    })
    .catch((e) => { if (ed === WIRE_ED) DATA[k] = { ...(DATA[k] || {}), err: e.message, errAt: Date.now(), errN: ((DATA[k] || {}).errN || 0) + 1 }; return null; })
    .finally(() => { if (INFLIGHT[k] === p) delete INFLIGHT[k]; scheduleRender(); });
  INFLIGHT[k] = p;
  return p;
}
const MAX_AGE = { "/api/apex2": 60000, "/api/candles": 60000, "/api/depth": 15000, "/api/ideas": 120000, "/api/shocks": 60000, "/api/strategies": 60000, "/api/research": 120000, "/api/docs": 300000, "/api/controls": 15000, "/api/portfolio": 30000, "/api/guide": 3600000, "/api/cockpit": 30000, "/api/sim-studio": 60000, "/api/war-room": 60000, "/api/ddq": 120000, "/api/admin/control-plane": 30000, "/api/arsenal": 60000, "/api/options": 60000, "/api/venues/connectivity": 30000, "/api/predictions": 60000,
  "/api/desk/o4_alert": 15000, "/api/desk/o2_liq_map_engine": 60000, "/api/desk/o1_liquidation_shadow": 60000, "/api/desk/o3_oracle_lag": 60000, "/api/desk/r1_rate_map": 60000 };
// After a failed read a path waits 15 s before it is asked again; a Wave 61 /api/live/* or Wave 62 /api/desk/* status feed doubles that per failure in a row
// (15 s, 30 s, 60 s, then every 120 s) so a missing route or a down PC is not hammered every refresh. A good answer resets it.
function errCooldown(path, d) {
  if (!/^\/api\/(live|desk)\/[a-z0-9_]+$/.test(String(path))) return 15000;
  return Math.min(120000, 15000 * Math.pow(2, Math.max(0, Math.min(4, (d.errN || 1) - 1))));
}
function ensure(path, params) {                           // ask the PC again when the answer is older than its age limit
  syncWireEdition();
  const k = keyOf(path, params), d = DATA[k];
  if (INFLIGHT[k] || document.hidden) return;
  if (d && d.errAt && Date.now() - d.errAt < errCooldown(path, d)) return;
  const maxAge = typeof window !== "undefined" && path === window.ApexLiquidation?.path ? 4500 : MAX_AGE[path] || 20000;
  if (!d || d.cached || !d.at || Date.now() - d.at > maxAge) load(path, params);
}
const D = (path, params) => { const d = DATA[keyOf(path, params)]; return d ? d.body : undefined; };
const M = (path, params) => DATA[keyOf(path, params)] || {};
function failNote(path, params, what) {
  const m = M(path, params);
  if (m.body !== undefined) return "";
  if (m.err) return `<div class="err">${esc(what || path)} could not be read: ${esc(m.err)}${/view-only/.test(m.err) ? " (owner only)" : ""}</div>`;
  return `<div class="skel" role="status" aria-label="Reading ${esc(what || path)}"><span></span><span></span><span></span><i class="sr">Reading ${esc(what || path)}…</i></div>`;
}

/* ------------------------------------------------------------------------------------------ controls: the classic page's, unchanged */
// The only actions this page can send: every one the classic page sends, and no other (owner, 2026-11-20: "everything the classic app can
// do, v2 must do"). Each keeps the classic page's own confirmation text and typed phrase: PHRASE and describe() below are its own, copied.
const V2_ACTIONS = ["alert.ack_growth", "alerts", "book.command", "dynamic.mode", "dynamic.switch", "health.refresh", "job.run", "mainnet.approve", "mainnet.arm", "mainnet.config", "mainnet.disarm", "mainnet.flatten", "mainnet.halt", "phone", "portfolio", "runner.flatten", "runner.halt", "testnet.cancel_flag", "testnet.clear_refused", "testnet.force", "testnet.gear", "testnet.gear_glide", "testnet.leverage_auto", "testnet.reset", "testnet.restart", "testnet.runner"];
const runnerLabel = (n) => n.endsWith("/testnet") ? `${n.split("/")[0]} · testnet` : n;
const PHRASE = {
  "runner.flatten": (p) => (p.value === true ? `FLATTEN ${p.target}` : null),
  "testnet.runner": (p) => `SWITCH ${p.value}`,
  "testnet.clear_refused": (p) => `CLEAR ${p.target}`,
  "book.command": (p) => (p.value && p.value.cmd === "flatten_all" ? `FLATTEN ${p.target}` : null),
  "mainnet.arm": (p) => p._phrase,
  "dynamic.mode": (p) => `MODE ${String(p.value).toUpperCase()}`,
  "dynamic.switch": (p) => (p.value === "in" || p.value === "out" ? `SWITCH ${p.target} ${p.value.toUpperCase()}` : null),
  "mainnet.halt": (p) => (p.value === false ? "LIFT HALT MAINNET" : null),
  "mainnet.flatten": (p) => (p.value ? "FLATTEN MAINNET" : "LIFT FLATTEN MAINNET"),
  "phone": (p) => (p.value === "rotate_owner" ? "ROTATE OWNER LINK" : null),
  "testnet.reset": () => "RESET TESTNET",                 // the server has always asked for it; the page never did, so Reset was refused (2026-11-20)
  "mainnet.approve": (p) => `APPROVE ${p.target}`,
};
function describe(action, p) {
  const t = p.target ? runnerLabel(p.target) : "";
  const dir = p.target ? `state/hl_core_exec/${esc(p.target)}/` : "";
  switch (action) {
    case "runner.halt":
      return p.value
        ? { title: `Halt ${t}`, level: "caution", effect: `Creates <code>${dir}HALT</code>. The runner sends no orders at all from its next pass — no entries, no rebalancing, no exits by its own rules. Its drawdown and day-loss flattens still fire.`, ok: "Halt" }
        : { title: `Resume ${t}`, level: "safe", effect: `Removes <code>${dir}HALT</code>. The runner trades to its targets again on its next pass.`, ok: "Resume" };
    case "runner.flatten":
      return p.value
        ? { title: `Flatten ${t}`, level: "danger", effect: `Creates <code>${dir}FLATTEN</code>. The 5-minute watch fires a cycle that closes every position (the hourly pass at the latest), and the runner stays flat while the file exists.${t.includes("testnet") ? " <b>This sends real testnet orders.</b>" : ""}`, ok: "Flatten" }
        : { title: `Lift flatten on ${t}`, level: "caution", effect: `Removes <code>${dir}FLATTEN</code>. The runner rebuilds its book toward its targets on its next scheduled pass.`, ok: "Lift flatten" };
    case "testnet.gear":
      return { title: `Set testnet gear to ${p.value}×`, level: "caution", effect: `Writes <code>state/testnet/gear.txt</code> = ${esc(p.value)}. Every real testnet leg becomes ${esc(p.value)}× the runner's size from the next pass that trades. No order adding exposure is sent past 80% margin. Add FORCE to trade to it now.`, ok: "Set gear" };
    case "testnet.gear_glide":
      return { title: `Glide testnet gear to ${p.value}×`, level: "caution", effect: `Moves <code>state/testnet/gear.txt</code> toward ${esc(p.value)} one step now and one step an hour after that, so each pass trades a small part of the book and pays less on thin markets. Set stops it where it is. <b>Sends testnet orders.</b>`, ok: "Start" };
    case "testnet.leverage_auto":
      return p.value
        ? { title: "Let the copy lower leverage", level: "caution", effect: "Creates <code>state/testnet/LEVERAGE_AUTO</code>. The testnet copy may then send one more kind of instruction besides orders: a cut in one market's cross leverage, one notch at a time, and only when the exchange has refused an order for position size. Lower leverage lets the position grow and posts more margin for it; the 80% margin ceiling still applies. Testnet only: the mainnet loop cannot do this.", ok: "Turn on" }
        : { title: "Stop lowering leverage", level: "safe", effect: "Removes <code>state/testnet/LEVERAGE_AUTO</code>. Leverage already lowered stays as it is on the exchange.", ok: "Turn off" };
    case "testnet.force":
      return { title: "Force one pass", level: "caution", effect: "Creates <code>state/testnet/FORCE</code>. The next loop pass trades the testnet account to its targets now, then deletes the flag. <b>Sends testnet orders.</b>", ok: "Force a pass" };
    case "testnet.restart":
      return { title: "Restart the testnet copy and watch", level: "caution", effect: "Creates <code>state/testnet/RESTART</code>. The scheduled keepalive task (every 15 minutes) stops the testnet copy and the fast watch and starts them on the current code, runner and gear. It waits if a pass holds the runners' lock, so no order is cut off.", ok: "Request restart" };
    case "testnet.reset":
      return { title: "Reset the testnet performance count", level: "danger", effect: "Starts the P&L, win rate, every period (24 h, 7 days, all time) and the full-stack view from <b>now</b>, at the balance and prices read now. Positions are kept and count from their prices now. Nothing is closed and no trading setting changes. The previous count is kept in the record.", ok: "Reset the count" };
    case "testnet.cancel_flag":
      return { title: `Cancel pending ${p.value}`, level: "safe", effect: `Removes <code>state/testnet/${esc(p.value)}</code> before the loop acts on it.`, ok: "Cancel it" };
    case "testnet.runner":
      return { title: `Switch the testnet copy to ${p.value}`, level: "danger", effect: `Writes <code>state/testnet/runner.txt</code> = ${esc(p.value)} (the old value is backed up). On the next restart, ${esc(p.value)} takes the account over through its handover and trades the book to its own targets. <b>Real testnet orders follow.</b> Request a restart afterwards.`, ok: "Switch runner" };
    case "testnet.clear_refused":
      return { title: `Clear the refusal on ${p.target}`, level: "danger", effect: `Moves <code>state/hl_core_exec/${esc(p.target)}/testnet/REFUSED</code> aside (kept as REFUSED.cleared_…). The copy was holding because the account or URL was not what it left. It resumes checking and trading on its next pass, so only clear it once you understand the reason.`, ok: "Clear refusal" };
    case "book.command": {
      const c = p.value || {}, b = p.target === "fund" ? "the fund" : "the crypto book";
      const inbox = `<code>state/${esc(p.target)}/control/commands/</code>`;
      const what = {
        pause: [`Pause ${b}`, "caution", "No trades at all until resumed; open positions are held."],
        resume: [`Resume ${b}`, "safe", "Trading resumes on the next cycle."],
        size_multiplier: [`Size ${b} at ${c.value}×`, "caution", `Every target is scaled by ${esc(c.value)} on the next cycle (0 to 2).`],
        disable_strategy: [`Take ${c.strategy} out of ${b}`, "caution", `The ${esc(c.strategy)} pod is dropped from the book on the next cycle.`],
        enable_strategy: [`Put ${c.strategy} back into ${b}`, "safe", `The ${esc(c.strategy)} pod rejoins the book on the next cycle.`],
        disable_symbol: [`Disable ${c.symbol} in ${b}`, "caution", `${esc(c.symbol)} goes to zero on the next cycle.`],
        enable_symbol: [`Enable ${c.symbol} in ${b}`, "safe", `${esc(c.symbol)} may be held again.`],
        circuit_level: [c.level == null ? `Clear the manual circuit level on ${b}` : `Set ${b}'s circuit breaker to level ${c.level}`, "caution", "L1 size ×0.75, L2 ×0.5, L3 ×0.25, L4 no new entries, L5 flatten and halt until reset."],
        circuit_reset: [`Reset ${b}'s circuit breaker`, "safe", "Clears the automatic and manual levels."],
        flatten_all: [`Flatten ${b}`, "danger", "Every position is closed on the next cycle and the pods are disabled."],
      }[c.cmd] || [c.cmd, "caution", ""];
      return { title: what[0], level: what[1], effect: `${what[2]} Drops one command into ${inbox}; the book runs it on its next hourly cycle and files the result in commands/done/.`, ok: "Send command" };
    }
    case "alert.ack_growth":
      return { title: `Clear ${p.target} from the fee watch`, level: "safe", effect: `${esc(p.target)} lost Hyperliquid's growth-mode fee discount. No scored book trades it, so it changes no result. Clearing removes it from <code>state/fund/hl_shadow/growth_seen.json</code>; it comes back only if it regains the discount and loses it again.`, ok: "Clear it" };
    case "job.run":
      return { title: p._title || `Run ${p.target}`, level: p._level || "safe", effect: esc(p._desc || ""), ok: "Run" };
    case "dynamic.mode":
      return p.value === "confirm"
        ? { title: "Confirm mode: you admit new strategies", level: "caution", effect: "A strategy that earns its place in the dynamic stack waits for your click instead of joining on its own. Cuts still happen on their own.", ok: "Switch to confirm" }
        : { title: "Auto mode: the stack admits on evidence", level: "caution", effect: "A strategy that earns its place (28 days, Sharpe 1+, a gain, under 5 % drawdown) joins the dynamic stack at 0.12 on its own. Cuts happen on their own either way.", ok: "Switch to auto" };
    case "dynamic.switch":
      return p.value === "in" ? { title: `Switch ${p.target} in`, level: "caution", effect: `Holds ${esc(p.target)} in the dynamic stack (at its starting share, 0.12 if it starts at 0) until you clear the switch. A risk cut still takes it out. Today's shares are recomputed now; the books trade it at their next pass.`, ok: "Switch in" }
        : p.value === "out" ? { title: `Switch ${p.target} out`, level: "caution", effect: `Holds ${esc(p.target)} at 0 in the dynamic stack until you clear the switch. The fixed half of stack_combo keeps its own share.`, ok: "Switch out" }
        : { title: `Clear the switch on ${p.target}`, level: "safe", effect: "The dynamic rule decides its share again.", ok: "Clear" };
    case "portfolio":
      return p.value === "add_account" ? { title: "Watch another account", level: "safe", effect: "Adds the account to the Portfolio page. It is read from the exchange only: no orders, no keys.", ok: "Add" }
        : p.value === "save_plan" ? { title: "Save this plan", level: "safe", effect: "Saves the mix as a draft. It trades nothing; running it on an account is a separate step you approve.", ok: "Save" }
        : { title: p.value === "remove_plan" ? "Delete this plan" : "Stop watching this account", level: "safe", effect: "Removes it from the Portfolio page. Nothing on any account changes.", ok: "Remove" };
    case "alerts":
      return p.value === "setup" ? { title: "Set up phone alerts", level: "safe", effect: "Makes a private alert topic on ntfy.sh with a long random name (like a password). Alerts go to every phone subscribed to it: nobody else can guess it.", ok: "Set up" }
        : p.value === "test" ? { title: "Send a test alert", level: "safe", effect: "Sends one test message to the phones subscribed to your APEX topic.", ok: "Send test" }
        : p.value === "heartbeat" ? { title: "Save the offline watchdog", level: "safe", effect: "The PC pings this address every hour. If the pings stop (PC off, asleep or offline), the watchdog service alerts you.", ok: "Save" }
        : { title: p.value === "daily_on" ? "Turn the daily summary on" : "Turn the daily summary off", level: "safe", effect: "A short message every morning at 08:00 Bali: the live account's day, its record, open risk and anything waiting for you.", ok: "Save" };
    case "phone":
      return p.value === "on" ? { title: "Turn on phone access", level: "caution", effect: "Runs <code>tailscale serve</code> on this PC: the app answers at this PC's Tailscale address, reachable only from devices in your private Tailscale network, never the open internet. Each phone still needs its own APEX link.", ok: "Turn on" }
        : p.value === "off" ? { title: "Turn off phone access", level: "safe", effect: "Phones stop reaching the app at once. Links are kept and work again when you turn it back on.", ok: "Turn off" }
        : p.value === "add" ? { title: `Make a view-only link for ${esc(p.target)}`, level: "caution", effect: "Anyone with this link, on a device inside your Tailscale network, can see every page. It cannot press any control. You can remove it at any time.", ok: "Make link" }
        : p.value === "rotate_owner" ? { title: "Replace your owner link", level: "danger", effect: "Generates a new 256-bit owner token in <code>state/app/token</code> and revokes every previous owner link and cookie at once. Re-open your new link on each phone and replace the home-screen icon. Team view-only links keep working.", ok: "Replace link" }
        : { title: "Remove this team link", level: "safe", effect: "The link stops working at once. Its phone shows the locked page.", ok: "Remove" };
    case "mainnet.config":
      return { title: "Save the mainnet settings", level: "caution", effect: "Writes <code>state/mainnet/config.json</code>. A new cap disarms the copy; you arm it again at the new figure.", ok: "Save" };
    case "mainnet.arm":
      return { title: "Arm the real-money account", level: "danger", effect: `Writes <code>state/mainnet/ARMED</code>. Once your launcher runs, the copy trades <b>real money</b>: the dynamic stack at your approved shares, sized on at most $${num(p._cap, 0)}, flattening itself at a 10 % drawdown or a 3 % day. Every check must be green or this is refused.`, ok: "Arm" };
    case "mainnet.disarm":
      return { title: "Disarm the real-money account", level: "safe", effect: "Moves <code>state/mainnet/ARMED</code> aside. The copy sends nothing more; what it holds stays until you flatten or arm again.", ok: "Disarm" };
    case "mainnet.halt":
      return p.value ? { title: "Halt the real-money copy", level: "safe", effect: "Creates <code>state/mainnet/HALT</code>: nothing new is opened until lifted. The 10% / 3% limits are still checked every 5 minutes, and a limit trip or a Flatten still closes positions.", ok: "Halt" }
        : { title: "Lift the mainnet halt", level: "caution", effect: "Removes <code>state/mainnet/HALT</code>; the next pass trades to its targets.", ok: "Lift" };
    case "mainnet.flatten":
      return p.value ? { title: "Flatten the real-money account", level: "danger", effect: "Creates <code>state/mainnet/book/FLATTEN</code>: the next pass (within 5 minutes) <b>closes every position with real orders</b> and holds the book flat while the file exists.", ok: "Flatten" }
        : { title: "Lift the mainnet flatten", level: "caution", effect: "Removes the flatten; the book rebuilds toward its targets at the next full pass.", ok: "Lift" };
    case "mainnet.approve":
      return { title: `Approve ${p.target === "all" ? "every proposal" : p.target} for real money`, level: "danger", effect: `Raises the mainnet share${p.target === "all" ? "s" : ""} to what the testnet allocation holds now. Cuts never wait for you; this is the only way a share goes up with real money.`, ok: "Approve" };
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
function recheckSafetyStatus() {
  // Immediately bypass errAt cooldown and re-fetch authoritative halt/runner/kill status.
  const paths = UI.money === "live"
    ? ["/api/mainnet", "/api/kill_status", "/api/overview"]
    : ["/api/runners", "/api/kill_status", "/api/overview"];
  for (const p of paths) {
    if (DATA[p]) { DATA[p].errAt = 0; DATA[p].at = 0; }
    if (!wireIsTerminal()) load(p);
  }
}
// W63 (audit E4 follow-up): a risk reduction whose connection was reset (fetch rejects: no answer was read) is sent once more after a
// short pause. HALT/FLATTEN on and disarm are idempotent switch files, so a second send of one that did land changes nothing. Only a
// transport failure is retried; an HTTP answer (even a 5xx) is reported as it is. Any other control is never resent.
const RISK_RETRY_DELAY_MS = 400;
async function postControl(body, riskReduction, sleep) {
  const asOwner = riskReduction && IS_PREVIEW;
  try {
    return await sendControl(body, asOwner);
  } catch (err) {
    if (!riskReduction) throw err;
    await (sleep || ((ms) => new Promise((r) => setTimeout(r, ms))))(RISK_RETRY_DELAY_MS);
    return await sendControl(body, asOwner);
  }
}
async function control(action, params) {
  if (VIEWER && !KILL_IN_PREVIEW(action, params)) { toast("View only", "This link can look but not change anything.", true); return { ok: false }; }
  if (!V2_ACTIONS.includes(action)) { toast("Not available here", "Use the classic view for this control.", true); return { ok: false }; }
  const d = { ...describe(action, params), real: /^mainnet\.(arm|approve|flatten|halt)$/.test(action) };
  const isSafetyAction = /^(mainnet|runner)\.(halt|flatten)$/.test(action);
  const phrase = PHRASE[action] ? PHRASE[action](params) : null;
  const typed = await confirmDialog(d, phrase);
  if (typed === null) return null;
  const clean = Object.fromEntries(Object.entries(params).filter(([k]) => !k.startsWith("_")));
  if (phrase) clean.confirm = typed;
  let res;
  try {
    res = await postControl({ action, params: clean }, isRiskReduction(action, clean));
  } catch (err) {
    const errMsg = (err && err.message) ? err.message : String(err || "network error");
    if (isSafetyAction) {
      UI.haltUnconfirmed = { action, at: Date.now(), error: errMsg };
      toast(`${d.title}: UNCONFIRMED`, `Transport error (${errMsg}) — HALT outcome is UNCONFIRMED. Re-fetching status; click HALT to retry.`, true);
    } else {
      toast(`${d.title}: UNCONFIRMED`, `Transport error (${errMsg}) — outcome not confirmed. Refreshing status.`, true);
    }
    recheckSafetyStatus();
    refreshNow();
    return { ok: false, unconfirmed: true, transportError: true, error: errMsg };
  }
  if (res && res.ok) {
    if (isSafetyAction) UI.haltUnconfirmed = null;
    const r = res.result || {};
    toast(d.title, r.note || (r.file ? `${r.file}: done` : "done"));
  } else {
    const errTxt = (res && res.error) ? String(res.error) : "request failed";
    if (isSafetyAction && /^HTTP 5\d\d/i.test(errTxt)) {
      UI.haltUnconfirmed = { action, at: Date.now(), error: errTxt };
      toast(`${d.title}: UNCONFIRMED`, `${errTxt} — HALT outcome is UNCONFIRMED. Re-fetching status; retry remains available.`, true);
    } else {
      toast(`${d.title}: not done`, errTxt, true);
    }
  }
  if (isSafetyAction) recheckSafetyStatus();
  refreshNow();
  return res || { ok: false, error: "empty response" };
}
// A control button, or nothing: never for a view-only link, never in the licensed APEX TERMINAL edition (Wave 39-C IP firewall).
const act = (action, params, label, cls = "ghost", extra = "") => (VIEWER && !KILL_IN_PREVIEW(action, params)) || UI.edition === "terminal" || !V2_ACTIONS.includes(action) ? "" : `<button class="${cls}" data-act="${action}" data-params='${esc(JSON.stringify(params))}' ${extra}>${label}</button>`;
// Toasts of one kind fold into one (2026-11-21: three "Status check" toasts stacked over Markets on the PC): the newest message and a
// count, and its time to go starts again; a tap dismisses it. At most three kinds show at once. live.js sends its toasts through this one.
function toast(title, msg, bad) {
  const host = $("#toasts");
  if (!host) return;
  let el = Array.from(host.children).find((t) => t.getAttribute("data-key") === title && !t.classList.contains("out"));
  const n = el ? Number(el.getAttribute("data-n") || 1) + 1 : 1;
  if (!el) { el = document.createElement("div"); el.className = "toast" + (bad ? " bad" : ""); el.setAttribute("data-key", title); el.setAttribute("role", "status"); host.appendChild(el); }
  else if (bad) el.classList.add("bad");
  el.setAttribute("data-n", String(n));
  el.innerHTML = `<b>${esc(title)}${n > 1 ? ` <span class="t-n">×${n}</span>` : ""}</b><span class="t-msg">${esc(msg || "")}</span>`;
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const gone = () => { el.classList.add("out"); setTimeout(() => el.remove(), reduced ? 0 : 220); };
  clearTimeout(el.__t);
  el.__t = setTimeout(gone, bad ? 9000 : 5000);
  el.onclick = () => { clearTimeout(el.__t); gone(); };
  const shown = Array.from(host.children).filter((t) => !t.classList.contains("out"));
  if (shown.length > 3) shown.slice(0, shown.length - 3).forEach((t) => t.remove());
}
window.apexToast = toast;

/* ------------------------------------------------------------------------------------------ small parts */
function tbl(cols, rows, o = {}) {
  if (!rows || !rows.length) return `<div class="muted small">${o.empty || "Nothing to show."}</div>`;
  const head = cols.map((c) => `<th class="${c.n ? "n" : ""}">${c.tip ? tip(esc(c.h), c.tip) : esc(c.h)}</th>`).join("");
  const body = rows.map((r, i) => `<tr${o.click ? ` class="click" tabindex="0" ${o.click(r, i)}` : ""}${o.row ? " " + o.row(r, i) : ""}>${cols.map((c) => `<td class="${c.n ? "n" : ""}"${c.key ? ` data-live="${c.key}"` : ""}>${c.f(r, i)}</td>`).join("")}</tr>`).join("");
  return `<div class="tw"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function kpi(label, value, note, source, key) { return `<div class="card kpi"><span class="lbl">${label}</span><span class="big"${key ? ` data-live="${key}"` : ""}>${value}</span>${note ? `<span class="note">${note}</span>` : ""}${source || ""}</div>`; }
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
const MONEY = { live: "Live Mainnet", testnet: "Testnet (Legacy — Retired)", paper: "Paper ($0)" };
// Hide balance, as on the classic page: account equity shows as $•••• and nothing else changes. Remembered on this device.
let HIDE = !!store.get("hide", false);
const eqv = (v, d = 0) => (HIDE && isNum(v) ? "$••••" : usd(v, d));
const EYE = (off) => `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>${off ? '<path d="M3 3l18 18"/>' : ""}</svg>`;
const MONEY_TIP = {
  live: "Live Mainnet (Real Money): official mode #2 — starts with $15–$50/order micro-canary across all 7 disarmed rails (IC Markets MT5 Live Real authorized; zero testnet detours)",
  testnet: "Testnet (Legacy — Retired): retired under 2026-12-02 owner directive; strictly Paper ($0) + Live Mainnet (Real Money)",
  paper: "Paper ($0): official mode #1 — real-price simulated shadow books with $0 capital at risk",
};
const BRAND_LOCK_VER = "apex-ember-v31-no-testnet";
if (store.get("brandLock") !== BRAND_LOCK_VER) {
  const _savedTheme = store.get("themeId");
  if (!_savedTheme || _savedTheme === "obsidian-acid") store.set("themeId", "apex-ember");
  if (store.get("money") === "testnet") store.set("money", "live");
  store.set("density", "simple");
  store.set("brandLock", BRAND_LOCK_VER);
}
const _savedMoney = store.get("money");
const UI = { money: (_savedMoney === "live" || _savedMoney === "paper") ? _savedMoney : (VIEWER ? "paper" : "live"), paper: store.get("paper", null), stage: store.get("stage", "all"), drawer: null, pendingDrawer: null, haltUnconfirmed: null, healthOpen: false,
  logName: null, logGrep: "", logN: 400, logFollow: true, docName: null, showInactive: false, interval: ["15m", "1h", "4h", "1d"].includes(store.get("interval")) ? store.get("interval") : "1h",
  termCoin: store.get("termCoin", "BTC"), termTab: store.get("termTab", "positions"), themeId: store.get("themeId", "apex-ember") || "apex-ember",
  workspace: store.get("workspace", VIEWER ? "family_office_lp" : "executive"),
  density: VIEWER ? "simple" : (["simple", "pro"].includes(store.get("density")) ? store.get("density") : "simple"),
  homeLens: store.get("homeLens", "best"),
  heroMode: ["real_pc", "omnibus_82", "total_12pillar"].includes(store.get("heroMode")) ? store.get("heroMode") : "real_pc",
  realPcView: ["separate", "hl_only"].includes(store.get("realPcView")) ? store.get("realPcView") : "separate",
  omnibusVariant: ["separate", "prime_max", "haircut_070", "cost_2x"].includes(store.get("omnibusVariant")) ? store.get("omnibusVariant") : "separate",
  totalProfile: store.get("totalProfile", "MAX_PROP_50V"),
  simCapitalUsd: isNum(store.get("simCapitalUsd")) ? store.get("simCapitalUsd") : 100000,
  streamLive: { mode: "init", at: 0, grand_main: null },
  wrTab: "radar",
  wrOrient: "vertical",
  wrGateFilter: "ALL",
  wrStage1Filter: "ALL",
  intelFilter: "ALL",
  stratOrg: { search: "", status: "ALL", desk: "ALL", venue: "ALL" },
  deskLayout: ["ALL", "TRADING", "RISK_WAR", "ARB_OEV", "QUANT_ADMIN", "OPTIONS_MM", "TREASURY_CREDIT"].includes(String(store.get("deskLayout", "ALL") || "ALL").toUpperCase()) ? String(store.get("deskLayout", "ALL") || "ALL").toUpperCase() : "ALL",
  pendingFocusSel: null,
  overlays: store.get("overlays", { ema20: true, ema50: true, vwap: false, bb: false, fills: true, levels: true }) };
if (typeof document !== "undefined" && document.body && document.body.dataset) document.body.dataset.density = UI.density;
// Wave 39-D chart overlays: Volume Profile + POC on by default, the RSI(14) pane off, whatever an older saved set left out.
UI.overlays = Object.assign({ vp: true, rsi: false }, UI.overlays && typeof UI.overlays === "object" ? UI.overlays : {});

/* ------------------------------------------------------------------------------------------ Wave 39-C: APEX Frontier OS, three editions of one shell
   prime      APEX PRIME      the full internal fund OS (default for the owner and for a view-only link)
   intafaced  APEX INTAFACED  the in-house market-making desk (owner only; a view-only link is sent to the licensed edition)
   terminal   APEX TERMINAL   the commercial licensed terminal behind an IP firewall: no controls, no private books, no internal alpha
   edition_studio.js and alert_triage.js draw the pieces; this shell only mounts them. Without them (an older shell, the Node tests) every
   page draws exactly as before. */
const EDITION_IDS = ["prime", "intafaced", "terminal"];
const EDITION_LABEL = { prime: "APEX PRIME", intafaced: "APEX INTAFACED", terminal: "APEX TERMINAL" };
const EDITION_TAG = { prime: "FULL INTERNAL FUND OS", intafaced: "IN-HOUSE MM DESK", terminal: "LICENSED TERMINAL" };
const HOME_LENS_IDS = ["pulse", "golive", "alpha", "desks", "all"];
const LICENSED_PAGES = [["overview", "Hub"], ["algos", "Execution algos"], ["costs", "Cost and netting"]];
const fosStudio = () => (typeof window !== "undefined" && window.ApexEditionStudio && typeof window.ApexEditionStudio.getEdition === "function" ? window.ApexEditionStudio : null);
const fosTriage = () => (typeof window !== "undefined" && window.ApexAlertTriage && typeof window.ApexAlertTriage.buildTriageFromPayload === "function" ? window.ApexAlertTriage : null);
// Wave 41-F: the licensed APEX TERMINAL edition (commercial, behind the Wave 40-E IP firewall).
function isLicensed() { return UI.edition === "terminal"; }
// The sealed Wave 40-41 frontier-engine roll-up, handed only to APEX PRIME and APEX INTAFACED renderers; the licensed edition never gets it.
function frontierEnginesForEdition() {
  if (isLicensed()) return null;
  const o = D("/api/overview");
  if (!o) return null;                                  // not read yet: draw nothing rather than a false "not built"
  const fe = o.frontier_engines_v22_1;
  return fe && typeof fe === "object" && !Array.isArray(fe) ? fe : {};
}
function normEdition(raw) {
  if (EDITION_LOCKED_TERMINAL) return "terminal";
  const S = fosStudio();
  if (S) return S.normalizeEdition(raw, { viewer: VIEWER });
  const id = String(raw == null ? "" : raw).trim().toLowerCase();
  if (VIEWER) return id === "terminal" ? "terminal" : "prime";
  return EDITION_IDS.includes(id) ? id : "prime";
}
UI.edition = EDITION_LOCKED_TERMINAL ? "terminal" : normEdition(store.get("edition", "prime"));
WIRE_ED = wireEdition();
// The Home deck opens on the full stack ("all") until a lens is picked: the full deck is what every earlier Home contract draws.
UI.fosHomeLens = HOME_LENS_IDS.includes(store.get("fosHomeLens", "all")) ? store.get("fosHomeLens", "all") : "all";
UI.hideSimulated = store.get("hideSimulated", true) !== false;
UI.alertTab = "live";
UI.mmState = store.get("fosMm", null);
UI.algoState = store.get("fosAlgo", null);
UI.aumPreset = store.get("fosAum", null);
// The one state object the edition studio's delegated controls read and write (planners update in place, without a redraw).
UI.fosState = { edition: UI.edition, viewer: VIEWER, lens: UI.fosHomeLens, mm: UI.mmState, algo: UI.algoState, aum: UI.aumPreset, payload: null };
const tnName = () => { const d = D("/api/desk"), o = D("/api/overview"); return (d && d.testnet_runner) || (o && o.testnet && o.testnet.runner) || null; };
function runnerRows() { const r = D("/api/runners"); return r && Array.isArray(r.runners) ? r.runners : []; }
const runnerRow = (name) => runnerRows().find((x) => x.name === name);
const paperBooks = () => runnerRows().filter((x) => !x.testnet && !x.error).map((x) => x.name);
function paperSel() { const b = paperBooks(), tn = tnName(); if (UI.paper && b.includes(UI.paper)) return UI.paper; return b.includes(tn) ? tn : b[0] || UI.paper || null; }

function acc(only) {                                    // only: the Testnet account tab asks for "testnet" whatever the switch says
  const m = only || UI.money, dk = D("/api/desk"), dm = M("/api/desk");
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
  mainnet: { gross: 2, coin: 0.05, margin: 0.80, why: "Set in apex/live/mainnet.py: at most 80% of the margin used (MARGIN_MAX), the book scaled to 2x gross and 5% a coin. Not served as a number." },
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
  home: '<path d="M3 11 12 4l9 7v9H3Z"/>',
  neural: '<circle cx="12" cy="5" r="2.2"/><circle cx="5" cy="18" r="2.2"/><circle cx="19" cy="18" r="2.2"/><path d="M10.8 6.9 6.2 16.1M13.2 6.9l4.6 9.2M7.2 18h9.6"/>',
  terminal: '<rect x="2" y="3" width="20" height="18" rx="2"/><path d="M6 15l4-4 3 3 5-6"/><path d="M2 8h20"/>',
  trade: '<path d="M3 20h18"/><path d="M6 16v-5M10 16V6M14 16v-4M18 16V8"/>', markets: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/>',
  strategies: '<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/>', risk: '<path d="M12 2 4 5v6c0 5 3.4 9.3 8 11 4.6-1.7 8-6 8-11V5Z"/>',
  treasury: '<rect x="3" y="6" width="18" height="13" rx="2"/><path d="M3 10h18M16 15h2"/>', system: '<rect x="3" y="4" width="18" height="7" rx="1.5"/><rect x="3" y="13" width="18" height="7" rx="1.5"/>',
  admin: '<path d="M12 2.5 4.5 5.5v6c0 4.9 3.2 8.8 7.5 10 4.3-1.2 7.5-5.1 7.5-10v-6L12 2.5Z"/><circle cx="12" cy="10.5" r="2.2"/><path d="M8.5 16.5c.8-1.7 2.1-2.5 3.5-2.5s2.7.8 3.5 2.5"/>',
};
// Each section's tabs, most used first, in plain words. Every classic page lives in one of them (OLD_PAGES below).
const SECTIONS = [
  { id: "home", label: "Home", title: "Fund", q: "How is the fund", group: "COMMAND", tabs: [["launch", "Launch live"], ["overview", "Research lab"], ["neural", "Neural Command"], ["cockpit", "Cockpit"], ["accounts", "All accounts"]] },
  { id: "terminal", label: "Terminal", title: "Pro Terminal", q: "What is live on the terminal", group: "COMMAND" },
  { id: "trade", label: "Trade", title: "Trade", q: "What do we hold", group: "EXECUTION", tabs: [["positions", "Positions"], ["performance", "Performance"], ["closed", "Closed trades"], ["testnet", "Testnet account legacy retired"], ["models", "Model books"]] },
  { id: "markets", label: "Markets", title: "Markets", q: "What is moving", group: "EXECUTION", tabs: [["moving", "What is moving"], ["arb", "Venue arbitrage"], ["memes", "Memes"], ["options", "Options"], ["outcomes", "Outcome markets"]] },
  { id: "strategies", label: "Strategies", title: "Strategies", q: "What earns", group: "ALPHA & RISK", tabs: [["stacks", "Alpha engines"], ["predictions", "Live signals"], ["arsenal", "Full library"], ["pipeline", "Pipeline"], ["studio", "Simulation studio"], ["runners", "Runners"], ["forward", "Forward tests"],
    ["papers", "Paper scoring"], ["statarb", "Stat arb"], ["fund", "Fund and crypto book"], ["research", "Research and registry"], ["copy", "Copy trading"]] },
  { id: "risk", label: "Risk", title: "Risk", q: "What can hurt us", group: "ALPHA & RISK", tabs: [["limits", "Limits and stops"], ["liquidation", "Liquidation engine"], ["warroom", "War room"], ["desks", "Liquidation and rate desks"]] },
  { id: "treasury", label: "Capital", title: "Capital & Venues", q: "Where capital runs", group: "PLATFORM", tabs: [["golive", "Go live"], ["venues", "Venues and custody"], ["licensing", "Investor room"], ["balances", "Balances"], ["portfolio", "Portfolio"], ["desk", "Intafaced desk"]] },
  { id: "system", label: "System", title: "System", q: "Is everything running", group: "PLATFORM", tabs: [["status", "Status"], ["jobs", "Jobs"], ["phones", "Phones and alerts"], ["logs", "Logs"], ["control", "Control log"], ["docs", "Docs"], ["guide", "Guide"]] },
  { id: "admin", label: "Admin", title: "Super-Admin Console", q: "Licensees and governance", group: "INTERNAL OPS", ownerOnly: true, tabs: [["control", "Control plane"], ["tenants", "Licensees"], ["telemetry", "User tracking"], ["audit", "Audit chain"]] },
];
// The classic page lists no Phones page for a view-only link (it carries the links and the alert topic): neither does this one.
const OWNER_TABS = { home: ["launch"], risk: ["liquidation"], system: ["phones"] };
// Declutter the primary bar: secondary, sandbox, and legacy tabs stay 1 click away in the quiet "More" menu and Ctrl+K.
const SECONDARY_TABS = {
  home: ["overview", "cockpit", "accounts"],
  trade: ["testnet", "models"],
  markets: ["memes", "options", "outcomes"],
  strategies: ["pipeline", "studio", "runners", "forward", "papers", "statarb", "fund", "research", "copy"],
  treasury: ["balances", "portfolio", "desk"],
  system: ["logs", "control", "docs", "guide"],
};
const tabsOf = (s) => (s.tabs || []).filter(([k]) => !(VIEWER && (OWNER_TABS[s.id] || []).includes(k)));
// Every page of the classic Control Center (its `pages` map) and where it lives here. tests/test_app_v2.py checks the keys against the classic
// script. A classic address opened here (#/golive, #/runner/<name>, #/docs/<file>) is sent on to its place by oldHash().
const OLD_PAGES = {
  overview: ["#/home", "Home › Overview"], desk: ["#/trade/performance", "Trade › Performance"], testnet: ["#/trade/testnet", "Trade › Testnet account"],
  portfolio: ["#/treasury/portfolio", "Treasury › Portfolio"], golive: ["#/treasury/golive", "Treasury › Go live"],
  strategies: ["#/strategies/stacks", "Strategies › Stacks and shares"], runners: ["#/strategies/runners", "Strategies › Runners"],
  runner: ["#/strategies/runners", "Strategies › Runners › one runner"], forward: ["#/strategies/forward", "Strategies › Forward tests"],
  papers: ["#/strategies/papers", "Strategies › Paper scoring"], statarb: ["#/strategies/statarb", "Strategies › Stat arb"],
  research: ["#/strategies/research", "Strategies › Research and registry"], books: ["#/strategies/fund", "Strategies › Fund and crypto book"],
  services: ["#/system/status", "System › Status"], phones: ["#/system/phones", "System › Phones and alerts"], logs: ["#/system/logs", "System › Logs"],
  audit: ["#/system/control", "System › Control log"], docs: ["#/system/docs", "System › Docs"], guide: ["#/system/guide", "System › Guide"],
};
// The names the classic menu gave its pages, for "Where is…?" in Ctrl+K (typing "Go live" or "Runners" finds it).
const OLD_NAMES = [["Overview", "overview"], ["Trading desk", "desk"], ["Desk", "desk"], ["Testnet account", "testnet"], ["Portfolio", "portfolio"], ["Go live", "golive"],
  ["All strategies", "strategies"], ["Runners", "runners"], ["Forward tests", "forward"], ["Paper scoring", "papers"], ["Stat arb", "statarb"], ["Registry", "research"],
  ["Research and registry", "research"], ["Legacy fund", "books"], ["Fund", "books"], ["Crypto book", "books"], ["Services", "services"], ["Jobs", "services"],
  ["Phones & alerts", "phones"], ["Alerts", "phones"], ["Logs", "logs"], ["Control log", "audit"], ["Docs", "docs"], ["Guide", "guide"]];
// An old classic address, or null when the hash is already one of this page's. "#/strategies" is both the classic page and this section: it
// stays here (the classic page's list of every strategy is this section's Stacks and shares tab, one tap away).
function oldHash(hash) {
  const raw = String(hash || "").replace(/^#\/?/, ""), cut = raw.indexOf("/");
  const page = cut < 0 ? raw : raw.slice(0, cut), arg = cut < 0 ? "" : raw.slice(cut + 1);
  if (!page || SECTIONS.some((s) => s.id === page) || page === "coin" || !OLD_PAGES[page]) return null;
  let a = "";
  try { a = arg ? arg.split("/").map(decodeURIComponent).join("/") : ""; } catch (e) { a = arg; }
  const base = OLD_PAGES[page][0];
  if (page === "runner") return a ? `${base}/${encodeURIComponent(a)}` : base;
  if (page === "books" || page === "logs" || page === "docs") return a ? `${base}/${encodeURIComponent(a)}` : base;
  return base;
}
const GO_KEYS = { h: "home", p: "terminal", t: "trade", m: "markets", s: "strategies", r: "risk", y: "treasury", x: "system", a: "admin" };    // g then one of these
const keyOfSection = (id) => Object.keys(GO_KEYS).find((k) => GO_KEYS[k] === id);
function safeDecode(s) {
  try { return decodeURIComponent(s); } catch (_) { return String(s || ""); }
}
function route() {
  const parts = (location.hash || "#/home").replace(/^#\/?/, "").split("/").map(safeDecode);
  if (parts[0] === "coin" && parts[1]) return { sec: "coin", tab: null, coin: parts[1] };
  // Wave 55: two short addresses for the launch hub and the war room (#/go-live, #/war-room); the page and its firewall are the canonical ones.
  const SHORT = { "go-live": ["treasury", "golive"], "war-room": ["risk", "warroom"] }[parts[0]];
  if (SHORT) parts.splice(0, 1, SHORT[0], SHORT[1]);
  // The two edition workspaces (Wave 39-C) are pages of their own, outside SECTIONS: the classic help and parity contracts stay as they were.
  if (parts[0] === "intafaced") return { sec: "intafaced", tab: null, rest: [] };
  if (parts[0] === "licensed") return { sec: "licensed", tab: LICENSED_PAGES.some((t) => t[0] === parts[1]) ? parts[1] : "overview", rest: [] };
  const secKey = { trading: "trade", capital: "treasury" }[parts[0]] || parts[0];
  const s = SECTIONS.find((x) => x.id === secKey) || SECTIONS[0], tabs = tabsOf(s);
  const tab = tabs.length ? (tabs.find((t) => t[0] === parts[1]) || tabs[0])[0] : null;
  return { sec: s.id, tab, rest: parts.slice(2) };
}
const icon = (id) => `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${ICON[id] || ""}</svg>`;
const VIEWER_HIDDEN_TABS = {
  system: ["status", "jobs", "phones", "logs", "control", "docs"],
  treasury: ["golive", "desk"],
};
const WORKSPACES = [
  { ws: "home", label: "Home", href: "#/home", icon: "home", q: "Capital & alpha command", group: "FUND PLATFORM", sections: ["home"] },
  { ws: "neural", label: "Neural", href: "#/home/neural", icon: "neural", q: "v26.1 Liquid-Glass Atelier · Paper + Live Mainnet Only, 13/13 Rust, 11/11 Fleet, 7 Live Rails, Data Lake & F01–F08 Frontiers", group: "FUND PLATFORM", sections: ["home"], activeTab: "neural" },
  { ws: "trading", label: "Trading", href: "#/trade/positions", icon: "trade", q: "Live positions & performance", group: "FUND PLATFORM", sections: ["trade", "terminal", "markets", "coin"],
    primary: [["#/trade/positions", "Positions", "trade", "positions"], ["#/trade/performance", "Performance", "trade", "performance"], ["#/terminal", "Pro terminal", "terminal", null, true], ["#/markets/moving", "Markets", "markets", "moving", true]],
    lab: [["#/trade/closed", "Closed trades", "trade", "closed"], ["#/trade/models", "Model books", "trade", "models"], ["#/markets/arb", "Venue arbitrage", "markets", "arb"], ["#/markets/options", "Options", "markets", "options"], ["#/markets/outcomes", "Outcome markets", "markets", "outcomes"], ["#/markets/memes", "Memes", "markets", "memes"]] },
  { ws: "strategies", label: "Strategies", href: "#/strategies/stacks", icon: "strategies", q: "Full module estate, 10 desks, Neural Meshes & live signals", group: "FUND PLATFORM", sections: ["strategies"] },
  { ws: "risk", label: "Risk", href: "#/risk/limits", icon: "risk", q: "Kill switches, limits & crisis proof", group: "FUND PLATFORM", sections: ["risk"] },
  { ws: "money", label: "Capital", href: "#/treasury/venues", viewerHref: "#/treasury/licensing", icon: "treasury", q: "Venues, go-live & investor room", group: "FUND PLATFORM", sections: ["treasury"] },
  { ws: "admin", label: "Admin", href: "#/admin", icon: "admin", q: "Internal operator console: licensees, MRR & audit", group: "INTERNAL OPS", ownerOnly: true, sections: ["admin"] },
  { ws: "system", label: "System", href: "#/system/status", viewerHref: "#/system/guide", icon: "system", q: "Local services, jobs & logs", group: "INTERNAL OPS", proOnly: true, sections: ["system"] },
];
const MOBILE_WS_OWNER = ["home", "trading", "strategies", "risk", "money", "admin"];
const MOBILE_WS_VIEWER = ["home", "strategies", "risk", "money", "system"];
// Wave 40-E: the chrome is patched, never torn down. A slot is rewritten only when its markup changed, so the HALT button keeps its
// node (a click landing during a background refresh is never lost), a focused tab keeps its focus and nothing flickers.
function setHtml(el, h) { if (!el) return; if (el.__h !== h) { el.innerHTML = h; el.__h = h; } }
function drawChrome(R) {
  const visWorkspaces = WORKSPACES.filter((w) => !(VIEWER && w.ownerOnly));
  const curWs = visWorkspaces.find((w) => w.activeTab
    ? (w.sections.includes(R.sec) && R.tab === w.activeTab)
    : (w.sections.includes(R.sec) && !visWorkspaces.some((o) => o.activeTab && o.sections.includes(R.sec) && R.tab === o.activeTab))) || visWorkspaces[0];
  const S = fosStudio();
  if (S) drawEditionNav(S, R);                              // Wave 39-C: the edition's own focused rail, switcher and phone tab bar
  const atNav = $("#at-pill-nav"), AT = typeof window !== "undefined" ? window.ApexAtelier : null;
  if (atNav && AT && typeof AT.renderTopPillNavHtml === "function") {
    setHtml(atNav, AT.renderTopPillNavHtml(R, { viewer: VIEWER, edition: UI.edition, items: S ? pillNavItems(S, R) : null }));
  }
  // Wave 55: the AURIX vault card at the foot of the rail (the owner's Go-Live hub, a viewer's investor room; nothing in the licensed edition).
  const vaultSlot = $("#at-rail-vault-slot");
  if (vaultSlot && AT && typeof AT.renderRailVaultHtml === "function") setHtml(vaultSlot, AT.renderRailVaultHtml(atelierOpts()));
  let lastGroup = "";
  if (!S) setHtml($("#rail-links"), visWorkspaces.map((w) => {
    const proCls = w.proOnly ? " pro-only" : "";
    const isOpsHeader = w.group === "INTERNAL OPS";
    const grp = w.group && w.group !== lastGroup
      ? `<div class="rail-group${isOpsHeader ? " rail-group-ops" : " pro-only"}">${esc(w.group)}</div>`
      : "";
    lastGroup = w.group || lastGroup;
    const badge = w.ownerOnly ? '<span class="rail-owner-badge">OPS</span>' : "";
    const href = (VIEWER && w.viewerHref) ? w.viewerHref : w.href;
    const on = curWs && curWs.ws === w.ws;
    return `${grp}<a class="nav ${on ? "on" : ""}${w.ownerOnly ? " nav-owner" : ""}${proCls}" href="${href}" ${on ? 'aria-current="page"' : ""} title="${esc(w.q)}">${icon(w.icon)}<span>${w.label}</span>${badge}</a>`;
  }).join(""));
  const railFoot = document.querySelector(".rail-foot");
  if (railFoot && !VIEWER) {
    let sw = $("#rail-mode-sw");
    if (!sw) {
      sw = document.createElement("div");
      sw.id = "rail-mode-sw";
      sw.className = "rail-mode-sw";
      railFoot.prepend(sw);
    }
    const isPro = UI.density === "pro";
    setHtml(sw, `<button type="button" data-density-set="simple" aria-pressed="${!isPro}">Focus</button><button type="button" data-density-set="pro" aria-pressed="${isPro}">Pro</button>`);
  }
  const mobIds = VIEWER ? MOBILE_WS_VIEWER : MOBILE_WS_OWNER;
  const mobWs = mobIds.map((id) => visWorkspaces.find((w) => w.ws === id)).filter(Boolean);
  if (!S) setHtml($("#tabbar"), mobWs.map((w) => {
    const href = (VIEWER && w.viewerHref) ? w.viewerHref : w.href;
    const on = curWs && (curWs.ws === w.ws || (w.ws === "home" && curWs.ws === "neural"));
    return `<a class="${on ? "on" : ""}" href="${href}" ${on ? 'aria-current="page"' : ""}>${icon(w.icon)}<span>${w.label}</span></a>`;
  }).join(""));
  // The phone tab bar scrolls its active tab into view only when the active tab changed, never on a background refresh.
  const onMob = $("#tabbar a.on"), mobKey = onMob && onMob.getAttribute ? onMob.getAttribute("href") || "" : "";
  if (mobKey !== UI.lastMobTab) {
    UI.lastMobTab = mobKey;
    if (onMob && typeof onMob.scrollIntoView === "function") { try { onMob.scrollIntoView({ inline: "center", block: "nearest" }); } catch (_) {} }
  }
  const s = SECTIONS.find((x) => x.id === R.sec);
  if (R.sec === "licensed") {
    setHtml($("#tabs"), LICENSED_PAGES.map(([k, t]) => `<a href="#/licensed${k === "overview" ? "" : "/" + k}" class="${R.tab === k ? "on" : ""}" ${R.tab === k ? 'aria-current="page"' : ""}>${esc(t)}</a>`).join(""));
  } else if (R.sec === "intafaced") {
    setHtml($("#tabs"), "");
  } else if (curWs && Array.isArray(curWs.primary)) {
    const linkWs = ([href, label, secId, tabId, proOnly]) => {
      const on = R.sec === secId && (tabId === null || R.tab === tabId);
      return `<a href="${href}" class="${on ? "on" : ""}${proOnly ? " pro-only" : ""}" ${on ? 'aria-current="page"' : ""}>${esc(label)}</a>`;
    };
    const extra = (curWs.lab || []).filter(([href, , secId, tabId]) => !(VIEWER && (VIEWER_HIDDEN_TABS[secId] || []).includes(tabId)) && tabInEdition(href));
    const activeExtra = extra.find(([, , secId, tabId]) => R.sec === secId && R.tab === tabId);
    const moreHtml = extra.length
      ? `<details class="tab-more pro-only${activeExtra ? " on" : ""}"><summary aria-label="More pages">${activeExtra ? `Lab · ${esc(activeExtra[1])}` : `Lab (${extra.length})`} ▾</summary><div class="tab-more-menu" role="menu">${extra.map(linkWs).join("")}</div></details>`
      : "";
    setHtml($("#tabs"), curWs.primary.filter(([href]) => tabInEdition(href)).map(linkWs).join("") + moreHtml);
  } else if (s && s.tabs) {
    const allTabs = tabsOf(s).filter(([k]) => !(VIEWER && (VIEWER_HIDDEN_TABS[s.id] || []).includes(k)) && tabInEdition(`#/${s.id}/${k}`));
    const secList = (VIEWER && s.id === "home") ? ["cockpit", "accounts"] : (SECONDARY_TABS[s.id] || []);
    const primary = allTabs.filter(([k]) => !secList.includes(k));
    const extra = allTabs.filter(([k]) => secList.includes(k));
    const activeExtra = extra.find(([k]) => k === R.tab);
    const linkHtml = ([k, t]) => `<a href="#/${s.id}/${k}" class="${R.tab === k ? "on" : ""}" ${R.tab === k ? 'aria-current="page"' : ""}>${esc(t)}</a>`;
    const moreLabel = s.id === "strategies" ? "Quant Lab" : "More";
    const moreHtml = extra.length
      ? `<details class="tab-more pro-only${activeExtra ? " on" : ""}"><summary aria-label="More pages">${activeExtra ? `${moreLabel} · ${esc(activeExtra[1])}` : `${moreLabel} (${extra.length})`} ▾</summary><div class="tab-more-menu" role="menu">${extra.map(linkHtml).join("")}</div></details>`
      : "";
    setHtml($("#tabs"), primary.map(linkHtml).join("") + moreHtml);
  } else {
    setHtml($("#tabs"), "");
  }
  // APEX TERMINAL (licensed): no money switch, no paper-book picker, no Go-Live pill and no HALT at the top: nothing private, no control.
  const licensed = UI.edition === "terminal";
  const moneyEl = $("#money");
  if (moneyEl.hidden !== licensed) moneyEl.hidden = licensed;
  setHtml(moneyEl, licensed ? "" : Object.entries(MONEY).filter(([k]) => k !== "testnet").map(([k, t]) => `<button data-money="${k}" aria-pressed="${UI.money === k}" title="${esc(MONEY_TIP[k])}">${t}</button>`).join(""));
  const pick = $("#book-pick"), sel = $("#book-select");
  const pickHidden = licensed || UI.money !== "paper";
  if (pick.hidden !== pickHidden) pick.hidden = pickHidden;
  if (!licensed && UI.money === "paper") {
    const books = paperBooks(), cur = paperSel();
    const html = (books.length ? books : cur ? [cur] : []).map((b) => `<option value="${esc(b)}" ${b === cur ? "selected" : ""}>${esc(b)}</option>`).join("") || "<option>reading…</option>";
    setHtml(sel, html);
  }
  setHtml($("#golive-slot"), licensed ? "" : goLivePill());
  setHtml($("#halt-slot"), licensed ? "" : haltButton("top-halt"));
  // Hide balance hides account figures: the licensed edition has none, so its switch is not shown there.
  const hb = $("#btn-hide");
  if (hb && hb.setAttribute) {
    if (hb.hidden !== licensed) hb.hidden = licensed;
    if (hb.getAttribute("aria-pressed") !== String(HIDE)) hb.setAttribute("aria-pressed", String(HIDE));
    const ht = HIDE ? "Show balance" : "Hide balance";
    if (hb.title !== ht) hb.title = ht;
    setHtml(hb, EYE(HIDE));
  }
  const whoEl = $("#who");
  if (whoEl) {
    if (IS_PREVIEW) whoEl.innerHTML = `Investor preview <button class="ghost small" data-exit-preview="1" style="margin-left:6px">Exit</button>`;
    else whoEl.textContent = VIEWER ? `View-only link${WHO ? " · " + WHO : ""}` : "";
  }
}
function goLivePill() {
  if (VIEWER) return "";
  const dk = D("/api/desk"), mn = D("/api/mainnet");
  const armed = (mn && typeof mn === "object" && Object.prototype.hasOwnProperty.call(mn, "armed"))
    ? Boolean(mn.armed)
    : Boolean(dk && dk.mainnet_armed);
  if (armed) return `<a class="top-golive armed" href="#/treasury/golive" title="Mainnet is ARMED with real capital. Open Go live to review or disarm.">LIVE ARMED</a>`;
  const rd = (dk && dk.mainnet_readiness) || null;
  const mnItems = mn && mn.readiness && Array.isArray(mn.readiness.items) ? mn.readiness.items : null;
  const green = mnItems ? mnItems.filter((i) => i && i.ok).length : (rd && isNum(rd.green) ? rd.green : null);
  const total = mnItems ? mnItems.length : (rd && isNum(rd.total) ? rd.total : null);
  if (isNum(green) && isNum(total) && total > 0) {
    const readyToArm = green >= total - 1;
    const cls = readyToArm ? "ok" : "warn";
    return `<a class="top-golive ${cls}" href="#/treasury/golive" title="New account setup & Go-Live checklist (${green} of ${total} checks green). Mainnet stays disarmed until you arm it.">Setup ${green}/${total} ›</a>`;
  }
  return `<a class="top-golive" href="#/treasury/golive" title="Open New Account Setup & Go-Live launch checklist">Go live ›</a>`;
}
// W66 (after #665): the funded loop also holds on the fleet's state/paper/GLOBAL_HALT. Only the owner is told which file and how to lift it;
// a viewer sees "halted". Lift HALT clears only state/mainnet/HALT, so it is not offered while GLOBAL_HALT holds the loop.
const MN_GLOBAL_HALT_NOTE = "Held by the fleet's GLOBAL_HALT (phone / fleet kill) — delete state/paper/GLOBAL_HALT on this host to lift";
function mnOwnHalt(mn) { return !!(mn && (Object.prototype.hasOwnProperty.call(mn, "halt_own") ? mn.halt_own : mn.halt)); }
function mnGlobalHaltNote(mn, cls = "small warn-t") { return mn && mn.global_halt && !VIEWER ? `<div class="${cls}" data-global-halt="1">${esc(MN_GLOBAL_HALT_NOTE)}.</div>` : ""; }
function mnHaltAct(mn, cls = "ghost") {                   // the loop's own HALT switch: no "Lift" while the fleet's GLOBAL_HALT holds it
  const own = mnOwnHalt(mn);
  if (mn && mn.global_halt) return own ? "" : act("mainnet.halt", { value: true }, "Also halt this loop", cls);
  return act("mainnet.halt", { value: !own }, own ? "Lift halt" : "Halt", cls);
}
function haltTarget() {                                   // which HALT the switch at the top means: the runner (or mainnet copy) of the money chosen
  if (UI.money === "live") {
    const mn = D("/api/mainnet"), mm = M("/api/mainnet");
    if (mn && typeof mn === "object") {
      // W66: "halt" is what the loop reads (its own HALT or the fleet's GLOBAL_HALT); the switch toggles only its own state/mainnet/HALT
      const own = mnOwnHalt(mn), fleet = !!mn.global_halt;
      return { action: "mainnet.halt", on: !!mn.halt || own || fleet, own, fleet, cached: !!mm.cached, unknown: false, params: { value: !own }, fl: { action: "mainnet.flatten", on: !!mn.flatten, params: { value: !mn.flatten } } };
    }
    // Fail-safe on /api/mainnet 503 or telemetry outage: keep owner's one-way set-HALT / set-FLATTEN clickable!
    return {
      action: "mainnet.halt",
      on: false,
      cached: false,
      unknown: true,
      err: mm && mm.err ? String(mm.err) : "",
      params: { value: true },
      fl: { action: "mainnet.flatten", on: false, params: { value: true } },
    };
  }
  const name = UI.money === "testnet" ? (tnName() ? `${tnName()}/testnet` : null) : paperSel();
  const r = name && runnerRow(name), rm = M("/api/runners");
  if (!r) return null;
  const f = r.flags || {};
  return { action: "runner.halt", on: !!f.HALT, cached: !!rm.cached, unknown: false, params: { target: name, value: !f.HALT }, fl: { action: "runner.flatten", on: !!f.FLATTEN, params: { target: name, value: !f.FLATTEN } }, name };
}
function haltButton(cls) {
  const h = haltTarget();
  if (!h || (VIEWER && !IS_PREVIEW) || UI.edition === "terminal") return "";   // W63 E2: the owner's preview keeps its HALT
  const what = h.action === "mainnet.halt" ? "no new orders, reductions still go" : "no orders at all from this runner, its own limit flattens still fire";   // audit A5: a runner's HALT holds every order
  const stale = h.cached ? " (saved copy)" : "";
  // Audit A8: top button is never a blind toggle that lifts HALT on a stray tap; lifting lives on Risk (with typed phrase on mainnet).
  if (h.on) return `<a class="ghost ${cls} on" href="#/risk" title="${esc(`Halted: ${what}. ${h.fleet && !VIEWER ? MN_GLOBAL_HALT_NOTE + "." : "Open Risk to review or lift the halt."}`)}">HALTED${stale} · Risk ›</a>`;
  const setParams = h.action === "mainnet.halt" ? { value: true } : { target: h.name, value: true };
  const unconfirmed = !!(UI.haltUnconfirmed && UI.haltUnconfirmed.action === h.action);
  const label = unconfirmed ? "HALT · RETRY" : `HALT${stale}`;
  const titleTxt = unconfirmed
    ? "Previous HALT outcome UNCONFIRMED (transport error). Click to retry HALT immediately."
    : h.unknown
      ? "Mainnet status unavailable — one-way emergency HALT remains clickable. Asks you first."
      : `HALT: ${what}, from the next pass. Asks you first.`;
  const extra = (h.unknown ? 'data-halt-unverified="1" ' : "")
    + (unconfirmed ? 'data-halt-unconfirmed="1" ' : "")
    + `title="${esc(titleTxt)}"`;
  return act(h.action, setParams, label, cls + (unconfirmed ? " on" : ""), extra);
}

/* ------------------------------------------------------------------------------------------ Wave 39-C: edition shell, firewall, Command HUD */
// The page a route names, as "#/section/tab" (the coin page is "#/coin"): what the edition firewall is asked about.
function canonicalHash(R) { return R.sec === "coin" ? "#/coin" : `#/${R.sec}${R.tab ? "/" + R.tab : ""}`; }
const OWNER_ONLY_ROUTE_RX = /^#\/(?:admin(?:\/|$)|intafaced(?:\/|$)|treasury\/(?:golive|desk)(?:\/|$)|system\/(?:status|jobs|phones|logs|control|docs)(?:\/|$))/i;
function isRouteAllowedNow(href) {
  const h = String(href || "");
  if (!h.startsWith("#/")) return true;
  const S = fosStudio();
  if (S && typeof S.isRouteAllowed === "function") return S.isRouteAllowed(UI.edition, h, { viewer: VIEWER });
  if (UI.edition === "terminal") return /^#\/(?:licensed|terminal|markets|system\/guide)(?:\/|$)/i.test(h);
  if (VIEWER) return !OWNER_ONLY_ROUTE_RX.test(h);
  return true;
}
function guardedLink(href, labelHtml, extraAttrs = "") {
  return isRouteAllowedNow(href) ? `<a href="${esc(href)}"${extraAttrs ? " " + extraAttrs : ""}>${labelHtml}</a>` : "";
}
// A tab link is shown only when the active edition lets that page open (the licensed edition hides everything behind its IP firewall).
function tabInEdition(href) {
  const S = fosStudio();
  return !S || UI.edition !== "terminal" || S.isRouteAllowed("terminal", href, { viewer: VIEWER });
}
// Where to go instead of this route, or null. A view-only link never opens the MM desk (it is sent to the licensed edition), and never an
// owner page; the licensed edition opens only its own pages. Asked before anything is drawn, so nothing behind the firewall flashes.
function editionGuard() {
  const R = route();
  const S = fosStudio();
  if (!S) {
    if (UI.edition === "terminal" && !["licensed", "terminal", "markets", "system"].includes(R.sec)) return "#/licensed";
    return null;
  }
  if (VIEWER && R.sec === "intafaced") {
    // For this visit only: the stored edition (the viewer's own choice) is never overwritten by a link they were sent.
    UI.edition = UI.fosState.edition = "terminal";
    return "#/licensed";
  }
  if (UI.edition === "terminal" && R.sec === "coin") return editionHome(S);
  if (!S.isRouteAllowed(UI.edition, canonicalHash(R), { viewer: VIEWER })) return editionHome(S);
  return null;
}
function editionHome(S) {
  const ed = S.getEdition(UI.edition, { viewer: VIEWER });
  return VIEWER ? ed.viewerDefaultRoute : ed.defaultRoute;
}
const CMDK_PLACEHOLDER_INTERNAL = "Jump to a desk, coin, strategy or mnemonic (e.g. OEV, HIP3, SQUEEZE, CRISIS, LAYOUT RISK, AMBER)…";
const CMDK_PLACEHOLDER_TERMINAL = "Search licensed pages, symbols, algos, or commands (: / Ctrl+K)…";
function applyEditionChrome() {
  if (typeof document === "undefined") return;
  if (document.body && document.body.dataset && document.body.dataset.edition !== UI.edition) document.body.dataset.edition = UI.edition;
  const ver = meta("apex-version"), be = $("#brand-edition"), bt = $("#brand-tagline");
  const beText = `${EDITION_LABEL[UI.edition] || "APEX"}${ver && !/[{}]/.test(ver) ? " · v" + ver : ""}`, btText = EDITION_TAG[UI.edition] || "SYSTEMATIC TRADING";
  if (be && be.textContent !== beText) be.textContent = beText;
  if (bt && bt.textContent !== btText) bt.textContent = btText;
  const cmdIn = $("#cmdk-input");
  if (cmdIn) {
    const wantPh = UI.edition === "terminal" ? CMDK_PLACEHOLDER_TERMINAL : CMDK_PLACEHOLDER_INTERNAL;
    if (cmdIn.placeholder !== wantPh) cmdIn.placeholder = wantPh;
  }
  const cmdFoot = document.querySelector(".cmdk-foot");
  if (cmdFoot) {
    const wantFoot = UI.edition === "terminal"
      ? "Enter opens · Esc closes · : or Ctrl+K search · ? help"
      : "Enter opens · Esc closes · g then h p t m s r y x · ? help";
    if (cmdFoot.textContent !== wantFoot) cmdFoot.textContent = wantFoot;
  }
}
const NAV_SHORT = { "Pro Charts & Depth": "Charts", "Execution Algos & TCA": "Algos", "Markets & Rates": "Markets", "Data & Research": "Research", "Terminal Hub": "Hub",
  "MM Command": "MM desk", "14-Venue & Arb": "Venues", "Risk & Guardrails": "Risk", "Capital & Desk": "Capital", "Investor Room": "Investor", "Pro Terminal": "Terminal" };
const NAV_GROUP = { terminal: "trade", markets: "trade", coin: "trade" };
function navActive(items, R) {
  const cur = canonicalHash(R);
  const secOf = (href) => String(href).replace(/^#\/?/, "").split("/")[0];
  const grp = (sec) => (UI.edition === "prime" ? NAV_GROUP[sec] || sec : sec);
  return items.find((i) => i.href === cur) || items.find((i) => cur.indexOf(i.href + "/") === 0) || items.find((i) => grp(secOf(i.href)) === grp(R.sec)) || null;
}
// Wave 55: the top capsule carries the edition's primary workspaces (plus Go-Live for the PRIME owner); the rail carries the desks, so
// no destination is listed twice on a desktop. A phone has no rail: its dock carries the primary workspaces.
const RAIL_DESK_ICON = { neural: "neural", terminal: "terminal", markets: "markets", options: "markets", outcomes: "markets", costs: "trade", warroom: "risk",
  golive: "treasury", venues_custody: "treasury", system: "system", admin: "admin", intafaced: "neural", licensed: "terminal", home: "home" };
const RAIL_DESK_GROUP = { neural: "Intelligence", terminal: "Intelligence", markets: "Intelligence", options: "Intelligence", outcomes: "Intelligence", costs: "Intelligence",
  warroom: "Operations", golive: "Operations", venues_custody: "Operations", system: "Operations", admin: "Operations", home: "Operations", intafaced: "Editions", licensed: "Editions" };
function pillNavItems(S, R) {
  const nav = S.getEditionNav(UI.edition, { viewer: VIEWER });
  const cur = canonicalHash(R), golive = UI.edition === "prime" && !VIEWER;
  const onGo = golive && cur === "#/treasury/golive";
  const on = onGo ? null : navActive(nav.primary, R);
  const items = nav.primary.map((i) => ({ label: NAV_SHORT[i.label] || i.label, href: i.href, on: on === i, title: i.q }));
  if (golive) items.push({ label: "Go-Live", href: "#/treasury/golive", on: onGo, title: "New account setup & Go-Live launch checklist" });
  return items;
}
function drawEditionNav(S, R) {
  const nav = S.getEditionNav(UI.edition, { viewer: VIEWER });
  const AT = typeof window !== "undefined" ? window.ApexAtelier : null;
  const edPillHtml = AT && typeof AT.renderRailEditionPillHtml === "function"
    ? AT.renderRailEditionPillHtml(UI.edition, { viewer: VIEWER, editionLock: EDITION_LOCK })
    : (EDITION_LOCKED_TERMINAL
      ? '<div class="at-ed-pill at-ed-pill-locked" data-edition-locked="terminal"><span class="at-ed-seg is-on" aria-current="true">TERMINAL</span></div>'
      : S.renderEditionSwitcherHtml(UI.edition, { viewer: VIEWER }));
  setHtml($("#fos-edition-slot"), edPillHtml);
  const inPill = pillNavItems(S, R).map((i) => i.href);
  const cur = canonicalHash(R);
  const quick = nav.quickJump.filter((q) => !nav.primary.some((p) => p.href === q.href) && !inPill.includes(q.href));
  let lastGroup = "";
  setHtml($("#rail-links"), quick.map((q) => {
    const on = cur === q.href || cur.indexOf(q.href + "/") === 0;
    const grp = RAIL_DESK_GROUP[q.id] || "Desks";
    const head = grp !== lastGroup ? `<div class="rail-group at-rail-h">${esc(grp)}</div>` : "";
    lastGroup = grp;
    return `${head}<a class="nav fos-rail-quick at-rail-link${on ? " on" : ""}" href="${esc(q.href)}" ${on ? 'aria-current="page"' : ""}>${icon(RAIL_DESK_ICON[q.id] || "home")}<span>${esc(q.label)}</span><i class="at-rail-dot" aria-hidden="true"></i></a>`;
  }).join("")
    + `<button type="button" class="nav fos-rail-allpages at-rail-all" data-fos-all-pages="1" title="Every page and command (Ctrl+K)"><span>All pages</span><span class="kbd">Ctrl K</span></button>`);
  const mob = navActive(nav.mobile, R);
  setHtml($("#tabbar"), nav.mobile.map((i) => `<a class="${mob === i ? "on" : ""}" href="${esc(i.href)}" ${mob === i ? 'aria-current="page"' : ""} title="${esc(i.label)}">${icon(i.icon)}<span>${esc(NAV_SHORT[i.label] || i.label)}</span></a>`).join(""));
}
// Switch edition: remembered on this device, the shell re-themed at once, then the edition's own home page opens (or `target`, if given).
function setEdition(id, target) {
  const S = fosStudio(), next = EDITION_LOCKED_TERMINAL ? "terminal" : normEdition(id);
  const changed = next !== UI.edition;
  UI.edition = UI.fosState.edition = next;
  if (!EDITION_LOCKED_TERMINAL) store.set("edition", next);
  if (changed) {
    clearEditionTransientUi();
    syncWireEdition();
    notifySwEdition(next);
  }
  applyEditionChrome();
  const ed = S ? S.getEdition(next, { viewer: VIEWER }) : null;
  const dest = target && (!S || S.isRouteAllowed(next, target, { viewer: VIEWER })) ? target : ed ? (VIEWER ? ed.viewerDefaultRoute : ed.defaultRoute) : (next === "terminal" ? "#/licensed" : "#/home");
  if (location.hash !== dest) location.hash = dest;
  else render();
}
// What the edition studio's renderers read: the overview, the intelligence workbench (owner: the services read carries the full one), the
// roll-up and the last live stream frame. Market snapshots only: no account, book or desk figure is handed to it.
function fosPayload() {
  const o = D("/api/overview") || {};
  if (UI.edition === "terminal") return licensedPayload(o);
  const svc = !VIEWER ? D("/api/services") : null;
  const iw = (svc && svc.intel_workbench) || o.intel_workbench || {};
  return { overview: o, intel_workbench: iw, intel_summary: o.intel_summary || iw.intel_summary || null, stream: liveSnap() || {}, venues: D("/api/venues/connectivity") || null,
    frontier_engines_v22_1: frontierEnginesForEdition() };
}
// The public market network: the stream's public mids and 24 h context are read from it (never an account; acc() alone picks those).
const PUBLIC_NET = "mainnet";
const publicOf = (x) => (x && typeof x === "object" && x[PUBLIC_NET] && typeof x[PUBLIC_NET] === "object" ? x[PUBLIC_NET] : {});
// The licensed edition's whole input (Wave 40-E IP firewall): the R1 USD rate map and the public market parts of the live stream.
// No services read, no intelligence workbench, no account, fill or alert from the stream.
function licensedPayload(o) {
  const iw = (o && o.intel_workbench) || {}, sum = (o && o.intel_summary) || iw.intel_summary || {};
  const md = sum.master_desks_board || iw.master_desks_board || (o && o.master_desks_board) || {};
  const rm = md.usd_rate_map || (o && o.usd_rate_map) || null;
  const st = liveSnap() || {}, at = (x) => (x && typeof x === "object" ? x[PUBLIC_NET] : null);
  const stream = { mids: { [PUBLIC_NET]: publicOf(st.mids) }, mids_at: { [PUBLIC_NET]: at(st.mids_at) }, ctx: { [PUBLIC_NET]: publicOf(st.ctx) },
    ctx_at: { [PUBLIC_NET]: at(st.ctx_at) }, movers24: st.movers24 || null };
  return { usd_rate_map: rm, stream };
}
function liveSnap() {
  const st = typeof window !== "undefined" && window.ApexLive && window.ApexLive.state;
  return st && st.snap && typeof st.snap === "object" ? st.snap : null;
}
function liveConn() {
  if (typeof navigator !== "undefined" && navigator.onLine === false) return "offline";
  const st = typeof window !== "undefined" && window.ApexLive && window.ApexLive.state;
  if (!st) return "connecting";
  const fresh = isNum(st.gotAt) && st.gotAt > 0 && Date.now() - st.gotAt < 25000;
  if (st.mode === "poll") return fresh ? "poll" : "reconnecting";
  return fresh ? "live" : "connecting";
}
// The three alert buckets for the money being watched. On a view-only link or in the licensed edition an alert's "Open" link never points
// at a page that edition cannot open: it points at the edition's own home instead.
function shellTriage() {
  const T = fosTriage();
  if (!T) return null;
  let t;
  try { t = T.buildTriageFromPayload(D("/api/overview") || null, liveSnap(), UI.money); } catch (e) { return null; }
  const S = fosStudio();
  if (t && S && (VIEWER || UI.edition === "terminal")) {
    const home = editionHome(S);
    const fix = (a) => (a && !S.isRouteAllowed(UI.edition, a.route, { viewer: VIEWER }) ? { ...a, route: home } : a);
    t = { ...t, actionable_live: (t.actionable_live || []).map(fix), relevant_live: (t.relevant_live || []).map(fix), stale_feeds: (t.stale_feeds || []).map(fix) };
  }
  return t;
}
// The Command HUD above the health line. Drawn once per edition; afterwards only its pills, counts, link state and clock are patched in
// place, so the oscilloscope canvas (and its animation loop) survives every data refresh and every live tick.
function drawHud() {
  const slot = typeof document !== "undefined" ? $("#fos-hud-slot") : null, T = fosTriage(), S = fosStudio();
  const on = !!(slot && typeof slot.querySelector === "function" && T && S);
  if (document.body && document.body.classList && typeof document.body.classList.toggle === "function") document.body.classList.toggle("fos-hud-on", on);
  if (!on) return false;
  const t = shellTriage();
  if (!t) return false;
  const ed = S.getEdition(UI.edition, { viewer: VIEWER });
  const html = T.renderCommandHudBarHtml(t, ed, { viewer: VIEWER, connection: liveConn() });
  const hud = slot.querySelector("[data-fos-command-hud]");
  if (!hud || hud.getAttribute("data-edition") !== ed.id) {
    const AT = typeof window !== "undefined" ? window.ApexAtelier : null;   // Wave 55: the phone's edition switch is the same 3-segment pill as the rail's
    const edMobile = AT && typeof AT.renderRailEditionPillHtml === "function"
      ? AT.renderRailEditionPillHtml(UI.edition, { viewer: VIEWER, editionLock: EDITION_LOCK })
      : (EDITION_LOCKED_TERMINAL
        ? '<div class="at-ed-pill at-ed-pill-locked" data-edition-locked="terminal"><span class="at-ed-seg is-on" aria-current="true">TERMINAL</span></div>'
        : S.renderEditionSwitcherHtml(UI.edition, { viewer: VIEWER, compact: true }));
    slot.innerHTML = `<div class="fos-hud-mount" data-fos-hud-mount="1">${html}</div><div class="fos-hud-ed-mobile">${edMobile}</div>`;
    const cv = slot.querySelector("canvas[data-fos-scope]");
    if (cv) UI.fosScope = T.mountKineticScope(cv);
    return true;
  }
  const tmp = document.createElement("div");
  tmp.innerHTML = html;
  const fresh = tmp.querySelector("[data-fos-command-hud]");
  if (!fresh) return true;
  for (const sel of [".fos-hud-center", ".fos-hud-right", "[data-fos-conn]"]) {
    const a = hud.querySelector(sel), b = fresh.querySelector(sel);
    if (a && b && a.innerHTML !== b.innerHTML) a.innerHTML = b.innerHTML;
  }
  const node = hud.querySelector(".fos-live-node"), nodeB = fresh.querySelector(".fos-live-node");
  if (node && nodeB && node.className !== nodeB.className) node.className = nodeB.className;
  return true;
}
function openAlerts(tab) {
  UI.alertTab = ["live", "stale", "sim"].includes(tab) ? tab : UI.alertTab || "live";
  openDrawer("alerts", "Alert triage");
}
function alertsDrawerHtml() {
  const T = fosTriage(), t = shellTriage();
  if (!T || !t) return '<div class="muted small">The alert triage is not loaded on this page.</div>';
  return T.renderAlertTriageDrawerHtml(t, { activeTab: UI.alertTab, viewer: VIEWER, edition: UI.edition });
}
// The context ribbon (what this page answers, the edition's scope, the one next step) and, on Home, the executive lenses.
function pageGuideHtml(R) {
  const S = fosStudio();
  return S ? S.renderPageGuideBannerHtml(R.sec, R.tab || "", UI.edition, { viewer: VIEWER }) : "";
}
function homeLensHtml(R) {
  const S = fosStudio();
  if (!S) return "";
  const t = shellTriage();
  const counts = { pulse: t ? `${t.relevant_live_count} live` : "" };
  return `<div class="fos-home-lenses" data-fos-home-lens-wrap="1">${pageGuideHtml(R)}${S.renderPrimeLensBarHtml(UI.fosHomeLens, counts)}
    <div class="fos-home-lenses-foot"><span>Pick a lens to focus the deck; Full Stack shows every panel. Your choice is kept on this device.</span>
    <button type="button" class="fos-btn is-quiet" data-fos-hide-sim="1" aria-pressed="${UI.hideSimulated}" title="Offline stress fixtures are quarantined: never counted as live alerts">${UI.hideSimulated ? "Simulated fixtures hidden" : "Simulated fixtures shown"}</button></div></div>`;
}
// The edition studio's delegated controls (bound once on #view): a lens redraws the Home deck; planner inputs update in place and are kept.
// A slider drag updates the planner in place many times a second: its state is kept on this device once it settles (debounced).
const STORE_LATER = {};
function storeLater(k, v) { clearTimeout(STORE_LATER[k]); STORE_LATER[k] = setTimeout(() => { delete STORE_LATER[k]; store.set(k, v); }, 350); }
function onFosChange(kind, st) {
  if (kind === "lens") { UI.fosHomeLens = HOME_LENS_IDS.includes(st.lens) ? st.lens : "all"; store.set("fosHomeLens", UI.fosHomeLens); render(); }
  else if (kind === "mm") { UI.mmState = st.mm; storeLater("fosMm", st.mm); }
  else if (kind === "algo") { UI.algoState = st.algo; storeLater("fosAlgo", st.algo); }
  else if (kind === "aum") { UI.aumPreset = st.aum; storeLater("fosAum", st.aum); }
}
// Plain-English help for the two edition workspaces (they live outside SECTIONS, so /api/guide has no entry for them).
const EDITION_HELP = {
  intafaced: {
    answers: "How our own market-making book on Intafaced should quote, skew and hedge, with the three-plane isolation from customer funds stated up front.",
    panels: [["Three-plane isolation banner", "APEX's unified-mode trading account is separate from Intafaced's builder-fee address; APEX never reads a customer order or holds customer funds."],
      ["Quote planner", "An Avellaneda-Stoikov model on this device: move the half-spread, skew, size and risk aversion and the bid, ask and ladder redraw. It sends no order."],
      ["Hedge matrix and toxic-flow guards", "Which of the 14 venues can hedge each leg, and the guards (cascade veto, vol regime, 30 s markout) that pull quotes when flow turns toxic."]],
    red: [["Isolation check failed", "The desk snapshot says the planes are not isolated: quoting must stay off until the separation is restored and verified."],
      ["Toxic flow", "Markouts or the cascade veto say informed flow is hitting the quotes: widen or pull the quotes before anything else."]],
  },
  licensed: {
    answers: "The commercial licensed terminal: live public market data, execution-algo planning, cost calculators and pro charts. Every figure is either LIVE PUBLIC MARKET data or a COMMERCIAL MODEL computed on this device.",
    panels: [["IP firewall shield", "States the edition's scope: public market data and client-side models only. No proprietary strategy, private account or trading control is part of the licensed terminal."],
      ["Execution algo workbench", "Plan a parent order with TWAP, VWAP, IS, POV, Iceberg or SOR: the fill schedule and the estimated saving against a single market order. A model on this device; no order is sent."],
      ["Cost and capital toolkit", "Public USD borrow and lend rates, public funding and basis, the AUM fee-compression calculator and the pre-trade cost model, each labelled LIVE PUBLIC MARKET or COMMERCIAL MODEL."]],
    red: [["Standby", "The live market feed has not answered yet: nothing is estimated in its place, the panel says it is awaiting the live market feed."],
      ["Outside the licensed edition", "A page that is not part of the licensed terminal was asked for: the terminal opens its hub instead."]],
    // The "?" help for every page the licensed edition opens (Wave 40-E): its own words, never the internal guide.
    routes: {
      terminal: {
        answers: "Pro charts on public market data: multi-timeframe candles with EMA, VWAP, Bollinger, Volume Profile and RSI overlays, and the live public order book with its execution-impact walk.",
        panels: [["Watchlist", "Live public mid and 24 h change for each coin of the licensed watchlist; tap a coin to chart it."],
          ["Pro chart", "Candles from Hyperliquid public market data. Scroll to zoom, drag to pan, double-click to reset."],
          ["L2 depth and impact", "The public order book: spread, micro-price, imbalance and the slippage of a market order walked through the book."]],
        red: [["Price history unavailable", "The public candle feed did not answer; nothing is drawn in its place."],
          ["Prices stop moving", "The live price pill turns amber, then red, when public prices stop arriving."]],
      },
      markets: {
        answers: "Live public market context: the whole market's 24 h movers, the options volatility surface and prediction markets, from public data only.",
        panels: [["Movers", "Since you opened the page, and the 24 h up and down lists across the Hyperliquid public market (coins trading over $1M a day). Tap a coin to chart it."],
          ["Options and vol surface", "Implied volatility, skew and term structure from public options data."],
          ["Outcome markets", "Prediction and weather market prices once a public feed is connected; nothing is estimated before."]],
        red: [["24 h context not read yet", "The public market context has not arrived; it fills in within a minute."]],
      },
      research: {
        answers: "Read-only market intelligence for licensed users: public USD rates, public funding and basis, and the cost models.",
        panels: [["USD borrow, lend and public funding", "Rates read from public venues, each with its venue, instrument and tenor."],
          ["Pre-trade cost model", "The modelled impact, fee and spread of the order planned in the algo workbench, and the client toxicity rule."],
          ["Launchpad", "One tap to the Pro chart, the movers, the options surface and the outcome markets."]],
        red: [["Awaiting live market feed", "A public rate has not been read yet; the panel stays empty rather than estimate it."]],
      },
      system: {
        answers: "How to read the licensed terminal: what each page answers, which figures are live public market data and which are commercial models.",
        panels: [["Page map", "Every page of the licensed edition and the question it answers."], ["Labels", "LIVE PUBLIC MARKET marks data read from public venues; COMMERCIAL MODEL marks a calculation made on this device."]],
        red: [["A page opens the hub instead", "That page is not part of the licensed terminal."]],
      },
    },
  },
};
// The licensed edition's page map (System > Guide and the "?" help there): its own pages only, in its own words.
const LICENSED_GUIDE_PAGES = [
  ["#/licensed", "Terminal hub", "Market pulse, the execution-algo workbench, the cost toolkit and the charting launchpad."],
  ["#/licensed/algos", "Execution algos", "Plan a parent order (TWAP, VWAP, IS, POV, Iceberg, SOR) and see its schedule and modelled cost."],
  ["#/licensed/costs", "Cost and capital toolkit", "Public USD rates and funding, the AUM fee-compression calculator and the pre-trade cost model."],
  ["#/terminal", "Pro charts and depth", "Candles with overlays and the live public order book for the licensed watchlist."],
  ["#/markets/moving", "Markets and rates", "The whole market's 24 h movers and live context."],
  ["#/markets/options", "Options and vol surface", "Implied volatility, skew and term structure."],
  ["#/markets/outcomes", "Prediction and weather", "Outcome-market prices and settlement once a public feed is connected."],
  ["#/strategies/research", "Market intelligence", "Read-only rates, funding and cost models."],
];
const EDITION_PAGE_LABEL = { intafaced: "Intafaced MM desk", licensed: "Licensed terminal" };

/* ------------------------------------------------------------------------------------------ health in one line until something is wrong */
function codeChangedBanner() {
  return (!VIEWER && UI.codeChanged) ? `<div class="banner warn" style="flex-basis:100%">A newer version of the Control Center is on this PC but not running yet. Stop it (System › Status, Stop app), then start <b>APEX Control Center.bat</b> again.</div>` : "";
}
function healthLine() {
  return codeChangedBanner() + healthLine0();
}
function healthLine0() {
  const o = D("/api/overview"), om = M("/api/overview");
  if (!o) return om.err ? `<span class="dot bad"></span>Status could not be read: ${esc(om.err)}` : `<span class="dot"></span>Reading status…`;
  const bad = (o.health && o.health.bad) || [];
  const stopped = (o.loops || []).filter((l) => l.running === false);
  const items = bad.map((b) => esc(b)).concat(stopped.map((l) => `${esc(l.label)} has stopped (${esc(l.note)})`));
  const at = tms(o.health && o.health.at);
  const d = new Date(), clk = `<span class="clock num">${d.toISOString().slice(11, 16)} UTC · ${d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })} here</span>`;
  if (!items.length) return `<span class="hl-quiet-ok"><span class="dot ok"></span>All running · status check ${ago(at)}${om.cached ? " · saved copy" : ""} ${clk}</span>`;
  return `<span class="dot warn"></span><b>${items.length} thing${items.length === 1 ? "" : "s"} to look at</b> · status check ${ago(at)}
    <button class="ghost" data-health-toggle aria-expanded="${UI.healthOpen}">${UI.healthOpen ? "Hide" : "Show"}</button>${guardedLink("#/system/status", "System ›")} ${clk}
    ${UI.healthOpen ? `<div class="health-detail">${items.map((x) => `<div>${x}</div>`).join("")}</div>` : ""}`;
}

/* ------------------------------------------------------------------------------------------ pages */
const PAGES = {};
const accNote = (A) => A.loading ? `<div class="card empty">Reading the ${esc(A.venue || "account")}…</div>`
  : A.notConnected && A.money === "testnet" ? `<div class="card">${nc(A.venue + " account", "Testnet execution is retired under the Paper ($0) + Live Mainnet policy. Historical testnet archive logs (state/testnet_check/log.jsonl) remain read-only on #/trade/testnet.")}</div>`
  : A.notConnected ? `<section class="card full wr-empty-cta">
      <div class="wr-empty-cta-body">
        <div>
          <div class="wr-eyebrow">LIVE MAINNET PLUGIN · READ-ONLY WATCH READY</div>
          <h3>Ready for Your Live Hyperliquid Account</h3>
          <p class="small soft">${VIEWER ? "Live Hyperliquid account telemetry is not connected yet. Switch to Paper ($0) to inspect simulated shadow books." : "Paste your public wallet address on <b>Capital › Go live</b> to track live balances, open positions, and real P&amp;L here automatically. No private key is needed to view."}</p>
        </div>
        <div class="wr-empty-cta-actions">
          ${guardedLink("#/treasury/golive", "Plug In Live Account &rsaquo;", 'class="lh-btn-primary"')}
          <button type="button" class="lh-btn-ghost" data-money="paper">View Paper Book Instead</button>
        </div>
      </div>
    </section>`
  : `<div class="card"><div class="err">${esc(A.venue || "The account")} could not be read: ${esc(A.error || "no answer yet")}</div></div>`;
const moneyWord = () => ({ live: "Real money", testnet: "Testnet (demo money)", paper: "Paper (simulated)" }[UI.money]);

function activeHeroScenario(gm) {
  const vs = (gm && gm.verified_study) || {};
  const ft = (gm && gm.forward_tick) || {};
  const hl = (gm && gm.hl_only) || {};
  const omni = (gm && gm.full_system_omnibus) || {};
  const ts = (gm && gm.total_system_12pillar_suite) || {};
  const mode = UI.heroMode || "real_pc";
  if (mode === "omnibus_82") {
    const vmap = {
      separate: ["Separate Margin (Dynamic Ratchet)", omni.flagship_separate_margin || {}],
      prime_max: ["Prime Max-Prop (50V)", omni.prime_custody_max_prop_50v || omni.separate_margin_max_prop_50v || {}],
      haircut_070: ["0.70x Live Haircut Stress", omni.flagship_separate_margin_070_haircut || {}],
      cost_2x: ["2x Cost Stress", omni.flagship_separate_margin_2x_cost || {}],
    };
    const pair = vmap[UI.omnibusVariant] || vmap.separate;
    const p = pair[1] || {};
    return {
      mode: "omnibus_82",
      modeLabel: `82-Engine Omnibus · ${pair[0]}`,
      provenanceLabel: "OFFLINE FULL-SYSTEM INFRA MODEL · ZERO LIVE ORDERS",
      cagrPct: isNum(p.cagr_pct) ? p.cagr_pct : NaN,
      sharpe: isNum(p.sharpe) ? p.sharpe : NaN,
      maxDdPct: isNum(p.max_dd_pct) ? Math.abs(p.max_dd_pct) : NaN,
      enb: isNum(p.avg_enb) ? p.avg_enb : NaN,
      endingNavUsd: p.ending_nav_usd || null,
      profileObj: p,
    };
  }
  if (mode === "total_12pillar") {
    const list = Array.isArray(ts.profiles) ? ts.profiles : [];
    const chosen = list.find((x) => x && x.profile === UI.totalProfile) || list.find((x) => x && x.profile === "MAX_PROP_50V") || list[0] || {};
    return {
      mode: "total_12pillar",
      modeLabel: `12-Pillar Total-System · ${chosen.profile || "MAX_PROP_50V"}`,
      provenanceLabel: "OFFLINE CALIBRATED MODEL · DRY-RUN PLAN ONLY",
      cagrPct: isNum(chosen.cagr_pct) ? chosen.cagr_pct : NaN,
      sharpe: isNum(chosen.sharpe) ? chosen.sharpe : NaN,
      maxDdPct: isNum(chosen.max_dd_pct) ? Math.abs(chosen.max_dd_pct) : NaN,
      enb: isNum(chosen.avg_enb) ? chosen.avg_enb : NaN,
      endingNavUsd: chosen.yr1_nav_usd || null,
      profileObj: chosen,
    };
  }
  if (UI.realPcView === "hl_only") {
    const cagr = isNum(hl.cagr_pct) ? hl.cagr_pct : (isNum(vs.hl_only_cagr_pct) ? vs.hl_only_cagr_pct : NaN);
    const sr = isNum(hl.sharpe) ? hl.sharpe : (isNum(vs.hl_only_sharpe) ? vs.hl_only_sharpe : NaN);
    const dd = isNum(hl.max_dd_pct) ? Math.abs(hl.max_dd_pct) : (isNum(vs.max_dd_pct) ? Math.abs(vs.max_dd_pct) : NaN);
    return {
      mode: "real_pc",
      modeLabel: "Real-PC Main Stack · Pure HL-Only",
      provenanceLabel: "Real-PC study · PAPER_SHADOW_ONLY",
      cagrPct: cagr,
      sharpe: sr,
      maxDdPct: dd,
      enb: isNum(vs.avg_enb) ? vs.avg_enb : NaN,
      endingNavUsd: ft.hl_only_nav_usd || hl.ending_nav_usd || null,
      profileObj: hl,
    };
  }
  return {
    mode: "real_pc",
    modeLabel: "Real-PC Main Stack · Separate Margin",
    provenanceLabel: "Model projection · offline simulation",
    cagrPct: isNum(vs.cagr_pct) ? vs.cagr_pct : NaN,
    sharpe: isNum(vs.sharpe) ? vs.sharpe : NaN,
    maxDdPct: isNum(vs.max_dd_pct) ? Math.abs(vs.max_dd_pct) : NaN,
    enb: isNum(vs.avg_enb) ? vs.avg_enb : NaN,
    endingNavUsd: ft.all_exchanges_nav_usd || vs.ending_nav_usd || null,
    profileObj: vs,
  };
}

function heroModeSwitcherHtml(gm) {
  const modes = [
    ["real_pc", "6 Stacks & Netting", "6 independent same-account stacks + pre-execution netting + simulated (paper) real-PC study"],
    ["omnibus_82", "Alpha Frontier", "3D compounding ridge, honest 80%->160%->200-300% benchmark ladder & 91-engine omnibus"],
    ["total_12pillar", "Live Edge & MEV", "Live 6-source public market scanner, 6-vector 0-bp flashloans, 12-pillar total-system & risk oscilloscope"],
  ];
  return `<div class="ax-tabs" role="tablist" aria-label="APEX System Mode Switcher" data-v20-mode-switcher="1">
    ${modes.map(([id, lbl, tipTxt]) => `<button type="button" role="tab" data-hero-mode="${id}" class="${UI.heroMode === id ? "on" : ""}" aria-selected="${UI.heroMode === id}" title="${esc(tipTxt)}">${esc(lbl)}</button>`).join("")}
  </div>`;
}

function omnibusDetailHtml(gm) {
  const omni = (gm && gm.full_system_omnibus) || {};
  const variants = [
    ["separate", "Separate Margin", omni.flagship_separate_margin],
    ["prime_max", "Prime Max-Prop", omni.prime_custody_max_prop_50v],
    ["haircut_070", "0.70x Live Haircut", omni.flagship_separate_margin_070_haircut],
    ["cost_2x", "2x Cost Stress", omni.flagship_separate_margin_2x_cost],
  ];
  const varBar = `<div class="chips" role="group" aria-label="82-Engine Omnibus Variant" style="margin:8px 0">
    ${variants.map(([id, lbl, obj]) => {
      const c = obj && isNum(obj.cagr_pct) ? ` (${obj.cagr_pct >= 0 ? "+" : ""}${obj.cagr_pct.toFixed(1)}%)` : "";
      return `<button type="button" data-omni-variant="${id}" class="${UI.omnibusVariant === id ? "on" : ""}" aria-pressed="${UI.omnibusVariant === id}">${esc(lbl + c)}</button>`;
    }).join("")}
  </div>`;
  if (!omni.available) {
    return `<div class="fv-empty-box" style="margin-top:10px" data-v20-omnibus-panel="1">
      <div style="margin-bottom:6px">${pill("OFFLINE_FULL_SYSTEM_INFRA_MODEL · ZERO LIVE ORDERS", "warn")}</div>
      No <code>full_system_omnibus_model</code> block found in <code>grand_main_summary.json</code> yet (honest empty state; never fabricated).
    </div>`;
  }
  const pillars = Array.isArray(omni.pillars) ? omni.pillars : [];
  const pTbl = pillars.length ? tbl([
    { h: "Omnibus Pillar", f: (r) => `<b>${esc(String(r.pillar_id || "").replace(/_/g, " "))}</b>` },
    { h: "Sleeves", n: 1, f: (r) => isNum(r.sleeve_count) ? num(r.sleeve_count, 0) : DASH },
    { h: "Weight Share", n: 1, f: (r) => isNum(r.weight_share) ? `${(r.weight_share * 100).toFixed(1)}%` : DASH },
    { h: "P&L Contribution", n: 1, f: (r) => r.pnl_usd != null ? esc("$" + Number(r.pnl_usd).toLocaleString("en-US", { maximumFractionDigits: 0 })) : DASH },
  ], pillars) : "";
  const road = Array.isArray(omni.external_engines_roadmap) ? omni.external_engines_roadmap : [];
  return `<div style="margin-top:10px" data-v20-omnibus-panel="1">
    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;justify-content:space-between">
      <div>${pill("OFFLINE_FULL_SYSTEM_INFRA_MODEL", "warn")} ${pill("ZERO LIVE ORDERS", "info")} ${isNum(omni.total_sleeves) ? pill(`${omni.total_sleeves} Sleeves (${omni.real_pc_sleeves_count || 0} Real-PC + ${omni.external_infra_sleeves_count || 0} External Infra)`, "ok") : ""}</div>
      ${varBar}
    </div>
    <p class="small soft" style="margin:4px 0 8px">${esc(omni.disclosure || "")}</p>
    ${pTbl}
    ${road.length ? `<details style="margin-top:8px"><summary class="small muted"><b>External Infra Engines Roadmap (${road.length} engines pending live RPC/contract feeds)</b></summary>
      <div style="margin-top:6px">${tbl([
        { h: "Engine / Sleeve", f: (r) => `<b class="mono">${esc(r.sleeve_id)}</b>` },
        { h: "Pillar", f: (r) => esc(r.pillar || "") },
        { h: "Live Prerequisite", f: (r) => `<span class="small soft">${esc(r.live_prerequisite || "")}</span>` },
      ], road)}</div></details>` : ""}
  </div>`;
}

function unifiedEnginesStripHtml() {
  const ck = D("/api/cockpit"), gm = ck && ck.grand_main_stack;
  const ues = (gm && gm.unified_engines_status) || {};
  const list = Array.isArray(ues.engines) ? ues.engines : [];
  const activeCnt = isNum(ues.active_count) ? ues.active_count : list.filter((e) => e && e.active).length;
  const totalCnt = isNum(ues.total_count) ? ues.total_count : list.length;
  const tickAllBtn = !VIEWER
    ? act("job.run", { target: "grand_main_shadow_tick", _title: "Tick All Paper Engines", _desc: "Runs a safe paper-only forward tick across the unified Grand Main shadow engines (zero real orders).", _level: "safe" }, "Tick All Engines (Paper)", "ghost small")
    : "";
  const pillsHtml = list.length
    ? list.map((eng) => {
        const dotCls = eng.tone === "ok" ? "ok" : (eng.tone === "warn" ? "warn" : (eng.tone === "info" ? "ok" : ""));
        const tonePill = eng.tone === "ok" ? "ok" : (eng.tone === "info" ? "info" : (eng.tone === "warn" ? "warn" : ""));
        return `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 11px;border-radius:10px;border:1px solid var(--line);background:var(--raise);min-width:0" data-engine-id="${esc(eng.id)}" title="${esc(eng.provenance_tier + (eng.detail ? " · " + eng.detail : ""))}">
          <div style="display:flex;align-items:center;gap:7px;min-width:0">
            <span class="dot ${dotCls}" aria-hidden="true"></span>
            <div style="min-width:0">
              <div style="font-size:12.5px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(eng.label)}</div>
              <div class="small muted" style="font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(eng.headline || eng.status)}</div>
            </div>
          </div>
          ${pill(eng.status || "UNKNOWN", tonePill)}
        </div>`;
      }).join("")
    : `<div class="small muted">Engine heartbeats will appear once <code>/api/cockpit</code> finishes reading on-disk state.</div>`;
  return `<section class="card full" data-v20-engines-strip="1" aria-label="Unified Multi-Engine Execution Strip">
    <h2 style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px">
      <span>Unified Multi-Engine Execution Strip <span class="small muted" style="font-weight:400">(${totalCnt ? `${activeCnt}/${totalCnt}` : "–"} ready/active · zero unauthorized live orders)</span></span>
      <span class="aside" style="display:flex;align-items:center;gap:8px">${pill("PAPER / TESTNET / OFFLINE MODELS", "info")} ${tickAllBtn}</span>
    </h2>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:8px;margin-top:8px">${pillsHtml}</div>
  </section>`;
}

function frontierHomeHeroHtml() {
  const ck = D("/api/cockpit"), gm = ck && ck.grand_main_stack;
  const ft = (gm && gm.forward_tick) || {}, vs = (gm && gm.verified_study) || {}, hy = (gm && gm.sleeve_hygiene) || {};
  const fpb = (gm && gm.forward_paper_book) || {}, vf = (gm && gm.venue_freshness) || {};
  const ts = (gm && gm.total_system_12pillar_suite) || {}, fl = (gm && gm.flashloan_mev_suite) || {};
  const hasGm = !!(gm && (gm.summary_present || gm.forward_active));
  const scen = activeHeroScenario(gm);
  const mode = UI.heroMode || "real_pc";

  const tickBtn = (!VIEWER && gm && gm.enabled)
    ? act("job.run", { target: "grand_main_shadow_tick", _title: "Run Live Paper Shadow Tick", _desc: "Runs one realistic paper-only forward tick of the Flagship Multi-Venue Super-Stack (zero real orders).", _level: "safe" }, "Tick Paper Now", "ghost small")
    : "";
  const densBtn = !VIEWER
    ? `<button class="ghost small" data-density-toggle="1" title="Switch between calm Simple view and full Quant Pro depth">${UI.density === "pro" ? "Quant Pro ✓ · Switch to Simple" : "Simple · Switch to Quant Pro"}</button>`
    : "";
  const prevBtn = (ROLE === "owner" && !IS_PREVIEW)
    ? `<button class="ghost small owner-only-ui" data-enter-preview="1" title="Preview the exact read-only showcase external investors see (server-enforced viewer RBAC)">Preview Investor View</button>`
    : (IS_PREVIEW ? `<button class="ghost small" data-exit-preview="1">Exit Investor Preview</button>` : "");
  const docBtns = VIEWER
    ? `<a class="button ghost small" href="/tearsheet.html" target="_blank" rel="noopener noreferrer">Tear Sheet (PDF) ↗</a> <a class="button ghost small" href="/reports/ddq.html" target="_blank" rel="noopener noreferrer">AIMA DDQ (PDF) ↗</a>`
    : "";
  const sseMode = (UI.streamLive && UI.streamLive.mode) || "connecting";
  const sseChip = `<span class="pill ${sseMode === "push" || sseMode === "poll" ? "ok" : ""}" id="fv-sse-badge"><span class="fv-live-dot"></span> ${esc(sseMode === "push" ? "Live stream" : sseMode === "poll" ? "Live poll" : "Syncing")}</span>`;
  const modePill = mode === "total_12pillar"
    ? pill("OFFLINE CALIBRATED MODEL · DRY-RUN PLAN ONLY · ZERO LIVE ORDERS", "warn")
    : mode === "omnibus_82"
      ? pill("OFFLINE FULL-SYSTEM INFRA MODEL · ZERO LIVE ORDERS", "warn")
      : (hasGm
        ? (gm.forward_active
          ? pill(isNum(ft.ledger_entries) && ft.ledger_entries > 0 ? `Paper Mode · Live Market Data (Tick #${ft.ledger_entries})` : "Paper Mode · Live Market Data", "ok")
          : pill("Paper Mode · Simulated Study (Real-PC Data)", "info"))
        : pill("Paper Shadow · Not Initialized", "warn"));
  const proProv = hasGm ? `<span class="pro-only">${pill("PAPER_SHADOW_ONLY · 0 Real Orders", "info")} ${ft.ledger_valid === true ? pill(`Ledger VALID${isNum(ft.ledger_entries) ? " (" + ft.ledger_entries + ")" : ""}`, "ok") : pill("Ledger unverified", "warn")}</span>` : "";
  const switcherHtml = heroModeSwitcherHtml(gm);

  // Allow switching into Mode 3 (12-Pillar Total-System + Flashloans & MEV) even if grand_main_summary.json isn't on disk yet
  if (!hasGm && mode !== "total_12pillar") {
    return `<section class="card full fv-hero" data-frontier-home="1">
      <div class="fv-hero-bar"><div class="fv-hero-pills">${modePill} ${sseChip}</div><div class="fv-hero-actions">${densBtn} ${prevBtn} ${docBtns}</div></div>
      ${switcherHtml}
      <h2>APEX Flagship Portfolio · Realistic Paper Track</h2>
      <p class="small soft">No on-disk paper shadow record found yet (fail-closed; never fabricated).${VIEWER ? "" : " Enable <code>state/paper/grand_main_stack/ENABLED</code> and run a paper tick to start tracking, or switch to Mode 3 above to inspect the deterministic 12-Pillar Total-System &amp; Flashloan Safety Verifier."}</p>
    </section>`;
  }

  const navStr = scen.endingNavUsd;
  const navNum = (navStr !== null && navStr !== undefined && navStr !== "") ? Number(navStr) : NaN;
  const navDisp = Number.isFinite(navNum) ? (HIDE ? "$••••" : `$${navNum.toLocaleString("en-US", { maximumFractionDigits: 0 })}`) : DASH;
  const cagrDisp = isNum(scen.cagrPct) ? `${scen.cagrPct >= 0 ? "+" : ""}${scen.cagrPct.toFixed(2)}%` : DASH;
  const srDisp = isNum(scen.sharpe) ? `${scen.sharpe.toFixed(2)} SR` : DASH;
  const ddDisp = isNum(scen.maxDdPct) ? `-${Math.abs(scen.maxDdPct).toFixed(2)}%` : DASH;
  const regDisp = ft.regime || DASH;

  // Live $200k Incremental Forward Paper Book badge + Venue Freshness pill (Mode 1)
  let fpbBadge = "";
  if (mode === "real_pc" && fpb.available) {
    const pNavNum = Number(fpb.nav_usd);
    const pPnlNum = Number(fpb.cumulative_pnl_usd);
    const pNavTxt = Number.isFinite(pNavNum) ? (HIDE ? "$••••" : `$${pNavNum.toLocaleString("en-US", { maximumFractionDigits: 0 })}`) : DASH;
    const pPnlTxt = Number.isFinite(pPnlNum) ? `${pPnlNum >= 0 ? "+" : "-"}$${Math.abs(pPnlNum).toLocaleString("en-US", { maximumFractionDigits: 0 })}` : "";
    const pRetTxt = isNum(fpb.return_pct) ? ` (${fpb.return_pct >= 0 ? "+" : ""}${fpb.return_pct.toFixed(2)}%)` : "";
    fpbBadge = `<span class="pill ok" data-v20-paper-book="1">Live Paper Book <b data-live="gm_paper_nav">${esc(pNavTxt)}</b>${pPnlTxt ? ` · <span data-live="gm_paper_pnl">${esc(pPnlTxt + pRetTxt)}</span>` : ""}</span>`;
  }
  const vfBadge = (mode === "real_pc" && vf.available)
    ? pill(`Feeds ${vf.fresh_count}/${vf.total_count} fresh`, vf.all_fresh ? "ok" : "warn")
    : "";
  const realPcToggle = mode === "real_pc"
    ? `<div class="ax-sub-toggle" role="group" aria-label="Real-PC Margin View">
        <button type="button" data-realpc-view="separate" class="${UI.realPcView === "separate" ? "on" : ""}" aria-pressed="${UI.realPcView === "separate"}">Separate Margin (${isNum(vs.cagr_pct) ? "+" + vs.cagr_pct.toFixed(1) + "%" : "All Venues"})</button>
        <button type="button" data-realpc-view="hl_only" class="${UI.realPcView === "hl_only" ? "on" : ""}" aria-pressed="${UI.realPcView === "hl_only"}">Pure HL-Only (${isNum(vs.hl_only_cagr_pct) ? "+" + vs.hl_only_cagr_pct.toFixed(1) + "%" : "Hyperliquid"})</button>
      </div>`
    : "";

  const activeCore = (isNum(hy.active_diamonds) ? hy.active_diamonds : 0) + (isNum(hy.active_diversifiers) ? hy.active_diversifiers : 0);
  const subParts = [];
  if (mode === "total_12pillar") {
    const p = scen.profileObj || {};
    subParts.push(`Profile ${p.profile || UI.totalProfile} · 12 orthogonal pillars${isNum(ts.crises_survived) && isNum(ts.crises_total) ? ` · ${ts.crises_survived}/${ts.crises_total} crises survived (model)` : ""}`);
    if (p.yr1_nav_usd && p.yr2_nav_usd && p.yr3_projected_nav_usd) {
      subParts.push(`$200k → $${(Number(p.yr1_nav_usd) / 1e3).toFixed(1)}k Yr1 → $${(Number(p.yr2_nav_usd) / 1e6).toFixed(2)}M Yr2 → $${(Number(p.yr3_projected_nav_usd) / 1e6).toFixed(2)}M Yr3`);
    }
  } else if (mode === "omnibus_82") {
    const omni = (gm && gm.full_system_omnibus) || {};
    subParts.push(`${isNum(omni.total_sleeves) ? omni.total_sleeves : "–"} sleeves (${isNum(omni.real_pc_sleeves_count) ? omni.real_pc_sleeves_count : "–"} Real-PC + ${isNum(omni.external_infra_sleeves_count) ? omni.external_infra_sleeves_count : "–"} external infra) · ENB ${isNum(scen.enb) ? scen.enb.toFixed(2) : "–"}`);
    subParts.push("Strictly OFFLINE_FULL_SYSTEM_INFRA_MODEL · zero live orders");
  } else {
    if (isNum(hy.total_sleeves)) subParts.push(`6 independent alpha pods · ${activeCore} active engines`);
    subParts.push("pre-execution netted on one account");
    if (ft.exact_conservation === true) subParts.push("$0.00 accounting residual");
  }
  const subLine = subParts.length ? subParts.join(" · ") : "Multi-venue realistic paper portfolio with no-mid-fill execution costs";

  const eyebrow = mode === "total_12pillar"
    ? "Mode 3 · 12-Pillar Total-System Orchestrator + 6-Vector Flashloans & Atomic MEV (Offline Calibrated Model)"
    : mode === "omnibus_82"
      ? "Mode 2 · 82-Engine Full-System Omnibus (Real-PC + 16 External Infra Models)"
      : (VIEWER ? "APEX Institutional Showcase · Realistic Paper Track Record" : "APEX Flagship Super-Stack · Realistic Paper Portfolio");

  const flSv = (fl && fl.safety_verifier) || {};
  const flGates = isNum(flSv.gates_passed) && isNum(flSv.gates_total) ? `${flSv.gates_passed}/${flSv.gates_total}` : "";   // only when the verifier reported both
  const omniTotal = gm.full_system_omnibus && gm.full_system_omnibus.total_sleeves, omniInfra = gm.full_system_omnibus && gm.full_system_omnibus.external_infra_sleeves_count;
  const fourthKpi = mode === "total_12pillar"
    ? kpi("Flashloans & Safety", isNum(fl.vectors_count) ? `${fl.vectors_count} vectors` : DASH, `${flGates ? `${flGates} safety gates` : "safety gates not reported"} · DRY_RUN_PLAN_ONLY`)
    : mode === "omnibus_82"
      ? kpi("Diversification (ENB)", isNum(scen.enb) ? `ENB ${scen.enb.toFixed(2)}` : DASH, `${isNum(omniTotal) ? omniTotal : "–"} total sleeves · ${isNum(omniInfra) ? omniInfra : "–"} infra models`)
      : kpi("Active Now", `${(gm.live_target_sleeves || []).length} sleeves`, `${isNum(ft.all_exchanges_gross) ? num(ft.all_exchanges_gross, 2) + "x gross" : DASH} · ${esc(regDisp)}`);

  let modeBody = "";
  if (mode === "total_12pillar") {
    modeBody = `
      <div id="fv-home-radar" class="fv-panel-host"></div>
      <div id="fv-home-total12" class="fv-panel-host pro-only"></div>
      <div id="fv-home-flashloan" class="fv-panel-host pro-only"></div>
      <div id="fv-home-allocator" class="fv-panel-host pro-only"></div>`;
  } else if (mode === "omnibus_82") {
    modeBody = `
      <div id="fv-home-frontier" class="fv-panel-host"></div>
      <div class="pro-only">${omnibusDetailHtml(gm)}</div>
      <div id="fv-home-allocator" class="fv-panel-host pro-only"></div>`;
  } else {
    modeBody = `
      <div class="ax-motion-stage"><canvas id="fv-home-motion" style="display:block;width:100%;height:220px" width="960" height="220" aria-label="APEX Capital in Motion multi-stack signal netting topology"></canvas></div>
      <div id="fv-home-stacks" class="fv-panel-host"></div>
      <div class="ax-section pro-only">
        <div class="ax-section-head">
          <span class="ax-section-title">REALISTIC PAPER EQUITY CURVE</span>
          ${realPcToggle}
        </div>
        <div class="fv-canvas-wrap"><canvas id="fv-home-equity" class="fv-canvas" width="920" height="210" aria-label="Flagship realistic paper equity curve"></canvas></div>
      </div>`;
  }

  const imsNet = (gm && gm.independent_multi_stack && gm.independent_multi_stack.same_account_netting) || {};
  const liveScan = (gm && gm.live_edge_scanner) || {};
  const modeStatusTxt = mode === "total_12pillar"
    ? "OFFLINE CALIBRATED MODEL · DRY-RUN PLAN ONLY"
    : mode === "omnibus_82"
      ? "OFFLINE FULL-SYSTEM MODEL · BENCHMARK FRONTIER"
      : (gm.forward_active ? `PAPER SHADOW · BAR ${ft.latest_bar_date || "—"}` : "SIMULATED STUDY (PAPER) · ZERO LIVE ORDERS");
  const fourthVal = mode === "total_12pillar"
    ? `${liveScan.available && isNum(liveScan.total_live_signals) ? liveScan.total_live_signals + " live" : isNum(fl.vectors_count) ? fl.vectors_count + " vec" : "—"}`
    : mode === "omnibus_82"
      ? `${isNum(scen.enb) ? "ENB " + scen.enb.toFixed(1) : "—"}`
      : (isNum(imsNet.netting_compression_pct) ? `-${imsNet.netting_compression_pct.toFixed(1)}%` : `${(gm.live_target_sleeves || []).length}`);
  const fourthLbl = mode === "total_12pillar" ? "Live Signals / Safety" : mode === "omnibus_82" ? "Effective Bets (ENB)" : "Same-Account Netting";
  const fourthSub = mode === "total_12pillar"
    ? (flGates ? `${flGates} adversarial gates pass` : "safety gates not reported")
    : mode === "omnibus_82"
      ? (isNum(omniTotal) ? `${omniTotal} sleeves modeled` : "sleeve count not reported")
      : `${isNum(imsNet.gross_leverage_unnetted) ? imsNet.gross_leverage_unnetted.toFixed(2) + "x -> " + imsNet.net_leverage_market.toFixed(2) + "x net" : esc(regDisp)}`;

  return `<section class="ax-stage" data-frontier-home="1" data-active-hero-mode="${esc(mode)}">
    <div class="ax-meta-bar pro-only">
      <div class="ax-meta-left">
        <span><span class="ax-dot-inline ${sseMode === "push" || sseMode === "poll" ? "ok" : "ember"}"></span>${esc(modeStatusTxt)}</span>
        ${fpbBadge ? `<span>${fpbBadge}</span>` : ""}
        ${vf.available ? `<span>FEEDS ${vf.fresh_count}/${vf.total_count}</span>` : ""}
      </div>
      <div class="ax-meta-actions">${tickBtn} ${prevBtn} ${docBtns}</div>
    </div>
    <div class="ax-hero-top">
      <div>
        <div class="ember-eyebrow">SYSTEMATIC TRADING</div>
        <div class="ax-title">CAPITAL IN MOTION</div>
        <div class="ax-sub">${esc(subLine)}</div>
      </div>
      ${switcherHtml}
    </div>
    <div class="ax-kpi-strip" aria-label="Flagship summary metrics">
      <div class="ax-kpi">
        <span class="ax-kpi-lbl">${mode === "total_12pillar" ? "Modeled CAGR" : "Portfolio NAV"}</span>
        <span class="ax-kpi-val accent" data-live="gm_nav">${mode === "total_12pillar" ? esc(cagrDisp) : navDisp}</span>
        <span class="ax-kpi-note">${esc(scen.modeLabel)}</span>
      </div>
      <div class="ax-kpi">
        <span class="ax-kpi-lbl">Annual Return</span>
        <span class="ax-kpi-val">${esc(cagrDisp)}</span>
        <span class="ax-kpi-note">${mode === "real_pc" && isNum(vs.days) ? `${vs.days}d simulated study on real-PC data` : esc(scen.provenanceLabel)}</span>
      </div>
      <div class="ax-kpi">
        <span class="ax-kpi-lbl">Sharpe / Worst DD</span>
        <span class="ax-kpi-val">${esc(isNum(scen.sharpe) ? scen.sharpe.toFixed(2) : "—")} <span style="font-size:15px;color:#8e96a4">/ ${esc(ddDisp)}</span></span>
        <span class="ax-kpi-note">${isNum(vs.oos_sharpe) && mode === "real_pc" ? `4-Fold OOS SR ${vs.oos_sharpe.toFixed(2)} · <=80% cap` : "independent <=80% margin cap"}</span>
      </div>
      <div class="ax-kpi">
        <span class="ax-kpi-lbl">${esc(fourthLbl)}</span>
        <span class="ax-kpi-val">${esc(fourthVal)}</span>
        <span class="ax-kpi-note">${esc(fourthSub)}</span>
      </div>
    </div>
    ${modeBody}
  </section>`;
}

// ---------------------------------------------------------------- Home: how is the fund
PAGES.home = {
  needs(R) {
    const n = [["/api/overview"], ["/api/desk"], ["/api/runners"], ["/api/mainnet"], ["/api/apex2"], ["/api/cockpit"], ["/api/venues/connectivity"]];
    if (growthNeeded()) n.push(["/api/attention"]);
    if (!VIEWER) n.push(["/api/audit", { n: 40 }]);
    const tn = tnName();
    if (UI.money === "testnet" && tn) n.push(["/api/runner", { name: `${tn}/testnet` }]);
    if (UI.money === "paper" && paperSel()) n.push(["/api/runner", { name: paperSel() }]);
    return n;
  },
  render(R) {
    if (R && R.tab === "cockpit") return pageExplainerHtml("home") + cockpitHtml();
    if (R && R.tab === "accounts") return pageExplainerHtml("home") + accountsHtml();
    if (R && R.tab === "neural") {
      return pageExplainerHtml("neural") + (homeUpgradeDeckHtml({ isNeuralRoute: true }) || `<section class="card full" data-v21-13-home-command="1"><h2>APEX Neural Command · v26.10.1</h2><div class="small muted">Loading institutional intelligence workbench…</div></section>`) + wave51ReadinessHtml();
    }
    const A = acc();
    let acctSnap;
    if (!A.ok) acctSnap = accNote(A);
    else {
      const Rk = riskOf(A), sinceTxt = A.since ? `Since ${day(A.since)}${A.money === "paper" ? " (first pass)" : " reset"}` : "Since the count began";
      const s = src(A.src, A.at, A.cached);
      acctSnap = `<section class="ax-acct-bar" aria-label="Active account summary">
        <div class="ax-section-head"><span class="ax-section-title">${esc(moneyWord())} Account</span><span class="aside">${s}</span></div>
        <section class="kpis" aria-label="Headline numbers">
          ${kpi(tip("Net asset value", "What the account is worth now: cash plus open positions at today's prices."), A.equity === null || A.equity === undefined ? DASH : eqv(A.equity), esc(A.equityErr || moneyWord()), s, "nav")}
          ${kpi(esc(sinceTxt), isNum(A.pnl) ? susd(A.pnl) : DASH, A.pnlErr ? `<span class="warn-t">${esc(A.pnlErr)}</span>` : isNum(A.day) ? `Last 24 h <span data-live="pnl_24h">${susd(A.day)}</span>` : "", s, "pnl_reset")}
          ${kpi(tip("Drawdown · limit", "How far the account is below its highest point, against the drop at which it stops itself."), isNum(Rk.dd) ? `<span data-live="drawdown">${upct(Rk.dd)}</span> <span class="of">/ ${isNum(Rk.ddLimit) ? upct(Rk.ddLimit, 0) : "?"}</span>` : DASH,
            `${gauge("", Rk.dd, Rk.ddLimit, (v) => upct(v), { barOnly: true })}${Rk.ruleWhy ? `<span>limit ${rule(Rk.ruleWhy)}</span>` : ""}${UI.money === "live" && !Rk.armed ? "Not armed: nothing trades" : ""}`, s)}
          ${kpi(tip("Exposure", "Gross: everything held, long plus short, as a multiple of the account. Net: long minus short."), isNum(Rk.gx) ? `${num(Rk.gx, 2)}x` : DASH,
            Rk.gross !== undefined ? `<span class="num">L <span data-live="long">${kusd(Rk.long)}</span> · S <span data-live="short">${kusd(Rk.short)}</span> · net <span data-live="net">${kusd(Rk.net)}</span> · gross <span data-live="gross">${kusd(Rk.gross)}</span></span>` : "positions not read", src(A.openSrc || A.src, A.openAt || A.at, A.cached))}
        </section>
      </section>`;
    }
    const briefBlock = briefCardHtml(true);
    const needList = needs();
    const venuesBar = `<section class="ax-venues-strip" aria-label="Connected venues">
      <span class="mono small muted">VENUES</span>
      <div class="ember-bracket-row">
        ${venueChipsHtml()}
      </div>
      <a class="mono small" href="#/treasury/venues" style="color:var(--acid)">4-Layer Hub &rsaquo;</a>
    </section>`;
    const alertBlock = needList.length
      ? `<section class="card full" aria-labelledby="needs"><h2 id="needs">What needs you <span class="aside">${pill(needList.length + " open", "warn")}</span></h2>${needsHtml()}</section>`
      : "";
    // Wave 39-C executive lenses: the deck shows the lens picked (Full Stack until one is), the ribbon says what the page answers.
    const upgradeDeck = homeUpgradeDeckHtml({ homeLens: UI.fosHomeLens });
    const lensBar = homeLensHtml(R && R.tab ? R : { sec: "home", tab: VIEWER ? "overview" : "launch" });
    const homeExplainer = pageExplainerHtml("home");
    // Wave 55: the Home hero stage (split hero, equity card, quick actions, bento deck) is drawn above every page by atelierStageHtml().
    if (!VIEWER && R && R.tab === "launch") {
      return homeExplainer + lensBar + upgradeDeck + `<div id="fv-home-launch-hub" class="fv-panel-host" data-v29-launch-hub="1"></div>`;
    }
    return homeExplainer
      + acctSnap
      + lensBar
      + upgradeDeck
      + frontierHomeHeroHtml()
      + `<div class="pro-only">${venuesBar}</div>`
      + alertBlock
      + `<details class="pro-only" style="padding:12px 16px;border:1px solid rgba(255,255,255,.075);border-radius:12px;background:#0c0e13"><summary class="small muted" style="cursor:pointer"><b>Quant Pro &amp; Diagnostics</b> &nbsp;&middot;&nbsp; Engine Heartbeats, Capital Simulator, Sleeve Pruning, Venues &amp; Legacy Archive</summary>
          <div style="margin-top:14px;display:flex;flex-direction:column;gap:14px">
            <div class="row">${unifiedEnginesStripHtml()}</div>
            <div class="row wow-two-col"><div id="fv-home-allocator" class="fv-panel-host"></div><div id="fv-home-funnel" class="fv-panel-host"></div></div>
            <div id="fv-home-proof" class="fv-panel-host"></div>
            <section class="card full" aria-labelledby="venues-h"><h2 id="venues-h">Venues</h2>${venuesHtml()}</section>
            ${briefBlock ? `<div class="row">${briefBlock}</div>` : ""}
            <div class="row"><section class="card wide" aria-labelledby="books-h">${booksHtml()}</section>
            <section class="card" aria-labelledby="ev-h"><h2 id="ev-h">What happened</h2>${eventsHtml()}</section></div>
            <div class="row">${sectionsHtml()}</div>
          </div></details>`;
  },
};
function venueChipsHtml() {                              // one chip per venue the connectivity check reports, its dot from that check's tone
  const vc = D("/api/venues/connectivity"), rows = vc && Array.isArray(vc.venues) ? vc.venues : null;
  if (!rows) return '<span class="small muted">Venue status not loaded yet</span>';
  if (!rows.length) return '<span class="small muted">No venues reported</span>';
  const dot = (t) => (t === "ok" ? "ok" : t === "warn" || t === "bad" ? "warn" : "");
  return rows.filter((v) => v && typeof v === "object").map((v) => `<span class="ember-bracket-chip" title="${esc(v.headline_status || "")}"><span class="ax-dot-inline ${dot(v.status_tone)}"></span>${esc(v.short_label || v.label || v.id || "")}</span>`).join("");
}
function needs() {
  const out = [], o = D("/api/overview"), dk = D("/api/desk"), mn = D("/api/mainnet");
  if (mn && mn.flatten) out.push({ text: "[Mainnet] FLATTEN is active on real-money account", go: "#/risk", where: "Risk" });
  if (mn && mn.halt) out.push({ text: mn.global_halt && !VIEWER ? `[Mainnet] ${MN_GLOBAL_HALT_NOTE}` : "[Mainnet] HALT is active on real-money account", go: "#/risk", where: "Risk" });
  if (o) {
    for (const b of (o.health && o.health.bad) || []) out.push({ text: b, go: "#/system/status", where: "System", health: true });
    for (const f of o.flags || []) {
      const lensTag = (f.runner === "testnet" || String(f.runner).endsWith("/testnet")) ? "Testnet" : "Paper";
      out.push({ text: `[${lensTag}] ${f.flag} is in force on ${runnerLabel(f.runner)}`, go: "#/risk", where: "Risk" });
    }
    for (const n of o.notices || []) out.push({ text: n.text, go: "#/strategies/stacks", where: "Strategies › Stacks and shares" });
    if (o.testnet && o.testnet.refused) out.push({ text: "[Testnet] The testnet copy is holding after a refusal: read the reason before clearing it", go: "#/trade/testnet", where: "Trade › Testnet account" });
  }
  if (!VIEWER) {
    const rd = dk && dk.mainnet_readiness;
    if (rd && rd.need_you) out.push({ text: `[Mainnet] ${rd.need_you} go-live step${rd.need_you === 1 ? "" : "s"} need you (${rd.green} of ${rd.total} green)`, go: "#/treasury/golive", where: "Treasury › Go live" });
    const props = mn && mn.allocation && mn.allocation.proposals;
    if (props && Object.keys(props).length) out.push({ text: `[Mainnet] ${Object.keys(props).length} share increase(s) wait for your approval`, go: "#/treasury/golive", where: "Treasury › Go live" });
  }
  const A = acc();
  if (A.ok && A.a && A.a.reset_warning) out.push({ text: A.a.reset_warning, go: "#/trade", where: "Trade" });
  return out;
}
function needsHtml() {
  const n = needs(), om = M("/api/overview");
  if (!om.at && !om.cached) return failNote("/api/overview", null, "the status");
  return n.length ? n.map((x) => (x.health ? attentionItem(x.text) : `<a class="need" href="${x.go}"><span class="txt">${esc(x.text)}</span><span class="go">${x.where} ›</span></a>`)).join("") + src("Status check, flags and notices", om.at, om.cached)
    : `<div class="muted">Nothing waits for you.</div>${src("Status check, flags and notices", om.at, om.cached)}`;
}
function venuesHtml() {
  const dk = D("/api/desk"), mn = D("/api/mainnet"), a2 = D("/api/apex2"), rr = runnerRows(), vc = D("/api/venues/connectivity");
  const L = dk ? (dk.live || {}) : {};
  if (vc && typeof window !== "undefined" && window.ApexVenueHub && typeof window.ApexVenueHub.renderCompactVenueGrid === "function") {
    const deskState = dk ? { mainnet_armed: !!dk.mainnet_armed, live: { ok: L.ok, error: L.error } } : {};
    return window.ApexVenueHub.renderCompactVenueGrid(vc, deskState) + src("4-Layer Venue Connectivity & Desk", M("/api/venues/connectivity").at || M("/api/desk").at, M("/api/venues/connectivity").cached);
  }
  const tiles = [];
  if (dk) {
    const e = dk.engine || {};
    tiles.push(`<div class="venue"><b>Hyperliquid testnet</b>${L.ok ? pill(`Trading · ${dk.testnet_runner || "?"}`, "ok") : pill("Not read", "bad")}<span class="small muted">${e.status ? `Last pass ${esc(e.status)} ${ago(tms(e.at))}` : esc(L.error || "")}</span></div>`);
    const rd = dk.mainnet_readiness;
    tiles.push(`<div class="venue"><b>Hyperliquid mainnet</b>${dk.mainnet_armed ? pill("Armed: real money", "bad") : pill(`Not armed${!VIEWER && mn && mn.config && isNum(mn.config.cap_usd) ? " · " + usd(mn.config.cap_usd) + " cap" : ""}`, "warn")}<span class="small muted">${rd ? `${rd.green} of ${rd.total} go-live checks green` : ""}</span></div>`);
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
  for (const a of (((!VIEWER && D("/api/audit", { n: 40 })) || {}).audit || []).filter((x) => !String(x.action).startsWith("app.")).slice(0, 8)) ev.push({ t: tms(a.t), x: `Control: ${a.action}${a.params && a.params.target ? " " + a.params.target : ""} ${a.ok ? "done" : "not done"}`, warn: !a.ok });
  ev.sort((a, b) => (b.t || 0) - (a.t || 0));
  if (!ev.length) return `<div class="muted small">No passes or controls on record yet for this money.</div>`;
  return `<div class="events">${ev.slice(0, 8).map((e) => `<div class="ev"><span class="t ${e.warn ? "warn-t" : ""}">${isNum(e.t) ? new Date(e.t).toLocaleString("en-GB", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }) : "–"}</span><span class="x">${esc(e.x)}</span></div>`).join("")}</div>
    <span class="src">Runner journal${VIEWER ? "" : " and the control log"} · newest first</span>`;
}

// ---------------------------------------------------------------- Trade: what do we hold
PAGES.trade = {
  needs(R) {
    const n = [["/api/desk"], ["/api/runners"], ["/api/overview"], ["/api/apex2"]], t = R && R.tab;
    if (t === "performance") { n.push(["/api/strategies"], ["/api/papers"], ["/api/cockpit"]); if (UI.money === "paper" && paperSel()) n.push(["/api/runner", { name: paperSel() }]); }
    if (t === "closed" && UI.money === "testnet") n.push(["/api/testnet/markets"]);
    if (t === "testnet") { n.push(["/api/testnet"], ["/api/testnet/markets"]); if (UI.tnLive) n.push(["/api/testnet/live"]); }
    return n;
  },
  render(R) {
    const t = R && R.tab;
    const exp = pageExplainerHtml("trading");
    if (t === "performance") return exp + performanceHtml();
    if (t === "closed") return exp + closedHtml();
    if (t === "testnet") return exp + testnetHtml();
    if (t === "models") return exp + modelsHtml();
    const A = acc();
    if (!A.ok) return exp + accNote(A);
    const dk = D("/api/desk") || {}, e = expo(A.open, A.equity), s = src(A.openSrc || A.src, A.openAt || A.at, A.cached);
    const eng = UI.money === "testnet" ? dk.engine || {} : null;
    const kp = `<section class="kpis">
      ${kpi("Positions", e ? e.n : DASH, esc(A.venue), s)}
      ${kpi(tip("Long", "Value of everything held that gains when prices rise"), e ? kusd(e.long) : DASH, "", s, "long")}
      ${kpi(tip("Short", "Value of everything held that gains when prices fall"), e ? kusd(e.short) : DASH, e ? `net <span data-live="net">${kusd(e.net)}</span>` : "", s, "short")}
      ${eng ? lastPassKpi(eng)
        : kpi("Open P&L", isNum(A.a && A.a.upnl) ? susd(A.a.upnl) : e ? susd((A.open || []).reduce((x, p) => x + (p.upnl || 0), 0)) : DASH, "unrealised, at current prices", s, "upnl_total")}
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
    cols[4].key = "mark"; cols[5].key = "value"; cols[6].key = "upnl"; cols[8].key = "liq";      // the cells live.js moves at the live mid
    const pos = `<section class="card wide"><h2>Open positions <span class="aside">${s}</span></h2>${A.open === null ? '<div class="err">The open positions could not be read just now.</div>' : tbl(cols, (A.open || []).slice().sort((a, b) => Math.abs(b.value || 0) - Math.abs(a.value || 0)), { empty: "No open positions.", row: (p) => `data-coin="${esc(p.coin)}"` })}
      ${stopNote(ST, showStops)}</section>`;
    const at = UI.money === "testnet" ? attributionHtml(dk) : `<section class="card"><h2>Closed positions</h2>${tbl([
      { h: "Coin", f: (c) => `<b>${esc(c.coin)}</b>` }, { h: "Side", f: (c) => sidePill(c.side) }, { h: "Closed", f: (c) => when(c.closed) }, { h: "P&L", n: 1, f: (c) => susd(c.pnl) }], (A.closed || []).slice(-12).reverse(), { empty: "No closed positions yet." })}${s}</section>`;
    const fills = `<section class="card wide"><h2>Recent fills <span class="aside">${s}</span></h2>${tbl([
      { h: "Time", f: (f) => when(f.t) }, { h: "Coin", f: (f) => `<a href="#/coin/${encodeURIComponent(f.coin)}">${esc(f.coin)}</a>` }, { h: "Side", f: (f) => sidePill(f.side) },
      { h: "Size", n: 1, f: (f) => qty(f.qty) }, { h: "Price", n: 1, f: (f) => px(f.px) }, { h: "Value", n: 1, f: (f) => kusd(f.usd) },
      { h: "Realised", n: 1, tip: "Profit or loss this fill closed", f: (f) => susd(f.pnl) }, { h: "Fee", n: 1, f: (f) => (isNum(f.fee) ? usd(f.fee, 2) : DASH) }], (A.fills || []).slice(0, 15 * (UI.desk.more.feed || 1)), { empty: "No fills since the reset." })}
      ${moreBtn("feed", Math.min(15 * (UI.desk.more.feed || 1), (A.fills || []).length), (A.fills || []).length)}</section>`;
    const ex = A.a && A.a.execution;
    const exec = ex ? `<section class="card"><h2>How orders filled since the reset</h2>
      ${line("Fills", num(ex.fills, 0))}${line("Traded value", kusd(ex.notional))}${line(tip("Fees", "Exchange fee as basis points of traded value (1 bp = 0.01%)"), isNum(ex.fee_bp) ? num(ex.fee_bp, 2) + " bp" : DASH)}
      ${line(tip("Taker share", "Share of fills that crossed the spread instead of resting on the book"), upct(ex.taker_share, 0))}${line("Average fill", kusd(ex.avg_fill_usd))}
      ${dk.slippage && UI.money === "testnet" ? line(tip("Slippage vs mid", "Distance of fills from the mid price when the order was sent, from the copy's journals"), isNum(dk.slippage.mean_bp) ? `${num(dk.slippage.mean_bp, 2)} bp mean · ${dk.slippage.n} orders` : DASH) : ""}
      ${s}<span class="small muted">No order panel: APEX trades by its own rules; this app never sends orders.</span></section>` : "";
    return exp + kp + `<div class="row">${pos}<div class="pro-only" style="display:contents">${at}</div></div><div class="row pro-only">${fills}${exec}</div>`;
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
  needs(R) {
    if (UI.edition === "terminal") return R && R.tab === "options" ? [["/api/overview"], ["/api/options"]] : [["/api/overview"]];
    const n = [["/api/desk"], ["/api/overview"], ["/api/strategies"], ["/api/shocks"], ["/api/apex2"]]; if (UI.money === "testnet") n.push(["/api/testnet/markets"]); if (R && R.tab === "options") n.push(["/api/options"]); return n;
  },
  render(R) {
    if (UI.edition === "terminal" && R.tab !== "options") return licensedMarketsHtml(R);
    if (UI.edition === "terminal") return pageGuideHtml(R) + optionsSurfaceHtml();       // mounted with { licensed, viewer } and no hedge plan
    if (R.tab === "arb") return arbMatrixHtml();
    if (R.tab === "memes") return `<div class="card"><h2>Meme book</h2>${nc("meme scanner and burner wallet", "Turns on when a Solana wallet and a token data feed are set up and the meme book is registered. Until then nothing is scanned, bought or shown here.")}
      <h2>Safety filters every buy will need</h2><div class="muted small">Mint and freeze authority revoked, pool liquidity locked, holder concentration under your limit, a test sell, a liquidity floor, no bundled launch wallets. These are the plan; no filter runs yet.</div></div>`;
    if (R.tab === "options") return optionsSurfaceHtml();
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
      { h: "Why", f: (r) => esc(r.why || "") }], (tm.rows || []).slice().sort((x, y) => Math.abs(y.gap_bp || 0) - Math.abs(x.gap_bp || 0)).slice(0, 12))}${tm.stale ? `<span class="small warn-t">${esc(tm.stale_error || "a saved read")}</span>` : ""}${src("Hyperliquid testnet and mainnet public books", tms(tm.at))}</section>`
      : UI.money === "testnet" ? `<section class="card wide"><h2>Testnet against mainnet prices</h2>${tm ? `<div class="muted small">${esc(tm.error || "")}</div>` : failNote("/api/testnet/markets", null, "the testnet markets")}</section>` : "";
    return `<div class="row">${btc}${mine}</div><div class="row">${movers}${gaps}</div>
      <div class="row"><section class="card full"><h2>${tip("Shock feed, last 48 hours", "When someone who knows more, or must act, moves in one place, the move travels through everything linked to it. Each shock is recorded once; every book reads it.")}</h2>${shocksHtml()}
      <span class="small muted">Movers across the whole Hyperliquid mainnet market are at the top of this page, from the live stream (/api/stream).</span></section></div>`;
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
const STAGES = [["all", "All active"], ["idea", "Ideas"], ["registered", "Registered"], ["paper", "Paper"], ["testnet", "Core stack"], ["live", "Live"], ["retired", "Retired"]];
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
  needs(R) {
    const n = [["/api/overview"], ["/api/strategies"], ["/api/apex2"], ["/api/mainnet"], ["/api/papers"]].concat(R.tab === "research" || R.tab === "pipeline" ? [["/api/research"], ["/api/ideas"]] : []).concat(R.tab === "research" ? [["/api/controls"]] : []);
    if (!R.tab || R.tab === "stacks") n.push(["/api/cockpit"]);
    if (R.tab === "arsenal") n.push(["/api/arsenal"]);
    if (R.tab === "predictions") n.push(["/api/predictions"]);
    if (R.tab === "studio") n.push(["/api/sim-studio"]);
    if (R.tab === "runners") { const nm = (R.rest || [])[0]; n.push(["/api/runners"], ["/api/overview"]); if (nm) n.push(["/api/runner", { name: nm }]); }
    if (R.tab === "forward") n.push(["/api/health"], ["/api/overview"]);
    if (R.tab === "papers") n.push(["/api/estate"]);
    if (R.tab === "statarb") n.push(["/api/statarb"]);
    if (R.tab === "fund") { const pk = (R.rest || [])[0]; n.push(["/api/book", { name: pk === "fund" || pk === "crypto_book" ? pk : UI.bookTab }]); }
    if (R.tab === "forward" && growthNeeded()) n.push(["/api/attention"]);
    if (UI.edition === "terminal") return [["/api/overview"]];              // licensed: market snapshots only, no registry, ideas or jobs
    return n;
  },
  render(R) {
    if (UI.edition === "terminal") return licensedPageHtml(R, "research");   // Wave 39-C IP firewall: read-only market intelligence only
    const exp = pageExplainerHtml("strategies");
    if (!R.tab || R.tab === "stacks") return exp + stacksHtml();
    if (R.tab === "arsenal") return exp + arsenalHtml();
    if (R.tab === "predictions") return exp + predictionsHtml();
    if (R.tab === "studio") return exp + simStudioHtml();
    if (R.tab === "research") return exp + researchHtml();
    if (R.tab === "runners") return exp + runnersHtml(R);
    if (R.tab === "forward") return exp + forwardHtml();
    if (R.tab === "papers") return exp + papersHtml();
    if (R.tab === "statarb") return exp + statarbHtml();
    if (R.tab === "fund") return exp + fundHtml(R);
    if (R.tab === "copy") return exp + `<div class="row"><section class="card wide"><h2>Copy trading sources</h2>${nc("wallet, vault and lead-trader following", "No copy source is read through the API yet. Hyperliquid wallets and vaults, exchange lead traders, PAMM/MT5 signals and Solana wallets turn on one at a time, each after its own registration.")}</section>
      <section class="card"><h2>Vetting before a dollar</h2><div class="small soft">No martingale or adding into losses; a record that includes a bad month; our size and delay still profit; beats random traders on paper; stops when the copy drifts. These are the rules a source must pass; none is being followed today.</div></section></div>`;
    const P = pipeline(), a2 = D("/api/apex2"), sm = M("/api/strategies");
    if (!P) return exp + `<div class="card">${failNote("/api/strategies", null, "the strategies")}</div>`;
    const active = (r) => r.stage !== "retired" && r.stage !== "idea";          // an idea is not a strategy yet: it shows under Ideas only
    const count = (st) => (st === "all" ? P.rows.filter(active).length : P.rows.filter((r) => r.stage === st).length);
    const shown = UI.stage === "all" ? P.rows.filter(active) : P.rows.filter((r) => r.stage === UI.stage);
    const I = D("/api/ideas"), im = M("/api/ideas");
    const lanes = `<div class="lanes">${STAGES.slice(1).map(([k, t]) => { const rs = P.rows.filter((r) => r.stage === k);
      return `<button class="lane ${UI.stage === k ? "on" : ""}" data-stage="${k}" aria-pressed="${UI.stage === k}"><span class="lane-h"><b>${t}</b>${pill(String(rs.length), STAGE_PILL[k])}</span>${rs.slice(0, 3).map((r) => `<span class="lane-i"><b>${esc(r.name)}</b><span>${r.forward && isNum(r.forward.return) ? pct(r.forward.return) : esc(r.kind)}</span></span>`).join("") || `<span class="lane-i muted">${k === "idea" ? (I ? (I.missing ? "the idea mill has not run" : "no idea queued") : "reading the idea mill…") : k === "live" ? (P.armed ? "nothing live" : "mainnet not armed") : "none"}</span>`}</span></button>`; }).join("")}</div>`;
    const kp = `<section class="kpis">
      ${kpi("Core stack parts", count("testnet"), P.tnStack ? `parts of ${esc(P.tnStack.name)}` : "", src("Strategy records", sm.at, sm.cached))}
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
      { h: "Curve", tip: "Its own paper record since it started, where one is scored", f: (r) => spark(paperCurve(r.name)) },
    ], shown, { empty: "Nothing at this stage.", click: (r) => `data-strategy="${esc(r.name)}"` });
    const stacks = `<section class="card full"><h2>Combined books (stacks)</h2>${tbl([
      { h: "Stack", f: (s) => `<b>${esc(s.name)}</b> ${s.testnet ? pill("testnet copies it", "ok") : ""}` }, { h: "Started", f: (s) => (s.started ? day(s.started) : DASH) },
      { h: "Return", n: 1, f: (s) => pct(s.return) }, { h: "Last 24 h", n: 1, f: (s) => pct(s.last_24h) }, { h: "Parts", n: 1, f: (s) => `${s.fully_tested}/${s.n} passed` }], D("/api/strategies").stacks || [])}
      ${a2 && a2.runners ? `<span class="small muted">Runners: ${esc((a2.runners.stack || []).join(", "))}</span>` : ""}${src("Strategy records and paper runners", sm.at, sm.cached)}</section>`;
    return exp + kp + lanes + chips + `<div class="row"><section class="card full"><h2>Pipeline: idea to live <span class="aside">${src("Strategy records, registry and mainnet config", sm.at, sm.cached)}</span></h2>${ideaNote}${table}<span class="small muted">Tap a row for its record. Short paper records are a direction, not proof.</span></section></div><div class="row">${stacks}</div>`;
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
  needs: (rt) => rt?.tab === "liquidation" ? (!VIEWER && window.ApexLiquidation ? [[window.ApexLiquidation.path]] : []) :
    [["/api/desk"], ["/api/overview"], ["/api/runners"], ["/api/mainnet"], ["/api/apex2"], ["/api/kill_status"]]
    .concat(UI.money === "testnet" ? [["/api/liquidity"]] : [])
    .concat(rt && rt.tab === "warroom" ? [["/api/war-room"], ["/api/ddq"]] : [])
    .concat(rt && rt.tab === "desks" ? deskFeedNeeds() : []),
  render(rt) {
    if (rt?.tab === "liquidation") return !VIEWER && window.ApexLiquidation ? window.ApexLiquidation.shell() : "";
    const exp = pageExplainerHtml("risk");
    if (rt && rt.tab === "warroom") return exp + warRoomHtml();
    if (rt && rt.tab === "desks") return exp + desksHtml();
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
        ${UI.money === "live" && !VIEWER && isNum(mnc.cap_usd) ? `<span class="small muted">Sized on at most ${usd(mnc.cap_usd)} (hard cap ${usd((D("/api/mainnet") || {}).hard_cap)}).</span>` : ""}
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
    const cg = (a2 && a2.clone_groups) || {};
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
    const stopAll = VIEWER && !IS_PREVIEW ? '<div class="muted small">View-only link: no controls.</div>' : h ? `<div class="toolbar">${h.fleet ? (h.own ? "" : act(h.action, { value: true }, "Also HALT this loop", "halt")) : act(h.action, h.params, h.on ? "Lift HALT" : h.action === "mainnet.halt" ? "HALT: reductions only" : "HALT: no orders", `halt ${h.on ? "on" : ""}`)}${act(h.fl.action, h.fl.params, h.fl.on ? "Lift FLATTEN" : "FLATTEN: close everything", h.fl.on ? "danger on" : "danger solid")}</div>
      <span class="small muted">For ${esc(UI.money === "live" ? "the mainnet copy" : runnerLabel(h.name || ""))}. Each asks you first; Flatten asks you to type a phrase. ${h.unknown ? pill(h.err ? "Status unavailable (" + h.err + ") · one-way HALT stays ready" : "Status unverified · one-way HALT stays ready", "bad") : ""} ${UI.haltUnconfirmed && UI.haltUnconfirmed.action === h.action ? pill("Last HALT UNCONFIRMED · retry available", "bad") : ""} ${h.on ? pill("HALT is on", "warn") : ""} ${h.fl.on ? pill("FLATTEN is on", "bad") : ""}</span>${h.fleet ? mnGlobalHaltNote({ global_halt: true }) : ""}`
      : `<div class="muted small">Reading which runner this money trades…</div>`;
    const activeFlags = (o.flags || []).filter((f) => UI.money === "testnet" || !/testnet/i.test(String((f && f.runner) || "")));
    const flags = activeFlags.length ? `<div class="small">In force now: ${activeFlags.map((f) => pill(`${f.flag} · ${runnerLabel(f.runner)}`, "warn")).join(" ")}</div>` : "";
    const killPanel = killStatusHtml();
    const evPanel = evidenceSizingHtml(a2, a2m);
    const swPanel = omsSwitchesHtml(a2, a2m);
    const mnBanner = D("/api/mainnet") || {};
    const wrBanner = `<div class="row"><section class="card full wr-risk-banner">
      <div class="wr-risk-banner-inner">
        <div>
          <div class="wr-eyebrow">TACTICAL COMMAND CENTER · READ-ONLY FORENSICS</div>
          <b>Executive War Room &amp; 10-Gate Launch Mission Control</b>
          <span class="small soft">Inspect 8-component PnL attribution, live liquidation clusters, 3-model AI council consensus, and all 10 go-live readiness gates.</span>
        </div>
        <div class="wr-risk-banner-actions">
          ${(([t, armed]) => pill(t, armed ? "bad" : mnBanner.config ? "ok" : ""))(mainnetTag(D("/api/mainnet")))}
          <a class="lh-btn-primary" href="#/risk/warroom">Open War Room &rsaquo;</a>
        </div>
      </div>
    </section></div>`;
    const opsHud = opsSentinelHudHtml(o, M("/api/overview"));
    const svc = !VIEWER ? D("/api/services") : null;
    const iwSrc = (svc && svc.intel_workbench) ? { ...o, intel_workbench: svc.intel_workbench } : o;
    const iwPanel = intelWorkbenchHtml(iwSrc, M("/api/overview"));
    return `${exp}${wrBanner}<div class="row"><section class="card full"><h2>Emergency circuit breakers</h2>${stopAll}${flags}${killPanel}</section></div>
      ${opsHud}
      ${iwPanel}
      <div class="row">${limits}<section class="card"><h2>${tip("Liquidation distance", "How far prices must move before the exchange would close a position")}</h2>${liq}</section></div>
      <div class="row"><section class="card"><h2>Protection when the machine is off</h2>${prot.join("")}</section><section class="card"><h2>Correlation &amp; clone guard</h2>${clones}</section></div>
      <div class="row pro-only"><section class="card full"><h2>${tip("Evidence-to-size governor", "Empirical Bayes + DSR shrinkage mapping dev, holdout and forward records into supported capital (read-only)")}</h2>${evPanel}</section></div>
      <div class="row pro-only"><section class="card full"><h2>Audit safety switches (read-only)</h2>${swPanel}</section></div><div class="pro-only">${deskRiskHtml()}</div>`;
  },
};

function fmtBytesCompact(bytes) {
  if (!isNum(bytes) || bytes < 0) return "–";
  if (bytes >= 1024 * 1024 * 1024) return (bytes / (1024 * 1024 * 1024)).toFixed(2) + " GiB";
  if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + " MiB";
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + " KiB";
  return Math.round(bytes) + " B";
}

function fmtBp(v, d = 1) {
  if (!isNum(v)) return "–";
  const sign = v > 0 ? "+" : v < 0 ? "−" : "";
  return `${sign}${Math.abs(v).toFixed(d)} bp`;
}

function fmtSignedPct(v, d = 1) {
  if (!isNum(v)) return "–";
  const sign = v > 0 ? "+" : v < 0 ? "−" : "";
  return `${sign}${Math.abs(v).toFixed(d)}%`;
}

function opsSentinelHudHtml(srcObj, metaObj) {
  const data = srcObj && typeof srcObj === "object" ? srcObj : {};
  const meta = metaObj && typeof metaObj === "object" ? metaObj : {};
  const sen = data.ops_sentinel && typeof data.ops_sentinel === "object" ? data.ops_sentinel : null;
  const md = data.margin_defense && typeof data.margin_defense === "object" ? data.margin_defense : null;
  const dl = data.data_lake && typeof data.data_lake === "object" ? data.data_lake : null;
  const sp = data.telemetry_spine && typeof data.telemetry_spine === "object" ? data.telemetry_spine : null;
  if (!sen && !md && !dl && !sp && meta.body === undefined && !meta.err) {
    return `<div class="row"><section class="card full ops-hud-card" data-ops-sentinel-hud="1">
      <h2>Ops Sentinel &amp; Margin Defense <span class="aside">${pill("LOADING")}</span></h2>
      <div class="small muted">Reading ops_sentinel, carry_exec margin defense, catalog_manifest, and telemetry_spine telemetry…</div>
    </section></div>`;
  }

  // 1. Ops Sentinel tile
  const senStatus = sen ? String(sen.status || "MISSING").toUpperCase() : "MISSING";
  const senTone = senStatus === "OK" ? "ok" : senStatus === "WARN" ? "warn" : senStatus === "CRIT" ? "bad" : "";
  const senChecks = sen && Array.isArray(sen.checks) ? sen.checks : [];
  const senAlerts = sen && Array.isArray(sen.alerts) ? sen.alerts : [];
  const senErrors = sen && Array.isArray(sen.errors) ? sen.errors : [];
  const checkLabels = { agent_expiry: "Agent", funding_cap: "Funding", hip3_oracle: "HIP-3", ledger_freshness: "Ledger", recon: "Recon" };
  const checkChips = senChecks.length
    ? `<div class="ops-hud-chips">${senChecks.map((c) => {
        const st = String((c && c.status) || "OK").toUpperCase();
        const k = st === "OK" ? "ok" : st === "WARN" ? "warn" : "bad";
        const lbl = checkLabels[c.check] || String(c.check || "check");
        const cnt = isNum(c.count) && c.count > 0 ? ` (${c.count})` : "";
        return `<span class="ops-hud-chip ${k}"><span class="dot ${k}"></span>${esc(lbl)}${esc(cnt)}</span>`;
      }).join("")}</div>`
    : "";
  const alertRows = senAlerts.slice(0, 4).map((a) => {
    const sev = String((a && a.severity) || "WARN").toUpperCase();
    const k = sev === "CRIT" ? "bad" : sev === "WARN" ? "warn" : "ok";
    return `<div class="ops-hud-item">${pill(sev, k)} <span class="mono small">${esc(a.check || "")}</span> <span class="small soft">${esc(a.subject ? a.subject + ": " : "")}${esc(a.message || "")}</span></div>`;
  }).join("");
  const errRows = senErrors.slice(0, 2).map((e) => `<div class="ops-hud-item">${pill("ERR", "warn")} <span class="small soft">${esc(e)}</span></div>`).join("");
  const senAt = sen && isNum(sen.checked_at_ms) ? ago(tms(sen.checked_at_ms)) : (sen && isNum(sen.age_s) ? esc(Math.round(sen.age_s) + " s ago") : "not recorded");
  const senBody = sen && sen.available
    ? `<div class="ops-hud-meta"><span class="num">${esc(String(sen.alert_count || 0))} alert${(sen.alert_count || 0) === 1 ? "" : "s"}</span> · <span class="num">${esc(String(sen.crit_count || 0))} crit</span> · <span class="num">${esc(String(sen.warn_count || 0))} warn</span>${sen.error_count ? ` · <span class="warn-t num">${esc(String(sen.error_count))} err</span>` : ""} · ${senAt}</div>
       ${checkChips}
       ${alertRows || errRows ? `<div class="ops-hud-list">${alertRows}${errRows}</div>` : '<div class="small muted">All 5 deterministic checks clear (read-only, zero keys).</div>'}`
    : `<div class="small muted">${sen && senErrors.length ? esc(senErrors[0]) : "No snapshot on disk yet. Run scripts/run_ops_sentinel.py to write state/ops_sentinel.json."}</div>`;

  // 2. Margin Defense tile (4-state GREEN / AMBER / RED / BLACK)
  const defState = md ? String(md.state || "UNAVAILABLE").toUpperCase() : "UNAVAILABLE";
  const defTone = defState === "GREEN" ? "ok" : defState === "AMBER" ? "warn" : (defState === "RED" || defState === "BLACK") ? "bad" : "";
  const defLadder = ["GREEN", "AMBER", "RED", "BLACK"].map((lvl) => {
    const active = defState === lvl;
    const cls = lvl === "GREEN" ? "ok" : lvl === "AMBER" ? "warn" : lvl === "BLACK" ? "black" : "bad";
    return `<span class="ops-hud-step ${cls}${active ? " is-active" : ""}">${esc(lvl)}</span>`;
  }).join("");
  const defExs = md && Array.isArray(md.executors) ? md.executors : [];
  const defSigma = md && isNum(md.d_sigma) ? `${num(md.d_sigma, 2)}σ` : "–";
  const exRows = defExs.slice(0, 4).map((ex) => {
    const st = String((ex && ex.state) || "UNKNOWN").toUpperCase();
    const k = st === "GREEN" ? "ok" : st === "AMBER" ? "warn" : (st === "RED" || st === "BLACK") ? "bad" : "";
    const fl = ex.flags || {};
    const flBadge = fl.flatten ? ` ${pill("FLATTEN", "bad")}` : fl.halt ? ` ${pill("HALT", "warn")}` : fl.reduce_only ? ` ${pill("REDUCE", "warn")}` : "";
    const sigTxt = isNum(ex.d_sigma) ? `${num(ex.d_sigma, 2)}σ` : "–";
    return `<div class="ops-hud-ex"><span class="mono small">${esc(ex.env || ex.name || "exec")}</span><span class="ops-hud-ex-r">${pill(st, k)} <span class="num small soft">${esc(sigTxt)}</span> <span class="small muted">${esc(String(ex.pairs_open || 0))}/${esc(String(ex.pairs_total || 0))} pairs</span>${flBadge}</span></div>`;
  }).join("");
  const defBody = md && md.available
    ? `<div class="ops-hud-ladder" aria-label="4-state margin defense ladder">${defLadder}</div>
       <div class="ops-hud-meta">Worst distance <b class="num">${esc(defSigma)}</b>${md.coin ? ` on <b>${esc(md.coin)}</b>` : ""} · <span class="num">${esc(String(md.executor_count || defExs.length))}</span> executor${(md.executor_count || defExs.length) === 1 ? "" : "s"}</div>
       ${md.reason ? `<div class="small ${defTone === "bad" ? "err" : "warn-t"}">${esc(md.reason)}</div>` : ""}
       ${exRows ? `<div class="ops-hud-list">${exRows}</div>` : ""}`
    : `<div class="ops-hud-ladder" aria-label="4-state margin defense ladder">${defLadder}</div>
       <div class="small muted">No carry_exec status.json on disk (standby / paper).</div>`;

  // 3. DuckDB Data Lake Catalog tile
  const dlAvail = !!(dl && dl.available);
  const dlPillText = dlAvail ? `${dl.dataset_count || 0} DS · ${dl.total_files || 0} FILES` : "UNINDEXED";
  const dlPillTone = dlAvail ? ((dl.views_skipped_count || 0) > 0 ? "warn" : "info") : "";
  const dlFormats = dl && dl.formats && typeof dl.formats === "object" ? Object.entries(dl.formats) : [];
  const dlDatasets = dl && Array.isArray(dl.datasets) ? dl.datasets : [];
  const dlBody = dlAvail
    ? `<div class="ops-hud-meta"><b class="num">${esc(fmtBytesCompact(dl.total_bytes))}</b> · <span class="num">${esc(String(dl.views_created_count || 0))}</span> views${dl.views_skipped_count ? ` · <span class="warn-t num">${esc(String(dl.views_skipped_count))} skipped</span>` : ""} · <span class="num">${esc(String(dl.hashed_datasets || 0))}/${esc(String(dl.dataset_count || 0))}</span> SHA-256</div>
       ${dlFormats.length ? `<div class="ops-hud-chips">${dlFormats.map(([k, v]) => `<span class="ops-hud-chip info">${esc(k)}: <b class="num">${esc(String(v))}</b></span>`).join("")}</div>` : ""}
       ${dlDatasets.length ? `<div class="ops-hud-list">${dlDatasets.slice(0, 3).map((ds) => `<div class="ops-hud-ex"><span class="mono small">${esc(ds.name || "dataset")}</span><span class="ops-hud-ex-r"><span class="small muted">${esc(ds.fmt || "")}</span> <span class="num small">${esc(String(ds.file_count || 0))}f</span> <span class="num small soft">${esc(fmtBytesCompact(ds.total_bytes))}</span>${ds.hashed && ds.sha12 ? ` <span class="mono small muted" title="SHA-256 prefix">${esc(ds.sha12)}</span>` : ""}</span></div>`).join("")}</div>` : ""}`
    : `<div class="small muted">${dl && dl.error ? esc(dl.error) : "No state/catalog_manifest.json yet. Build with python -m apex.data_catalog --manifest state/catalog_manifest.json."}</div>`;

  // 4. Multi-Venue Funding & HIP-3 Spreads tile (telemetry_spine.json)
  const spAvail = !!(sp && sp.available);
  const spStatus = sp ? String(sp.status || "MISSING").toUpperCase() : "MISSING";
  const spTone = spStatus === "OK" ? "ok" : spStatus === "WARN" ? "warn" : spStatus === "CRIT" ? "bad" : "";
  const spGenMs = sp && isNum(sp.generated_ms) && sp.generated_ms > 0 && sp.generated_ms < 8.64e15 ? tms(sp.generated_ms) : null;
  const spAt = spGenMs !== null ? ago(spGenMs) : (sp && isNum(sp.age_s) ? esc(Math.round(sp.age_s) + " s ago") : "not recorded");
  const spBasisVal = sp && isNum(sp.usdc_usdt_basis_bp) ? sp.usdc_usdt_basis_bp : null;
  const spMidVal = sp && isNum(sp.usdc_usdt_mid) ? sp.usdc_usdt_mid : null;
  const spBasisTxt = spBasisVal !== null ? fmtBp(spBasisVal, 1) : "–";
  const spBasisTone = spBasisVal === null ? "" : Math.abs(spBasisVal) >= 25 ? "bad" : Math.abs(spBasisVal) >= 15 ? "warn" : "info";
  const spCapPins = sp && isNum(sp.cap_pin_count) ? sp.cap_pin_count : 0;
  const spHip3Count = sp && isNum(sp.hip3_market_count) ? sp.hip3_market_count : 0;
  const spDeadDexes = sp && Array.isArray(sp.dead_dexes) ? sp.dead_dexes.filter(Boolean) : [];
  const spErrors = sp && Array.isArray(sp.errors) ? sp.errors.filter(Boolean) : [];
  const spErrCount = sp && isNum(sp.error_count) ? sp.error_count : spErrors.length;
  const tf = sp && sp.top_funding && typeof sp.top_funding === "object" ? sp.top_funding : null;
  const th = sp && sp.top_hip3 && typeof sp.top_hip3 === "object" ? sp.top_hip3 : null;
  const tb = sp && sp.top_basis && typeof sp.top_basis === "object" ? sp.top_basis : null;

  let tfRow = `<div class="ops-hud-ex"><span class="small muted">Top Funding</span><span class="small muted">none</span></div>`;
  if (tf && tf.coin) {
    const pinBadge = tf.hl_cap_pin ? ` ${pill("CAP PIN", "warn")}` : "";
    let right = `<span class="small muted">–</span>`;
    if (tf.cex_venue && isNum(tf.spread_bp_h)) {
      const spCls = Math.abs(tf.spread_bp_h) >= 10 ? "warn-t" : "soft";
      const annTxt = isNum(tf.spread_ann_pct) ? ` <span class="num small muted">(${esc(fmtSignedPct(tf.spread_ann_pct, 0))} ann)</span>` : "";
      right = `<span class="num small ${spCls}">${esc(fmtBp(tf.spread_bp_h, 2))}/h</span> <span class="small muted">vs ${esc(tf.cex_venue)}</span>${annTxt}`;
    } else if (isNum(tf.hl_bp_h)) {
      right = `<span class="num small warn-t">HL ${esc(fmtBp(tf.hl_bp_h, 2))}/h</span>`;
    }
    tfRow = `<div class="ops-hud-ex"><span class="ops-hud-ex-l"><span class="small muted">Top Funding</span> <span class="mono small"><b>${esc(tf.coin)}</b></span>${pinBadge}</span><span class="ops-hud-ex-r">${right}</span></div>`;
  }

  let thRow = `<div class="ops-hud-ex"><span class="small muted">Top HIP-3</span><span class="small muted">none ≥ $500k OI</span></div>`;
  if (th && th.coin && isNum(th.dislocation_bp)) {
    const absD = Math.abs(th.dislocation_bp);
    const dCls = absD >= 150 ? "down" : absD >= 50 ? "warn-t" : "soft";
    const oiTxt = isNum(th.oi_usd) ? ` <span class="num small muted">${kusd(th.oi_usd)} OI</span>` : "";
    const dexTxt = th.dex ? ` <span class="small muted">${esc(th.dex)}</span>` : "";
    thRow = `<div class="ops-hud-ex"><span class="ops-hud-ex-l"><span class="small muted">Top HIP-3</span> <span class="mono small"><b>${esc(th.coin)}</b></span>${dexTxt}</span><span class="ops-hud-ex-r"><span class="num small ${dCls}">${esc(fmtBp(th.dislocation_bp, 1))}</span>${oiTxt}</span></div>`;
  }

  const tbRow = tb && tb.coin && isNum(tb.adjusted_bp)
    ? `<div class="ops-hud-ex"><span class="ops-hud-ex-l"><span class="small muted">Basis-Adj Px</span> <span class="mono small">${esc(tb.coin)}</span></span><span class="ops-hud-ex-r"><span class="num small soft">${esc(fmtBp(tb.adjusted_bp, 1))}</span>${isNum(tb.raw_bp) ? ` <span class="small muted">(raw ${esc(fmtBp(tb.raw_bp, 1))})</span>` : ""}</span></div>`
    : "";
  const spErrRow = spErrors.length
    ? `<div class="ops-hud-item">${pill("ERR", "warn")} <span class="small soft">${esc(spErrors[0])}</span></div>`
    : "";
  const spChips = [
    `<span class="ops-hud-chip ${spBasisTone}">USDC/USDT <b class="num">${esc(spBasisTxt)}</b></span>`,
    `<span class="ops-hud-chip ${spCapPins > 0 ? "warn" : "ok"}">Cap Pins: <b class="num">${esc(String(spCapPins))}</b></span>`,
    spDeadDexes.length ? `<span class="ops-hud-chip">Dead DEX: ${esc(spDeadDexes.join(", "))}</span>` : "",
    spErrCount > 0 ? `<span class="ops-hud-chip warn">Feed Err: <b class="num">${esc(String(spErrCount))}</b></span>` : "",
  ].filter(Boolean).join("");
  const spBody = spAvail
    ? `<div class="ops-hud-meta">USDC/USDT <b class="num">${esc(spBasisTxt)}</b>${spMidVal !== null ? ` (<span class="num">${esc(spMidVal.toFixed(4))}</span>)` : ""} · <span class="num">${esc(String(spHip3Count))}</span> HIP-3 · ${spAt}${sp.stale ? ` ${pill("STALE", "warn")}` : ""}${sp.hashed && sp.sha12 ? ` · <span class="mono small muted" title="Snapshot SHA-256 prefix">${esc(sp.sha12)}</span>` : ""}</div>
       <div class="ops-hud-chips">${spChips}</div>
       <div class="ops-hud-list">${tfRow}${thRow}${tbRow}${spErrRow}</div>`
    : `<div class="small muted">${sp && sp.error ? esc(sp.error) : "No state/telemetry_spine.json yet. Run python -m apex.telemetry_spine --out state/telemetry_spine.json."}</div>`;

  const aside = `${pill("SENTINEL " + senStatus, senTone)}${pill("DEFENSE " + defState, defTone)}${pill("LAKE " + dlPillText, dlPillTone)}${pill("SPINE " + spStatus, spTone)}`;
  const stampCandidates = [
    sen && isNum(sen.checked_at_ms) ? tms(sen.checked_at_ms) : null,
    spGenMs,
  ].filter(isNum);
  const stampAt = stampCandidates.length ? Math.max(...stampCandidates) : meta.at;
  return `<div class="row"><section class="card full ops-hud-card" data-ops-sentinel-hud="1">
    <h2>Ops Sentinel &amp; Margin Defense <span class="aside">${aside}</span></h2>
    <div class="ops-hud-grid">
      <div class="ops-hud-tile">
        <div class="ops-hud-head"><span class="lbl">Ops Sentinel</span>${pill(senStatus, senTone)}</div>
        ${senBody}
      </div>
      <div class="ops-hud-tile${defState === "BLACK" ? " ops-hud-tile-black" : ""}">
        <div class="ops-hud-head"><span class="lbl">Carry Margin Defense</span>${pill(defState, defTone)}</div>
        ${defBody}
      </div>
      <div class="ops-hud-tile">
        <div class="ops-hud-head"><span class="lbl">Data Lake Catalog</span>${pill(dlPillText, dlPillTone)}</div>
        ${dlBody}
      </div>
      <div class="ops-hud-tile" data-telemetry-spine-tile="1">
        <div class="ops-hud-head"><span class="lbl">Multi-Venue Funding &amp; HIP-3 Spreads</span>${pill(spStatus, spTone)}</div>
        ${spBody}
      </div>
    </div>
    ${src("Read-only telemetry · ops_sentinel · carry_exec · catalog_manifest · telemetry_spine", stampAt, meta.cached)}
  </section></div>`;
}

function validDeskLayout(layoutId) {
  const id = String(layoutId || "ALL").trim().toUpperCase();
  const valid = (typeof window !== "undefined" && window.ApexIntelWorkbench && window.ApexIntelWorkbench.DESK_LAYOUT_ORDER) || ["ALL", "TRADING", "RISK_WAR", "ARB_OEV", "QUANT_ADMIN", "OPTIONS_MM", "TREASURY_CREDIT"];
  return valid.includes(id) ? id : "ALL";
}

function setDeskLayout(layoutId) {
  const next = validDeskLayout(layoutId);
  UI.deskLayout = next;
  store.set("deskLayout", next);
  return next;
}

function ensureCardVisibleInLayout(cardKey) {
  if (!cardKey) return false;
  const wb = typeof window !== "undefined" ? window.ApexIntelWorkbench : null;
  // A jump to a quarantined stress-fixture card shows the simulated cards again (for this visit), so the jump always lands.
  let changed = false;
  if (UI.hideSimulated && wb && typeof wb.classifyCardAlertState === "function") {
    const iw = (strategyOrganizerSrcObj() || {}).intel_workbench || {};
    try { if (iw[cardKey] && wb.classifyCardAlertState(iw[cardKey]).state === "simulated") { UI.hideSimulated = false; changed = true; } } catch (_) { }
  }
  const def = wb && wb.DESK_LAYOUTS ? wb.DESK_LAYOUTS[validDeskLayout(UI.deskLayout)] : null;
  if (def && Array.isArray(def.cards) && !def.cards.includes(cardKey)) {
    setDeskLayout("ALL");
    return true;
  }
  return changed;
}

function intelWorkbenchHtml(srcObj, metaObj) {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderWorkbenchHtml !== "function") return "";
  const ksLive = D("/api/kill_status");
  const merged = srcObj && typeof srcObj === "object"
    ? { ...srcObj, kill_status: ksLive || srcObj.kill_status }
    : (ksLive ? { kill_status: ksLive } : {});
  return window.ApexIntelWorkbench.renderWorkbenchHtml(merged, {
    meta: metaObj,
    themeId: UI.themeId || "apex-ember",
    edition: UI.edition,
    filter: UI.intelFilter || "ALL",
    deskLayout: validDeskLayout(UI.deskLayout),
    zcTab: UI.zcTab || "all",
    mdTab: UI.mdTab || "all",
    ltTab: UI.ltTab || "all",
    mvTier: UI.mvTier || "ALL",
    isViewer: VIEWER,
    hideBalance: HIDE,
    hideSimulated: UI.hideSimulated,
    openDrawers: openDrawerKeys().length ? openDrawerKeys() : undefined,
  });
}

function homeUpgradeDeckHtml(extraOpts) {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderHomeUpgradeDeckHtml !== "function") return "";
  const o = D("/api/overview") || {};
  const svc = !VIEWER ? D("/api/services") : null;
  const srcObj = (svc && svc.intel_workbench) ? { ...o, intel_workbench: svc.intel_workbench } : o;
  const mn = D("/api/mainnet") || {};
  const dk = D("/api/desk") || {};
  const a2 = D("/api/apex2") || {};
  const mainnetArmed = Object.prototype.hasOwnProperty.call(mn, "armed")
    ? Boolean(mn.armed)
    : Boolean(dk && dk.mainnet_armed);
  const sw = a2 && a2.oms_switches && typeof a2.oms_switches === "object" ? a2.oms_switches : null;
  const omsEnabledCount = sw && isNum(sw.on_count) ? sw.on_count : null;
  const omsTotalCount = sw && isNum(sw.total_count) ? sw.total_count : null;
  const pl = UI.perfLedger || { search: "", category: "ALL", provenance: "ALL" };
  const so = UI.stratOrg || { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
  // The Neural Command route always draws the full deck; Launch and Research draw the lens picked (Wave 39-E lenses, Wave 39-C shell).
  const neural = Boolean(extraOpts && extraOpts.isNeuralRoute);
  const lens = neural ? "all" : (extraOpts && extraOpts.homeLens) || "all";
  // Wave 40-E first impression: Launch and Research fold the heavy secondary tables (ledger, organizer, resurrection, pillars) into
  // drawers even on Full Stack; every landmark stays visible, and an opened drawer stays open across refreshes (openDrawers).
  const open = openDrawerKeys();
  return window.ApexIntelWorkbench.renderHomeUpgradeDeckHtml(srcObj, {
    homeLens: lens,
    compact: neural ? lens !== "all" : true,
    openDrawers: open.length ? open : undefined,
    stratSearch: so.search,
    stratStatus: so.status,
    stratDesk: so.desk,
    stratVenue: so.venue,
    hideSimulated: UI.hideSimulated,
    mainnetArmed,
    ltTab: UI.ltTab || (lens === "desks" ? "couplings" : "all"),
    hideBalance: HIDE,
    viewer: VIEWER,
    omsEnabledCount,
    omsTotalCount,
    isNeuralRoute: Boolean(extraOpts && extraOpts.isNeuralRoute),
    mvTier: UI.mvTier || "ALL",
    perfSearch: pl.search,
    perfCategory: pl.category,
    perfProvenance: pl.provenance,
    edition: UI.edition,
    frontierEngines: frontierEnginesForEdition(),
  });
}

function wave51ReadinessHtml() {
  if (isLicensed() || UI.edition === "terminal") return "";
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderWave51ReadinessSummaryHtml !== "function") return "";
  const o = D("/api/overview") || {};
  return window.ApexIntelWorkbench.renderWave51ReadinessSummaryHtml(o, { edition: UI.edition });
}

function atelierOpts() {
  const mn = D("/api/mainnet"), mm = M("/api/mainnet"), dk = D("/api/desk") || {};
  const mainnetStatusKnown = Boolean(mn && typeof mn === "object" && Object.prototype.hasOwnProperty.call(mn, "armed"));
  const mainnetArmed = mainnetStatusKnown ? Boolean(mn.armed) : Boolean(dk && dk.mainnet_armed);
  return { viewer: VIEWER, edition: UI.edition, editionLock: EDITION_LOCK, mainnetArmed, mainnetStatusKnown, mainnetStatusErr: mm && mm.err ? String(mm.err) : "" };
}

// Wave 55: what each stage shows of the money being watched, read from the same answers the page itself reads (never a new request).
// Account figures respect Hide balance; a missing reading stays missing (the stage draws an empty ring or a dash, never a made-up value).
function atelierLive(key) {
  const out = {};
  if (key === "home" || key === "trading" || key === "risk") {
    const A = acc(), Rk = riskOf(A);
    const lens = UI.money === "live" ? "Live mainnet" : UI.money === "paper" ? `Paper${A.name ? " · " + A.name : ""}` : moneyWord();
    if (key === "home") {
      out.equity = { ok: !!A.ok, hide: HIDE, label: UI.money === "live" ? "Live mainnet value" : "Paper book value", src: A.ok ? lens : "",
        badge: UI.money === "live" ? "Live mainnet" : UI.money === "paper" ? "Paper" : moneyWord(),
        equity: isNum(A.equity) ? A.equity : null, pnl: isNum(A.pnl) ? A.pnl : null, day: isNum(A.day) ? A.day : null,
        since: A.since ? `Since ${day(A.since)}` : "Since the count began", curve: Array.isArray(A.curve) ? A.curve : [],
        status: A.loading ? "Reading the account…" : A.notConnected ? "Not connected · add the public address on Go-Live" : (A.error ? "The account could not be read yet" : "Not connected yet"),
        connectHref: !A.ok && !VIEWER && UI.money === "live" ? "#/treasury/golive" : "", connectLabel: "Connect the live account" };
    }
    if (key === "trading") out.trading = { positions: Array.isArray(A.open) ? A.open.length : null, gross: isNum(Rk.gx) ? Rk.gx : null, lens };
    if (key === "risk") {
      const mn = D("/api/mainnet"), mm = M("/api/mainnet");
      const h = haltTarget();
      const statusKnown = UI.money === "live"
        ? Boolean(mn && typeof mn === "object" && (Object.prototype.hasOwnProperty.call(mn, "halt") || Object.prototype.hasOwnProperty.call(mn, "armed")))
        : Boolean(h && !h.unknown);
      const statusErr = UI.money === "live" ? (mm && mm.err ? String(mm.err) : "") : (M("/api/runners").err ? String(M("/api/runners").err) : "");
      out.risk = { dd: isNum(Rk.dd) ? Rk.dd : null, ddLimit: isNum(Rk.ddLimit) ? Rk.ddLimit : null, gx: isNum(Rk.gx) ? Rk.gx : null, lens,
        margin: isNum(Rk.margin) ? Rk.margin : null, marginLimit: isNum(Rk.marginTrigger) ? Rk.marginTrigger : (UI.money === "live" ? RULES.mainnet.margin : null),
        statusKnown, statusErr,
        halt: statusKnown ? (UI.money === "live" ? !!mn.halt : !!(h && h.on)) : null,
        flatten: statusKnown ? (UI.money === "live" ? !!mn.flatten : !!(h && h.fl && h.fl.on)) : null };
    }
  }
  if (key === "capital") {
    const vc = D("/api/venues/connectivity"), rows = vc && Array.isArray(vc.venues) ? vc.venues.filter((v) => v && typeof v === "object") : null;
    out.capital = { venues: rows ? rows.length : null, venuesOk: rows ? rows.filter((v) => v.status_tone === "ok").length : null };
  }
  if (key === "golive") {
    const dk = D("/api/desk"), mn = D("/api/mainnet"), rd = (dk && dk.mainnet_readiness) || null;
    const items = mn && mn.readiness && Array.isArray(mn.readiness.items) && mn.readiness.items.length ? mn.readiness.items : null;   // an empty checklist is no reading
    const total = items ? items.length : (rd && isNum(rd.total) && rd.total > 0 ? rd.total : null);
    out.golive = { green: total === null ? null : items ? items.filter((i) => i && i.ok).length : (isNum(rd.green) ? rd.green : null), total };
  }
  return out;
}

// Wave 56: the full-viewport architectural environment behind every glass pane (body[data-at-env], drawn by atelier_os.css). One room per
// workspace; the licensed TERMINAL edition has none, so the attribute is removed there and its ground stays plain obsidian.
function applyAtelierEnv(R) {
  const b = typeof document !== "undefined" ? document.body : null;
  if (!b || !b.dataset) return;
  const AT = typeof window !== "undefined" ? window.ApexAtelier : null;
  let env = "";
  if (!isLicensed() && AT && typeof AT.envFor === "function") { try { env = AT.envFor(R, { edition: UI.edition, viewer: VIEWER }) || ""; } catch (e) { env = ""; } }
  if (env) { if (b.dataset.atEnv !== env) b.dataset.atEnv = env; }
  else if (b.hasAttribute && b.hasAttribute("data-at-env")) b.removeAttribute("data-at-env");
}

// The editorial stage above the page: full on each workspace's primary page, a compact art banner elsewhere. Never in the licensed edition.
function atelierStageHtml(R) {
  if (isLicensed() || UI.edition === "terminal") return "";
  const AT = typeof window !== "undefined" ? window.ApexAtelier : null;
  if (!AT || typeof AT.stageFor !== "function" || typeof AT.renderStageHtml !== "function") return "";
  const st = AT.stageFor(R, { viewer: VIEWER, edition: UI.edition });
  if (!st) return "";
  try {
    return AT.renderStageHtml(st.key, D("/api/overview") || {}, { ...atelierOpts(), compact: st.compact, live: atelierLive(st.key) });
  } catch (e) { console.warn("atelier stage", e); return ""; }
}

function pageExplainerHtml(workspaceKey) {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderPageExplainerHtml !== "function") return "";
  const mn = D("/api/mainnet") || {};
  const dk = D("/api/desk") || {};
  const mainnetArmed = Object.prototype.hasOwnProperty.call(mn, "armed")
    ? Boolean(mn.armed)
    : Boolean(dk && dk.mainnet_armed);
  return window.ApexIntelWorkbench.renderPageExplainerHtml(workspaceKey, {
    viewer: VIEWER,
    mainnetArmed,
  });
}

function strategyOrganizerSrcObj() {
  const o = D("/api/overview") || {};
  const svc = !VIEWER ? D("/api/services") : null;
  return (svc && svc.intel_workbench) ? { ...o, intel_workbench: svc.intel_workbench } : o;
}

function strategyOrganizerHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderStrategyOrganizerHtml !== "function") return "";
  const st = UI.stratOrg || { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
  return window.ApexIntelWorkbench.renderStrategyOrganizerHtml(strategyOrganizerSrcObj(), {
    search: st.search,
    status: st.status,
    desk: st.desk,
    venue: st.venue,
    viewer: VIEWER,
    hideBalance: HIDE,
  });
}

function refreshStrategyOrganizerDom() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderStrategyOrganizerResultsHtml !== "function") return;
  if (typeof document === "undefined" || !document.querySelector) return;
  const rootEl = document.querySelector('[data-v21-14-strategy-organizer="1"]');
  if (!rootEl) return;
  const st = UI.stratOrg || { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
  const res = window.ApexIntelWorkbench.renderStrategyOrganizerResultsHtml(strategyOrganizerSrcObj(), {
    search: st.search,
    status: st.status,
    desk: st.desk,
    venue: st.venue,
    viewer: VIEWER,
    hideBalance: HIDE,
  });
  const resEl = rootEl.querySelector('[data-strat-results="1"]');
  if (resEl) resEl.innerHTML = res.html;
  const cntEl = rootEl.querySelector('[data-strat-count="1"]');
  if (cntEl) {
    cntEl.textContent = res.totalCount > 0
      ? `Showing ${res.shownCount} of ${res.totalCount} modules (${res.activeCount} active strategies)`
      : "Offline standby · 0 modules loaded";
  }
  if (rootEl.querySelectorAll) {
    for (const btn of rootEl.querySelectorAll("[data-strat-filter-status]")) {
      const on = String(btn.dataset.stratFilterStatus || "ALL").toUpperCase() === String(st.status || "ALL").toUpperCase();
      if (btn.classList) btn.classList.toggle("on", on);
      if (btn.setAttribute) btn.setAttribute("aria-pressed", on ? "true" : "false");
    }
  }
}

function cherryPickDashboardHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderCherryPickDashboardHtml !== "function") return "";
  return window.ApexIntelWorkbench.renderCherryPickDashboardHtml(strategyOrganizerSrcObj(), {
    viewer: VIEWER,
    hideBalance: HIDE,
  });
}

function unifiedPerfLedgerHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderUnifiedPerfLedgerHtml !== "function") return "";
  const pl = UI.perfLedger || { search: "", category: "ALL", provenance: "ALL" };
  return window.ApexIntelWorkbench.renderUnifiedPerfLedgerHtml(strategyOrganizerSrcObj(), {
    search: pl.search,
    category: pl.category,
    provenance: pl.provenance,
    viewer: VIEWER,
    hideBalance: HIDE,
  });
}

function refreshPerfLedgerDom() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderUnifiedPerfLedgerResultsHtml !== "function") return;
  if (typeof document === "undefined" || !document.querySelectorAll) return;
  const roots = document.querySelectorAll('[data-v21-15-perf-ledger="1"]');
  if (!roots || !roots.length) return;
  const pl = UI.perfLedger || { search: "", category: "ALL", provenance: "ALL" };
  const res = window.ApexIntelWorkbench.renderUnifiedPerfLedgerResultsHtml(strategyOrganizerSrcObj(), {
    search: pl.search,
    category: pl.category,
    provenance: pl.provenance,
    viewer: VIEWER,
    hideBalance: HIDE,
  });
  for (const rootEl of roots) {
    const resEl = rootEl.querySelector('[data-perf-results="1"]');
    if (resEl) resEl.innerHTML = res.html;
    const cntEl = rootEl.querySelector('[data-perf-count="1"]');
    if (cntEl) {
      cntEl.textContent = res.totalCount > 0
        ? `Showing ${res.shownCount} of ${res.totalCount} strategy ledger rows`
        : "Offline standby · 0 rows loaded";
    }
    if (rootEl.querySelectorAll) {
      for (const btn of rootEl.querySelectorAll("[data-perf-filter-cat]")) {
        const on = String(btn.dataset.perfFilterCat || "ALL").toUpperCase() === String(pl.category || "ALL").toUpperCase();
        if (btn.classList) btn.classList.toggle("on", on);
        if (btn.setAttribute) btn.setAttribute("aria-pressed", on ? "true" : "false");
      }
    }
  }
}

function resurrectionLabHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderResurrectionLabHtml !== "function") return "";
  return window.ApexIntelWorkbench.renderResurrectionLabHtml(strategyOrganizerSrcObj(), {
    viewer: VIEWER,
    hideBalance: HIDE,
  });
}

function pillarsGapMapHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderPillarsGapMapHtml !== "function") return "";
  return window.ApexIntelWorkbench.renderPillarsGapMapHtml(strategyOrganizerSrcObj(), {
    viewer: VIEWER,
    hideBalance: HIDE,
  });
}

function preAccountDualMeterHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderPreAccountDualMeterHtml !== "function") return "";
  return window.ApexIntelWorkbench.renderPreAccountDualMeterHtml(strategyOrganizerSrcObj(), {
    viewer: VIEWER,
    hideBalance: HIDE,
  });
}

function refreshMultiVenueConnectorDom() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderMultiVenueConnectorResultsHtml !== "function") return;
  if (typeof document === "undefined" || !document.querySelectorAll) return;
  const roots = document.querySelectorAll('[data-v21-16-multi-venue-connector="1"]');
  if (!roots || !roots.length) return;
  const tierVal = String(UI.mvTier || "ALL").trim().toUpperCase();
  const res = window.ApexIntelWorkbench.renderMultiVenueConnectorResultsHtml(strategyOrganizerSrcObj(), {
    mvTier: tierVal,
    viewer: VIEWER,
    hideBalance: HIDE,
  });
  for (const rootEl of roots) {
    const resEl = rootEl.querySelector('[data-mv-results="1"]');
    if (resEl) resEl.innerHTML = res.html;
    const cntEl = rootEl.querySelector('[data-mv-count="1"]');
    if (cntEl) {
      cntEl.textContent = res.totalCount > 0
        ? `Showing ${res.shownCount} of ${res.totalCount} venues (${res.activeCount} active + 2 hard guards)`
        : "Offline standby · 0 venues loaded";
    }
    if (rootEl.querySelectorAll) {
      for (const btn of rootEl.querySelectorAll("[data-mv-filter-tier]")) {
        const on = String(btn.dataset.mvFilterTier || "ALL").toUpperCase() === tierVal;
        if (btn.classList) btn.classList.toggle("on", on);
        if (btn.setAttribute) btn.setAttribute("aria-pressed", on ? "true" : "false");
      }
    }
  }
}

function liveTrackingOnlyHtml() {
  if (typeof window === "undefined" || !window.ApexIntelWorkbench || typeof window.ApexIntelWorkbench.renderLiveTrackingPanelHtml !== "function") return "";
  const o = D("/api/overview") || {};
  const svc = !VIEWER ? D("/api/services") : null;
  const srcObj = (svc && svc.intel_workbench) ? { ...o, intel_workbench: svc.intel_workbench } : o;
  return `<div class="row">${window.ApexIntelWorkbench.renderLiveTrackingPanelHtml(srcObj, {
    ltTab: UI.ltTab || "all",
    mvTier: UI.mvTier || "ALL",
    hideBalance: HIDE,
    viewer: VIEWER,
  })}</div>`;
}

function evidenceSizingHtml(a2, a2m) {
  if (!a2) return failNote("/api/apex2", null, "the evidence-to-size governor");
  const ev = a2.evidence_sizing;
  if (!ev || ev.error) return `<div class="err">Evidence-to-size governor unavailable: ${esc((ev && ev.error) || "not in this read")}</div>`;
  const list = Array.isArray(ev.rows) ? ev.rows : [];
  const table = tbl([
    { h: "Book", f: (r) => `<b>${esc(r.name)}</b>` },
    { h: "Days", n: 1, f: (r) => isNum(r.days) ? String(r.days) : DASH },
    { h: "Fwd ret", n: 1, f: (r) => r.days ? pct(r.fwd_return, 2) : '<span class="muted">wait</span>' },
    { h: "Shrunk SR", n: 1, f: (r) => isNum(r.shrunk_sr) ? num(r.shrunk_sr, 2) : DASH },
    { h: "P(>0)", n: 1, f: (r) => isNum(r.p_positive) ? upct(r.p_positive, 0) : DASH },
    { h: "Supported", n: 1, f: (r) => isNum(r.recommended_usd) ? `<b>${usd(r.recommended_usd, 0)}</b> <span class="small muted">(${upct(r.recommended_share, 0)})</span>` : DASH },
    { h: "Cap", f: (r) => pill(r.binding_cap || "none", r.binding_cap === "zero_edge" ? "" : r.binding_cap === "capacity" ? "warn" : "ok") },
  ], list, { empty: "No candidate books configured." });
  return `${table}<span class="small muted">Read-only sizing rule (hard cap ${usd(ev.hard_cap_usd, 0)}, pilot crash capacity ${usd(ev.capacity_usd, 0)}). Short lucky records shrink toward zero until forward days mature.</span>${src("apex/evidence_sizing.py", tms(ev.at) || a2m.at, a2m.cached)}`;
}

function omsSwitchesHtml(a2, a2m) {
  if (!a2) return failNote("/api/apex2", null, "the audit safety switches");
  const sw = a2.oms_switches;
  if (!sw || sw.error) return `<div class="err">Safety switch inventory unavailable: ${esc((sw && sw.error) || "not in this read")}</div>`;
  const list = Array.isArray(sw.switches) ? sw.switches : [];
  const piObj = sw.paper_ideas || {};
  const piLine = Object.entries(piObj).map(([k, v]) => `${esc(k)} ${v ? pill("on", "ok") : pill("off")}`).join(" ");
  const rowsHtml = tbl([
    { h: "Audit", f: (s) => pill(s.code || "") },
    { h: "Switch", f: (s) => `<code>${esc(s.name)}</code>` },
    { h: "State", f: (s) => s.on ? pill("ON", "ok") : pill("OFF") },
    { h: "What it guards", f: (s) => `<span class="small">${esc(s.label)}</span>` },
  ], list);
  return `${line("Live-path safety switches", `${pill(`${sw.on_count || 0} / ${sw.total_count || list.length} ON`, (sw.on_count || 0) > 0 ? "ok" : "warn")} <span class="small muted">All audit fixes ship OFF by default until you approve switching them on.</span>`)}
    ${piLine ? line("Paper-only forward twins", piLine) : ""}
    <details class="small" style="margin-top:8px"><summary><b>Show all ${list.length} switches</b></summary>${rowsHtml}</details>
    ${src("oms_switches.py + mainnet/config.json", tms(sw.at) || a2m.at, a2m.cached)}`;
}

function killStatusHtml() {
  const ks = D("/api/kill_status"), ksm = M("/api/kill_status");
  if (!ks) return "";
  const isLive = UI.money === "live";
  const blk = (ks[isLive ? "mainnet" : "testnet"]) || {};
  const hl = blk.halt || {}, fl = blk.flatten || {};
  const parts = [];
  if (isLive && blk.severity === "critical" && blk.summary) parts.push(`<div class="err">${esc(blk.summary)}</div>`);
  const lpPill = blk.loop_alive ? pill("alive", "ok") : (isLive && blk.armed ? pill("NOT RUNNING", "bad") : pill(isLive ? "idle (not armed)" : "stale / stopped", isLive ? "" : "warn"));
  const ageTxt = isNum(blk.loop_age_s) ? `${Math.round(blk.loop_age_s)} s ago` : "no heartbeat";
  parts.push(line(isLive ? "Mainnet loop heartbeat" : "Testnet loop heartbeat", `${lpPill} <span class="small muted">${esc(ageTxt)}</span>`));
  if (hl.active) parts.push(line("HALT acknowledgement", `${hl.acknowledged ? pill("acknowledged", "ok") : hl.status === "unacknowledged_alarm" ? pill("UNACKNOWLEDGED >10m", "bad") : pill("pending", "warn")} <span class="small muted">${esc(hl.set_at || "")}</span>`));
  if (fl.active) parts.push(line("FLATTEN acknowledgement", `${fl.status === "flattened" ? pill("flattened", "ok") : (fl.status === "unacknowledged_alarm" || fl.status === "incomplete") ? pill(fl.status === "incomplete" ? "INCOMPLETE" : "UNACKNOWLEDGED >10m", "bad") : pill("pending", "warn")} <span class="small muted">${esc((fl.unclosed && fl.unclosed.length) ? "still open: " + fl.unclosed.join(", ") : (fl.set_at || ""))}</span>`));
  const zc = ks.zero_cap_bots && typeof ks.zero_cap_bots === "object" ? ks.zero_cap_bots : null;
  if (zc) {
    const zcTot = isNum(zc.total) ? zc.total : 11;
    const zcHalt = isNum(zc.halted_count) ? zc.halted_count : 0;
    const zcUnk = isNum(zc.unknown_count) ? zc.unknown_count : 0;
    const zcTone = zcUnk > 0 ? "bad" : (zc.global_halt_active ? "warn" : "ok");
    const zcLbl = zc.global_halt_active ? `GLOBAL_HALT · ${zcHalt}/${zcTot} halted` : (zcUnk > 0 ? `${zcUnk}/${zcTot} UNKNOWN` : `${zcHalt}/${zcTot} halted · disarmed`);
    parts.push(line("Zero-cap 11/11 fleet kill switch", `${pill(zcLbl, zcTone)} <span class="small muted">${esc(zc.summary || "")}</span>`));
  }
  const ce = ks.carry_exec && typeof ks.carry_exec === "object" ? ks.carry_exec : null;
  if (ce && ce.state) {
    const ceTone = ce.fail_closed_unknown ? "bad" : (ce.halt_active || ce.flatten_active ? "warn" : "ok");
    parts.push(line("Carry executor kill path", `${pill(String(ce.state).toUpperCase(), ceTone)} <span class="small muted">${esc(ce.summary || "")}</span>`));
  }
  const steps = Array.isArray(ks.emergency_runbook) ? ks.emergency_runbook : [];
  if (steps.length) {
    parts.push(`<details class="small"><summary><b>Emergency off-machine kill path (if PC or app is down)</b></summary><ol class="small muted">${steps.map((st) => `<li>${esc(st)}</li>`).join("")}</ol></details>`);
  }
  return `<div style="margin-top:12px;border-top:1px solid var(--line);padding-top:10px">${parts.join("")}${src("Kill-path verification (A9)", ksm.at, ksm.cached)}</div>`;
}

function stopsProt(a2, a2m) {
  if (UI.money === "paper") return line("Exchange stops", '<span class="small muted">Paper books rest no order on an exchange</span>');
  if (!a2) return failNote("/api/apex2", null, "the exchange stop record");
  const ST = stopsFor(UI.money);
  if (!ST || (ST.error && !ST.source)) return `<div class="err">Exchange stops could not be read: ${esc((ST && ST.error) || "no record in this read")}</div>`;
  const resting = Array.isArray(ST.resting) ? ST.resting : [];
  const n = resting.length, bad = Object.keys(ST.failed || {}), out = [];
  const restingCoins = new Set(resting.map((x) => String(x && x.coin ? x.coin : x)));
  const A = acc();
  const openPerps = (A && A.ok && Array.isArray(A.open)) ? A.open.map((p) => String(p.coin)).filter((c) => !c.includes("spot")) : [];
  const uncovered = openPerps.filter((c) => !restingCoins.has(c));
  out.push(line(tip(`Exchange stop on every leg${isNum(ST.pct) ? `, ${upct(ST.pct, 0)} from price` : ""}`, "A reduce-only stop resting on Hyperliquid for each position (apex/live/exch_stops.py). It works while this PC is off. Wide on purpose: a normal hedged day does not close single legs."),
    ST.on ? (uncovered.length ? pill(`on · ${uncovered.length} uncovered`, "bad") : pill("on", "ok")) : n ? pill(`off · ${n} still resting`, "warn") : pill("off", "bad")));
  // Read-only (2026-11-20): how the per-leg sizing is set in the mainnet config. There is no control for it here or anywhere in this app.
  if (typeof ST.by_weight === "boolean") out.push(line(tip("Stops sized by weight", "Off: every stop sits the same distance from the price. On: each stop sits so that one position loses at most this share of the account if it triggers, never nearer than 10% from the price. Set outside this app."),
    `${ST.by_weight ? pill("on", "ok") : pill("off")} <span class="small muted">${isNum(ST.leg_loss) ? `at most ${upct(ST.leg_loss, 1)} of the account per position` : "the per-position share could not be read"}</span>`));
  if (ST.on || n) out.push(line("Resting now", `<span class="num">${n}</span> <span class="small muted">${ST.ran ? "recorded " + ago(tms(ST.ran)) : "none placed yet"}</span>`));
  if (ST.on && uncovered.length) out.push(`<div class="small warn-t">Open legs without a recorded stop (A17): ${esc(uncovered.join(", "))}</div>`);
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
  needs: (R) => (R.tab === "venues" ? [["/api/overview"], ["/api/apex2"], ["/api/desk"], ["/api/mainnet"], ["/api/venues/connectivity"]] : R.tab === "licensing" ? [["/api/overview"], ["/api/apex2"], ["/api/mainnet"], ["/api/cockpit"]] : R.tab === "desk" ? [["/api/overview"], ["/api/apex2"], ["/api/mainnet"]]
    : R.tab === "golive" ? [["/api/overview"], ["/api/mainnet"], ["/api/kill_status"], ["/api/strategies"], ["/api/apex2"], ["/api/mainnet/liquidity"]].concat(liveStackNeeds()) : R.tab === "portfolio" ? [["/api/overview"], ["/api/portfolio"]]
    : [["/api/overview"], ["/api/portfolio"], ["/api/mainnet"], ["/api/runners"], ["/api/apex2"], ["/api/desk"]]),
  render(R) {
    const exp = pageExplainerHtml("capital");
    if (R.tab === "golive") return exp + liveStackHtml() + preAccountDualMeterHtml() + goliveHtml();
    if (R.tab === "portfolio") return exp + portfolioHtml();
    if (R.tab === "desk") return exp + intafacedDeskHtml();
    if (R.tab === "licensing") return exp + licensingHtml();
    if (R.tab === "venues") return exp + venuesPage();
    const pf = D("/api/portfolio"), pm = M("/api/portfolio"), mn = D("/api/mainnet"), a2 = D("/api/apex2");
    let bal;
    if (UI.money === "paper") {
      const rr = runnerRows().filter((r) => !r.testnet && !r.error), rm = M("/api/runners");
      bal = rr.length ? tbl([{ h: "Paper book", f: (r) => `<b>${esc(r.name)}</b>` }, { h: "Balance", n: 1, f: (r) => eqv(r.equity) }, { h: "Return", n: 1, f: (r) => pct(r.return) }, { h: "Last pass", f: (r) => ago(isNum(r.ran_age_s) && rm.at ? rm.at - r.ran_age_s * 1000 : null) }], rr) + src("Paper runner files (simulated money)", rm.at, rm.cached) : failNote("/api/runners", null, "the paper books");
    } else {
      const venue = UI.money === "live" ? "mainnet" : "testnet";
      const rows = pf ? (pf.accounts || []).filter((a) => a.venue === venue) : null;
      bal = !rows ? failNote("/api/portfolio", null, "the accounts") : tbl([
        { h: "Account", f: (a) => `<b>${esc(a.name)}</b><div class="small muted">${esc(a.note || "")}</div>` },
        { h: "Balance", n: 1, f: (a) => (a.ok ? eqv(a.equity) : a.address_short ? `<span class="err">${esc(a.error || "not read")}</span>` : "not connected") },
        { h: "State", f: (a) => statusPill(a.status) }, { h: "Runs", f: (a) => esc(a.stack || "–") }, { h: "Cap", n: 1, f: (a) => (isNum(a.cap_usd) ? usd(a.cap_usd) : DASH) }], rows, { empty: "No account for this money." }) + src(`Hyperliquid ${venue} accounts`, pm.at, pm.cached);
    }
    const accBy = Object.fromEntries((((a2 && a2.accounts) || {}).items || []).map((i) => [i.key, i.status]));
    const others = a2 ? (a2.venues || []).filter((v) => v.order_path !== "live").map((v) => line(`<b>${esc(v.label)}</b>`, pill(accBy[v.name] || "not set up", ACC_PILL[accBy[v.name]] || ""))).join("") : "";
    const rd = mn && mn.readiness, items = (rd && rd.items) || [];
    const who = { owner: pill("you", "warn"), system: pill("automatic") };
    const golive = !mn ? failNote("/api/mainnet", null, "the mainnet readiness") : `${line("State", mn.armed ? pill("Armed: real money trades", "bad") : pill("Not armed", "warn"))}
      ${items.length ? items.map((i) => line(`${esc(i.label || i.key)}${!i.ok && i.todo ? `<div class="small muted">${esc(i.todo)}</div>` : i.detail ? `<div class="small muted">${esc(i.detail)}</div>` : ""}`, i.ok ? pill("green", "ok") : who[i.who] || pill("red", "bad"))).join("") : '<div class="muted small">No readiness check saved yet: run "Check mainnet readiness" from System › Jobs.</div>'}
      ${rd && rd.ran ? src("Last readiness check", tms(rd.ran)) : ""}<span class="small muted">Only you arm a venue, on Treasury › Go live, with the arming phrase. APEX's keys trade but never withdraw.</span>${guardedLink("#/treasury/golive", "Open Go live: address, cap, arming, approvals ›")}`;
    const al = mn && mn.allocation;
    const rot = !mn ? "" : al ? tbl([{ h: "Sleeve", f: (r) => `<b>${esc(r[0])}</b>` }, { h: "Testnet share", n: 1, tip: "The share the allocator gives it on the testnet now", f: (r) => num(r[1].share, 3) },
      { h: "Mainnet share", n: 1, tip: "The share real money is allowed, as you approved it", f: (r) => num(r[1].mainnet, 3) }, { h: "Why", f: (r) => `<span class="small soft">${esc(r[1].why || "")}</span>` }],
      Object.entries(al.sleeves || {}).filter((r) => (r[1].share || 0) > 0 || (r[1].mainnet || 0) > 0)) + `${line("Carry lever, mainnet", isNum(al.mainnet_carry) ? num(al.mainnet_carry, 2) + "x" : DASH)}${src(`Allocator, ${al.day || ""}`, M("/api/mainnet").at)}`
      : `<div class="err">${esc(mn.allocation_error || "No allocation in this read.")}</div>`;
    return exp + `<div class="row"><section class="card wide"><h2>Balances: ${esc(moneyWord())}</h2>${bal}${UI.money === "paper" ? "" : `<h2>Other venues and wallets</h2>${others || failNote("/api/apex2", null, "the venue list")}${others ? nc("balances on other venues, cold treasury and Solana wallets", "Each turns on when its account or wallet is set up and the venue layer reads it.") : ""}`}</section>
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
  const a2 = D("/api/apex2"), m = M("/api/apex2"), vc = D("/api/venues/connectivity");
  if (!a2 && !vc) return `<div class="card">${failNote("/api/apex2", null, "the venue profiles")}</div>`;
  const unv = (v, field, html) => html + ((v.unverified || []).includes(field) ? `<span class="chip-unv" title="Not yet confirmed in the account: check before money moves">unverified</span>` : "");
  const carry = (v) => v.carry === "funding" ? (isNum(v.interval_h) ? `funding every ${v.interval_h} h` : "funding") : v.carry === "swap" ? `daily swap${isNum(v.triple_swap_weekday) ? `, triple on ${["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][v.triple_swap_weekday]}` : ""}` : esc(v.carry || "none");
  const cost = (v) => isNum(v.commission_per_lot_side) ? `$${num(v.commission_per_lot_side, 2)} a lot a side` : `${num(v.taker_bp, 1)} / ${num(v.maker_bp, 1)} bp`;
  const hubBlock = vc ? `<div class="row"><section class="card full arsenal-shell-card"><div id="treasury-venue-hub" class="arsenal-host"></div></section></div>` : "";
  const legacyTables = `<div class="row"><section class="card full"><h2>Venue profiles <span class="aside">${src("Venue profiles and market calendar", m.at, m.cached)}</span></h2>${tbl([
    { h: "Venue", f: (v) => `<b>${esc(v.label)}</b><div class="small muted">${esc((v.kinds || []).join(", "))}</div>` },
    { h: "Carry is paid", f: (v) => unv(v, v.carry === "swap" ? "triple_swap_weekday" : "interval_h", carry(v)) },
    { h: "Trading cost", tip: "Taker / maker fee in basis points (1 bp = 0.01%), or commission per lot", f: (v) => unv(v, "taker_bp", cost(v)) },
    { h: "Open now", f: (v) => (v.now ? `${v.now.open ? pill("open", "ok") : pill("closed", "warn")} <span class="small muted">${esc(v.now.why || "")}</span>` : DASH) },
    { h: "Order path", tip: "live: APEX can send orders there; none: no account connected", f: (v) => pill(v.order_path, v.order_path === "live" ? "ok" : "") },
    { h: "Notes", f: (v) => `<span class="small soft">${esc(v.notes || "")}</span>` }], (a2 && a2.venues) || [])}
    <span class="small muted">Fields marked unverified are confirmed in each account before money moves.</span></section></div>
    <div class="row"><section class="card full">${a2 ? checklistHtml(a2) : failNote("/api/apex2", null, "the setup checklist")}</section></div>`;
  if (vc) {
    return `${hubBlock}<details class="ic-more-drawer"><summary><b>Detailed Fee Schedules &amp; Account Setup Checklist</b> &nbsp;&middot;&nbsp; Full venue fee table, market hours &amp; key setup notes</summary><div style="margin-top:14px;display:flex;flex-direction:column;gap:14px">${legacyTables}</div></details>`;
  }
  return legacyTables;
}

// ---------------------------------------------------------------- System: is everything running
function jobButton(j) {
  if (!j.available) return pill("PC only");
  if (j.running) return pill("running", "warn");
  return act("job.run", { target: j.id, _title: j.title, _desc: j.desc, _level: j.level }, "Run", j.level === "caution" ? "caution small" : "ghost small");
}
PAGES.system = {
  needs(R) {
    if (R.tab === "jobs") return VIEWER ? [] : [["/api/controls"]];
    if (R.tab === "logs") { if ((R.rest || [])[0]) UI.logName = R.rest[0]; return VIEWER ? [] : [["/api/logs"]].concat(UI.logName ? [["/api/log", logQ()]] : []); }
    if (R.tab === "control") return VIEWER ? [] : [["/api/audit", { n: 300 }]];
    if (R.tab === "docs") { if ((R.rest || [])[0]) UI.docName = R.rest[0]; return VIEWER ? [] : [["/api/docs"]].concat(UI.docName ? [["/api/doc", { name: UI.docName }]] : []); }
    if (R.tab === "phones") return VIEWER ? [] : [["/api/phone"]];
    if (R.tab === "guide") return UI.edition === "terminal" ? [] : [["/api/guide"]];
    return VIEWER ? [["/api/overview"], ["/api/guide"]] : [["/api/services"], ["/api/health"], ["/api/overview"], ["/api/controls"], ["/api/testnet"]];
  },
  render(R) {
    if (R.tab === "phones") return phonesHtml();
    if (R.tab === "docs") return VIEWER ? `<div class="card"><h2>Docs</h2>${OWNER_ONLY_NOTE}</div>` : docsHtml();
    if (R.tab === "guide") return guideHtml();
    if (R.tab === "jobs") {
      if (VIEWER) return `<div class="card"><h2>Jobs</h2>${OWNER_ONLY_NOTE}</div>`;
      const c = D("/api/controls"), cm = M("/api/controls");
      if (!c) return `<div class="card">${failNote("/api/controls", null, "the jobs")}</div>`;
      return `<div class="row"><section class="card full"><h2>Jobs <span class="aside">${src("Job list", cm.at, cm.cached)}</span></h2>${tbl([
        { h: "Job", f: (j) => `<b>${esc(j.title)}</b><div class="small muted">${esc(j.desc)}</div>` },
        { h: "Last run", f: (j) => (j.last ? `${j.last.status === "running" ? "started" : "ran"} ${when(j.last.started)} ${j.last.code == null ? "" : j.last.code === 0 ? pill("finished", "ok") : pill("exit " + j.last.code, "warn")}${j.last.log ? ` <a href="#/system/logs" data-log="${esc(j.last.log)}">output</a>` : ""}` : DASH) },
        { h: "", f: (j) => jobButton(j) }], c.jobs || [])}</section></div>`;
    }
    if (R.tab === "logs") {
      if (VIEWER) return `<div class="card"><h2>Logs</h2>${OWNER_ONLY_NOTE}</div>`;
      const l = D("/api/logs"), lm = M("/api/logs");
      const list = l ? `<div class="list">${(l.logs || []).slice(0, 60).map((x) => `<a href="#/system/logs" data-log="${esc(x.name)}" class="${UI.logName === x.name ? "on" : ""}"><span class="mono">${esc(x.name)}</span><span class="small muted">${isNum(x.age_s) ? agoText(lm.at - x.age_s * 1000) : ""}</span></a>`).join("")}</div>` : failNote("/api/logs", null, "the log list");
      const lt = UI.logName && !VIEWER ? D("/api/log", logQ()) : null;
      const body = VIEWER ? OWNER_ONLY_NOTE : !UI.logName ? '<div class="muted small">Pick a log.</div>' : lt ? `<pre class="block">${hlLog((lt.lines || []).slice().reverse().join("\n"))}</pre>${src(UI.logName + ", newest first, written", lm.at && isNum(lt.age_s) ? Date.now() - lt.age_s * 1000 : null)}` : failNote("/api/log", logQ(), "this log");
      return `<div class="row"><section class="card"><h2>Logs</h2><span class="small muted">Everything the loops, ticks and jobs write. Anything that looks like a key is redacted before it reaches this page.</span>${list}</section><section class="card wide"><h2>${esc(UI.logName || "Log")}</h2><div class="toolbar"><input class="field" id="log-grep" placeholder="Only lines containing…" value="${esc(UI.logGrep)}" aria-label="Filter lines"><button class="ghost small" id="log-go">Filter</button>
        <select class="field" id="log-n" aria-label="Lines to show">${[200, 400, 1000, 3000].map((n) => `<option ${n === UI.logN ? "selected" : ""}>${n}</option>`).join("")}</select>${seg("logFollow", UI.logFollow ? "1" : "0", [["1", "Follow"], ["0", "Pause"]])}</div>${body}</section></div>`;
    }
    if (R.tab === "control") {
      if (VIEWER) return `<div class="card"><h2>Control log</h2>${OWNER_ONLY_NOTE}</div>`;
      const a = D("/api/audit", { n: 300 }), am = M("/api/audit", { n: 300 });
      return `<div class="row"><section class="card full"><h2>Control log <span class="aside">${a ? src("state/app/audit.jsonl", am.at, am.cached) : ""}</span></h2><span class="small muted">Every control used from this app or the classic page, including refused ones.</span>${!a ? failNote("/api/audit", { n: 300 }, "the control log") : tbl([
        { h: "Time", f: (x) => when(x.t) }, { h: "Action", f: (x) => `<b>${esc(x.action)}</b>` }, { h: "Target", f: (x) => esc((x.params || {}).target ?? "") },
        { h: "Value", f: (x) => `<span class="mono small">${esc(JSON.stringify((x.params || {}).value ?? ""))}</span>` }, { h: "Level", f: (x) => (x.level ? pill(x.level, x.level === "danger" ? "bad" : x.level === "caution" ? "warn" : "") : "") },
        { h: "Result", f: (x) => (x.ok ? pill("done", "ok") : pill("not done", "bad")) }, { h: "Detail", f: (x) => `<span class="small soft">${esc(x.error || (x.result && (x.result.note || x.result.file)) || "")}</span>` }, { h: "From", f: (x) => `<span class="small muted">${esc(x.client || "")}</span>` }], a.audit || [], { empty: "No controls used yet." })}</section></div>`;
    }
    if (VIEWER) return `<div class="card"><h2>System overview</h2><p class="small soft">Operational machine diagnostics are restricted to the fund operator. Use <a href="#/system/guide">Guide ›</a> for methodology or <a href="#/home">Home ›</a> for live portfolio status.</p></div>${opsSentinelHudHtml(D("/api/overview"), M("/api/overview"))}${intelWorkbenchHtml(D("/api/overview"), M("/api/overview"))}`;
    const s = D("/api/services"), sm = M("/api/services"), h = D("/api/health"), o = D("/api/overview"), tn = D("/api/testnet");
    if (!s) return `<div class="card">${failNote("/api/services", null, "the services")}</div>`;
    const loops = s.loops || [], run = loops.filter((l) => l.running === true).length, optIn = loops.filter((l) => /opt-in/.test(l.note || "")).length;
    const fund = (s.ticks || {}).fund || {}, steps = (fund.last || {}).steps || [], m = s.machine || {};
    const bad = (h && h.bad) || [];
    const opsHudSrc = (s.ops_sentinel || s.margin_defense || s.data_lake || s.telemetry_spine || s.intel_workbench) ? s : o;
    const opsHudMeta = (s.ops_sentinel || s.margin_defense || s.data_lake || s.telemetry_spine || s.intel_workbench) ? sm : M("/api/overview");
    return `<section class="kpis">
      ${kpi("Loops", `${run} of ${loops.length}`, `running${optIn ? `; ${optIn} opt-in` : ""}`, src("Session loops", sm.at, sm.cached))}
      ${kpi("Hourly run", `${steps.length} steps`, fund.last && fund.last.at ? `last ${esc(fund.last.at)}${fund.errors ? ` · ${fund.errors} errors in a row` : ""}` : "no tick on record", src("logs/fund_tick.log", sm.at, sm.cached))}
      ${kpi("Status check", bad.length ? `${bad.length} to look at` : "all clear", h ? `${h.took_s ?? "?"} s, ${(h.lines || []).length} lines` : "", h ? src("hl_status check", tms(h.at)) : "")}
      ${kpi("Machine", isNum(m.disk_free_gb) ? `${num(m.disk_free_gb, 0)} GB free` : esc(m.platform || "–"), `${isNum(m.mem_used_pct) ? `memory ${num(m.mem_used_pct, 0)}% used · ` : ""}Python ${esc(m.python || "?")}`, src("This PC", sm.at, sm.cached))}</section>
      ${opsSentinelHudHtml(opsHudSrc, opsHudMeta)}
      ${intelWorkbenchHtml(opsHudSrc, opsHudMeta)}
      <div class="row"><section class="card wide"><h2>Always running</h2>${tbl([
        { h: "Loop", f: (l) => `<b>${esc(l.label)}</b>` }, { h: "State", f: (l) => (l.running === true ? pill("running", "ok") : l.running === false ? pill("stopped", "bad") : pill(/opt-in/.test(l.note || "") ? "off by design" : "unknown")) },
        { h: "Note", f: (l) => `<span class="small soft">${esc(l.note || "")}</span>` }], loops)}<span class="small muted">A stopped loop is restarted by the keepalive task within 15 minutes.</span></section>
      <section class="card"><h2>Status check ${act("health.refresh", {}, "Check again", "ghost small")}</h2>${bad.length ? bad.map((b) => `<div class="need"><span class="txt">${esc(b)}</span></div>`).join("") : '<div class="muted small">Every line clear.</div>'}
        ${h && (h.blocks || []).length ? `<details><summary class="small">All ${h.blocks.length} checks</summary>${h.blocks.map((b) => line(esc(b.title), `<span class="small soft">${esc(b.text)}</span>`)).join("")}</details>` : ""}</section></div>
      <div class="row"><section class="card wide"><h2>Last hourly run</h2>${tbl([{ h: "Step", f: (x) => esc(x.label) }, { h: "Result", f: (x) => `<span class="small">${esc(x.summary)}</span>` }, { h: "", f: (x) => pill(x.level, { ok: "ok", warn: "warn", bad: "bad", wait: "warn" }[x.level] || "") }], steps, { empty: "No hourly run on record." })}</section>
      <section class="card"><h2>Recorders and heartbeats</h2>${Object.entries(s.tape || {}).map(([k, v]) => line(`Market tape: ${esc(k)}`, isNum(v.age_s) ? agoText(sm.at - v.age_s * 1000) : pill("nothing today"))).join("")}
        ${(s.tasks || []).map((x) => line(esc(x.name), statusPill(x.status))).join("")}
        ${tn && (tn.keepalive || []).length ? `<h2>Keepalive</h2><pre class="block">${esc(tn.keepalive.slice(-6).join("\n"))}</pre>` : ""}</section></div>${servicesMore(s, sm)}`;
  },
};

// ---------------------------------------------------------------- a coin: price, our positions and fills, funding, the books holding it
PAGES.coin = {
  needs: (R) => [["/api/desk"], ["/api/runners"], ["/api/candles", { coin: R.coin, interval: UI.interval }], ["/api/depth", { coin: R.coin }]].concat(UI.money === "testnet" ? [["/api/testnet/markets"]] : []),
  render(R) {
    const c = R.coin, A = acc(), dk = D("/api/desk");
    const fills = A.ok ? (A.fills || []).filter((f) => f.coin === c) : [];
    const price = priceHtml(c, fills);
    const depthPanel = depthHtml(c, 220);
    const tm = D("/api/testnet/markets"), mr = tm && tm.ok ? (tm.rows || []).find((r) => r.coin === c) : null;
    const pos = A.ok && Array.isArray(A.open) ? A.open.filter((p) => p.coin === c || p.coin === c + " spot") : [];
    const holders = dk ? (dk.open || []).filter((p) => p.coin === c) : [];
    const bc = A.ok && A.a && (A.a.by_coin || []).find((r) => r.coin === c);
    return `<div class="row"><section class="card wide"><h2>${esc(c)} price</h2>${price}
      ${mr ? `${line("Testnet price", px(mr.testnet_px))}${line("Mainnet price", px(mr.mainnet_px))}${line("Gap", isNum(mr.gap_bp) ? num(mr.gap_bp, 0) + " bp" : DASH)}${src("Hyperliquid public books", tms(tm.at))}` : ""}
      ${pos.length ? line("Mark on our position", px(pos[0].mark)) : ""}</section>
      <section class="card"><h2>Ours on ${esc(c)}: ${esc(moneyWord())}</h2>${!A.ok ? `<div class="muted small">${esc(A.error || "Reading…")}</div>` : tbl([{ h: "Side", f: (p) => sidePill(p.side) }, { h: "Size", n: 1, f: (p) => qty(p.qty) }, { h: "Entry", n: 1, f: (p) => px(p.entry) }, { h: "P&L", n: 1, f: (p) => susd(p.upnl) }, { h: "Funding paid", n: 1, f: (p) => (isNum(p.funding) ? usd(p.funding, 2) : DASH) }], pos, { empty: "Not held now." })}
        ${bc ? line("Since the reset", `${susd(bc.total)} <span class="small muted">closed ${susd(bc.realized)}, open ${susd(bc.open)}</span>`) : ""}${A.ok ? src(A.src, A.at, A.cached) : ""}</section></div>
      <div class="row"><section class="card full"><h2>${esc(c)} L2 Orderbook Depth & Execution Impact</h2>${depthPanel}</section></div>
      <div class="row"><section class="card wide"><h2>Fills on ${esc(c)}</h2>${tbl([{ h: "Time", f: (f) => when(f.t) }, { h: "Side", f: (f) => sidePill(f.side) }, { h: "Size", n: 1, f: (f) => qty(f.qty) }, { h: "Price", n: 1, f: (f) => px(f.px) }, { h: "Realised", n: 1, f: (f) => susd(f.pnl) }], fills.slice(0, 30), { empty: "No fills on this coin in this read." })}</section>
      <section class="card"><h2>Paper books holding it</h2>${tbl([{ h: "Book", f: (p) => `<b>${esc(p.book)}</b>` }, { h: "Side", f: (p) => sidePill(p.side) }, { h: "Value", n: 1, f: (p) => kusd(p.value) }, { h: "P&L", n: 1, f: (p) => susd(p.upnl) }], holders, { empty: "No paper book holds it." })}
        <span class="small muted">Paper books are simulations, listed here to show which strategies hold the coin.</span></section></div>`;
  },
};

function priceHtml(c, fills, levels) {
  const q = { coin: c, interval: UI.interval }, cm = M("/api/candles", q), cd = cm.body;
  const ov = UI.overlays || {};
  const tfBtns = ["15m", "1h", "4h", "1d"].map((i) => `<button class="tv-btn${UI.interval === i ? " on" : ""}" data-interval="${i}" aria-pressed="${UI.interval === i}">${i}</button>`).join("");
  // Wave 39-D overlays wired here (Wave 39-C): Volume Profile + POC and the RSI(14) pane, in every edition. Our fills and entry/stop
  // levels are private: the licensed edition has no toggle for them.
  const ovBtns = [
    ["ema20", "EMA 20", "ov-cyan"],
    ["ema50", "EMA 50", "ov-amber"],
    ["vwap", "VWAP", "ov-violet"],
    ["bb", "BB", "ov-blue"],
    ["vp", "Vol Profile", "ov-amber"],
    ["rsi", "RSI 14", "ov-cyan"],
    ["fills", "Fills", ""],
    ["levels", "Levels", ""],
  ].filter(([k]) => !(UI.edition === "terminal" && (k === "fills" || k === "levels")))
    .map(([k, lbl, cls]) => `<button class="tv-btn ${cls}${ov[k] ? " on" : ""}" data-ov="${k}" aria-pressed="${!!ov[k]}">${lbl}</button>`).join("");
  const bar = `<div class="tv-toolbar"><div class="tv-group" role="group" aria-label="Candle interval">${tfBtns}</div><div class="tv-group" role="group" aria-label="Chart overlays">${ovBtns}</div></div>`;
  if (cd === undefined) return bar + (cm.err ? `<div class="nc"><b>Price history unavailable</b><span class="how">${esc(cm.err)}</span></div>` : '<div class="muted small">Reading the price history…</div>');
  if (!cd.ok) return bar + `<div class="nc"><b>Price history unavailable</b><span class="how">${esc(cd.error || "no reason given")}</span></div>${src("Hyperliquid mainnet public candles", cm.at, cm.cached)}`;
  const useCanvas = typeof window !== "undefined" && window.ApexChart;
  const body = useCanvas
    ? `<div class="tv-host" data-chart-coin="${esc(c)}" data-chart-iv="${esc(UI.interval)}" data-chart-h="${levels && levels._h ? levels._h : 340}"></div>`
    : candleChart(cd.candles, fills, { label: `${c} ${UI.interval} candles` });
  return bar + body
    + `<span class="small muted">${fills.length ? `<span class="fm-key buy"></span> our buys <span class="fm-key sell"></span> our sells, ${esc(moneyWord())}, at their fill price. ` : ""}${useCanvas ? "Scroll to zoom · drag to pan · double-click to reset. " : ""}Mainnet prices: testnet fills can sit off the candles.</span>${src(cd.source || "Hyperliquid mainnet public candles", cm.at, cm.cached)}`;
}

/* ---- Pro Terminal Workspace, Cross-Venue Arb Matrix, Intafaced MM Desk & LP/Licensing ---- */
const TERM_DEFAULT_COINS = ["BTC", "ETH", "SOL", "HYPE", "ARB", "SUI", "AVAX", "DOGE", "LINK", "XRP", "PAXG", "xyz:GOLD"];

function _termWatchlist(A, dk, a2) {
  const seen = new Set(), out = [];
  const add = (coin, held, pos) => {
    const clean = String(coin || "").replace(/ spot$/, "").trim();
    if (!clean || seen.has(clean)) return;
    seen.add(clean);
    out.push({ coin: clean, held: !!held, pos: pos || null });
  };
  for (const p of (A && A.ok && Array.isArray(A.open)) ? A.open : []) add(p.coin, true, p);
  const arb = (a2 && a2.cross_venue_matrix && a2.cross_venue_matrix.hl_funding_leaders) || [];
  for (const r of arb.slice(0, 8)) add(r.coin, false, null);
  for (const c of TERM_DEFAULT_COINS) add(c, false, null);
  return out.slice(0, 28);
}

function _coinLevels(coin, A) {
  const lv = [];
  if (A && A.ok && Array.isArray(A.open)) {
    const pos = A.open.find((p) => p.coin === coin);
    if (pos && isNum(pos.entry)) {
      lv.push({ label: `${pos.side === "long" ? "LONG" : "SHORT"} ENTRY`, px: pos.entry, color: pos.side === "long" ? "#34d399" : "#ff7080", bg: "rgba(13,15,19,0.92)" });
    }
  }
  const st = stopsFor(UI.money);
  if (st && Array.isArray(st.resting)) {
    const rs = st.resting.find((x) => x && x.coin === coin && isNum(x.trigger));
    if (rs) lv.push({ label: "EXCH STOP", px: rs.trigger, color: "#ffcf70", bg: "rgba(42,36,16,0.92)" });
  }
  return lv;
}

// Wave 41-F: the pro_widgets.js instrument strip on #/terminal. Public data only (the live public mid, prevDayPx and the public L2 book), so
// the licensed edition draws exactly the same header; no account, fill or position figure is read here.
function instrumentHeaderHtml(c) {
  if (typeof window === "undefined" || !window.ApexWidgets || typeof window.ApexWidgets.renderInstrumentHeader !== "function") return "";
  const dd = D("/api/depth", { coin: c }) || {}, an = (dd && dd.ok && dd.analytics) || {};
  const ms = (dd && dd.ok && dd.microstructure) || an.microstructure || {};
  const st = liveSnap() || {}, mid = publicOf(st.mids)[c], cx = publicOf(st.ctx)[c] || {};
  const last = isNum(mid) ? mid : (isNum(ms.mid) ? ms.mid : (isNum(an.mid) ? an.mid : null));
  const chg = isNum(last) && isNum(cx.prev) && cx.prev > 0 ? (last / cx.prev - 1) * 100 : null;
  const spread = isNum(ms.spread_bp) ? ms.spread_bp : (isNum(an.spread_bp) ? an.spread_bp : null);
  try {
    return window.ApexWidgets.renderInstrumentHeader(
      { symbol: c, name: "Hyperliquid perpetual", last, change_pct: chg, spread_bp: spread, volume_24h_usd: isNum(cx.vol) ? cx.vol : null, venue: "Hyperliquid" },
      { edition: UI.edition, viewer: VIEWER },
    );
  } catch (e) { return ""; }
}

function depthHtml(c, h = 210) {
  const q = { coin: c }, dm = M("/api/depth", q), dd = dm.body;
  if (dd === undefined) return dm.err ? `<div class="nc"><b>L2 orderbook unavailable</b><span class="how">${esc(dm.err)}</span></div>` : '<div class="muted small">Reading live L2 orderbook depth…</div>';
  if (!dd.ok) return `<div class="nc"><b>L2 orderbook unavailable</b><span class="how">${esc(dd.error || "no reason given")}</span></div>${src("Hyperliquid public l2Book", dm.at, dm.cached)}`;
  const an = dd.analytics || {}, imp = Array.isArray(an.impact_table) ? an.impact_table : [];
  const obi = isNum(an.obi_5) ? an.obi_5 : null;
  const stats = `<div class="depth-strip">
    <span><span class="muted">Spread</span> <b class="num">${isNum(an.spread_bp) ? num(an.spread_bp, 2) + " bp" : DASH}</b></span>
    <span><span class="muted">Micro-price</span> <b class="num">${px(an.micro_price)}</b></span>
    <span><span class="muted">OBI (Top 5)</span> <b class="num ${obi > 0.15 ? "up" : obi < -0.15 ? "down" : ""}">${isNum(obi) ? (obi >= 0 ? "+" : "") + num(obi * 100, 1) + "%" : DASH}</b></span>
    <span><span class="muted">Bid / Ask Depth</span> <b class="num">${kusd(an.bid_depth_usd)} / ${kusd(an.ask_depth_usd)}</b></span>
    <span><span class="muted">Kyle's λ</span> <b class="num">${isNum(an.kyle_lambda_bp_per_100k) ? num(an.kyle_lambda_bp_per_100k, 2) + " bp/$100k" : DASH}</b></span>
  </div>`;
  const impTbl = imp.length ? tbl([
    { h: "Notional", f: (r) => `<b>${kusd(r.size_usd)}</b>` },
    { h: "Buy Slip", n: 1, f: (r) => isNum(r.buy_slippage_bp) ? num(r.buy_slippage_bp, 2) + " bp" : DASH },
    { h: "Buy Fill", n: 1, f: (r) => isNum(r.buy_fill_pct) ? num(r.buy_fill_pct, 0) + "%" : DASH },
    { h: "Sell Slip", n: 1, f: (r) => isNum(r.sell_slippage_bp) ? num(r.sell_slippage_bp, 2) + " bp" : DASH },
    { h: "Sell Fill", n: 1, f: (r) => isNum(r.sell_fill_pct) ? num(r.sell_fill_pct, 0) + "%" : DASH },
  ], imp) : "";
  return `${stats}<div class="depth-host" data-depth-coin="${esc(c)}" style="height:${h}px"></div>${impTbl}${src(dd.source || "Hyperliquid public l2Book", dm.at, dm.cached)}`;
}

PAGES.terminal = {
  needs() {
    const c = UI.termCoin || "BTC";
    if (UI.edition === "terminal") return [["/api/overview"], ["/api/candles", { coin: c, interval: UI.interval }], ["/api/depth", { coin: c }]];
    const n = [["/api/overview"], ["/api/desk"], ["/api/runners"], ["/api/apex2"], ["/api/candles", { coin: c, interval: UI.interval }], ["/api/depth", { coin: c }], ["/api/shocks"]];
    if (UI.money === "testnet") n.push(["/api/testnet/markets"]);
    return n;
  },
  render() {
    if (UI.edition === "terminal") return licensedChartPageHtml();
    const c = UI.termCoin || "BTC", A = acc(), Rk = riskOf(A), dk = D("/api/desk"), a2 = D("/api/apex2"), a2m = M("/api/apex2");
    const wl = _termWatchlist(A, dk, a2);
    const fills = A.ok ? (A.fills || []).filter((f) => f.coin === c) : [];
    const posList = A.ok && Array.isArray(A.open) ? A.open.filter((p) => p.coin === c || p.coin === c + " spot") : [];
    const lv = _coinLevels(c, A);
    lv._h = 390;
    const wlHtml = wl.map((w) => {
      const p = w.pos;
      const right = p ? `<span class="term-wl-px"><span class="small">${px(p.mark)}</span><span class="small">${susd(p.upnl)}</span></span>` : `<span class="term-wl-px"><span class="small muted">watch</span></span>`;
      return `<button class="term-wl-row${w.coin === c ? " on" : ""}" data-term-coin="${esc(w.coin)}"><span class="term-wl-sym">${w.held ? '<span class="term-wl-dot" title="Held"></span>' : ""}${esc(w.coin)}</span>${right}</button>`;
    }).join("");

    const arb = (a2 && a2.cross_venue_matrix && a2.cross_venue_matrix.spreads) || [];
    const arbMini = arb.length ? tbl([
      { h: "Coin", f: (x) => `<a href="#/coin/${encodeURIComponent(x.coin)}"><b>${esc(x.coin)}</b></a>` },
      { h: "Long → Short", f: (x) => `<span class="small soft">${esc(x.long_venue)} → ${esc(x.short_venue)}</span>` },
      { h: "Ann", n: 1, f: (x) => `<span class="arb-pos">${upct(x.ann_spread, 1)}</span>` },
    ], arb.slice(0, 6)) : '<div class="small muted">Single venue feed active — connect Binance/Bybit/OKX feeds to rank cross-venue spreads.</div>';

    const blotterTabs = [["positions", "Open Positions"], ["fills", "Recent Fills"], ["arb", "Venue Arbitrage"], ["mm", "Intafaced MM"]];
    const btBar = `<div class="chips" role="group">${blotterTabs.map(([k, lbl]) => `<button data-term-tab="${k}" class="${UI.termTab === k ? "on" : ""}" aria-pressed="${UI.termTab === k}">${lbl}</button>`).join("")}</div>`;
    let btBody = "";
    if (UI.termTab === "fills") {
      btBody = tbl([
        { h: "Time", f: (f) => when(f.t) },
        { h: "Coin", f: (f) => `<a href="#/coin/${encodeURIComponent(f.coin)}"><b>${esc(f.coin)}</b></a>` },
        { h: "Side", f: (f) => sidePill(f.side) },
        { h: "Size", n: 1, f: (f) => qty(f.qty) },
        { h: "Price", n: 1, f: (f) => px(f.px) },
        { h: "Realised", n: 1, f: (f) => susd(f.pnl) },
      ], ((A.ok && A.fills) || []).slice(0, 20), { empty: "No fills in this read." });
    } else if (UI.termTab === "arb") {
      btBody = arbMatrixTable(a2);
    } else if (UI.termTab === "mm") {
      btBody = intafacedMmTable(a2);
    } else {
      btBody = tbl([
        { h: "Coin", f: (p) => `<button class="ghost small" data-term-coin="${esc(String(p.coin).replace(/ spot$/, ""))}">${esc(p.coin)}</button>` },
        { h: "Side", f: (p) => sidePill(p.side) },
        { h: "Value", n: 1, f: (p) => kusd(p.value) },
        { h: "Entry", n: 1, f: (p) => px(p.entry) },
        { h: "Mark", n: 1, f: (p) => px(p.mark) },
        { h: "P&L", n: 1, f: (p) => susd(p.upnl) },
      ], ((A.ok && A.open) || []).slice(0, 25), { empty: "No open positions." });
    }

    const brand = (a2 && a2.brand) || {};
    return pageExplainerHtml("terminal") + instrumentHeaderHtml(c) + `<div class="term-shell">
      <aside class="term-pane">
        <h2>Watchlist <span class="small muted">${wl.length}</span></h2>
        <div class="term-wl">${wlHtml}</div>
      </aside>
      <section class="term-pane">
        <h2><span>${esc(c)} · Pro Chart</span><span class="aside"><a href="#/coin/${encodeURIComponent(c)}">Full coin view ›</a></span></h2>
        ${priceHtml(c, fills, lv)}
        <h2 style="margin-top:6px"><span>${esc(c)} · Live L2 Depth & Impact</span><span class="small muted">Real orderbook walk</span></h2>
        ${depthHtml(c, 190)}
      </section>
      <aside class="term-pane term-right">
        <h2>Desk Telemetry <span class="mm-badge">${esc(moneyWord())}</span></h2>
        ${line("Net asset value", A.ok ? `<b>${eqv(A.equity)}</b>` : DASH)}
        ${line("24 h P&L", A.ok && isNum(A.day) ? susd(A.day) : DASH)}
        ${line("Gross / Net", isNum(Rk.gx) ? `${num(Rk.gx, 2)}x · ${kusd(Rk.net)}` : DASH)}
        ${gauge("Drawdown", Rk.dd, Rk.ddLimit, (v) => upct(v))}
        <h2 style="margin-top:6px">Selected: ${esc(c)}</h2>
        ${posList.length ? posList.map((p) => `${line("Side / Size", `${sidePill(p.side)} ${qty(p.qty)}`)}${line("Entry / Mark", `${px(p.entry)} / ${px(p.mark)}`)}${line("Open P&L", susd(p.upnl))}`).join("") : '<div class="small muted">No open position on this coin.</div>'}
        <h2 style="margin-top:6px">Venue Arbitrage <a href="#/markets/arb" class="small">All ›</a></h2>
        ${arbMini}
        ${brand.organization ? `<div class="small muted" style="margin-top:4px">${esc(brand.organization)} · ${esc(brand.edition || "")}</div>` : ""}
      </aside>
    </div>
    <section class="card full"><h2>Institutional Blotter <span class="aside">${src("Unified Terminal", a2m.at, a2m.cached)}</span></h2>${btBar}${btBody}</section>${liveTrackingOnlyHtml()}`;
  },
};

/* ---- Wave 39-C edition workspaces: APEX INTAFACED (#/intafaced) and APEX TERMINAL (#/licensed, /algos, /costs). Both are drawn by
   edition_studio.js from market snapshots; their planners are models on this device and send nothing. */
const STUDIO_MISSING = '<div class="card"><div class="small muted">The edition studio (edition_studio.js) is not loaded on this page.</div></div>';
PAGES.intafaced = {
  needs() { return VIEWER ? [["/api/overview"]] : [["/api/overview"], ["/api/services"], ["/api/venues/connectivity"]]; },
  render(R) {
    const S = fosStudio();
    if (!S) return STUDIO_MISSING;
    const p = fosPayload();
    UI.fosState.payload = p;
    return pageGuideHtml(R) + S.renderIntafacedDeskHtml(p, { viewer: VIEWER, mm: UI.fosState.mm });
  },
};
function licensedPageHtml(R, tab) {
  const S = fosStudio();
  if (!S) return STUDIO_MISSING;
  const p = fosPayload();
  UI.fosState.payload = p;
  return pageGuideHtml(R) + S.renderLicensedTerminalHtml(p, { tab, algo: UI.fosState.algo, aum: UI.fosState.aum });
}
PAGES.licensed = {
  needs() { return [["/api/overview"]]; },              // the IP firewall: the licensed hub reads the public overview only
  render(R) { return licensedPageHtml(R, R.tab || "overview"); },
};
// The licensed Pro chart: public candles and L2 depth for a fixed watchlist. No account figure, fill, entry or stop level, blotter or
// internal tracking panel is drawn (the IP firewall), and the chart gets no fills or levels either (mountCharts).
function licensedChartPageHtml() {
  const c = UI.termCoin || "BTC";
  const lv = Object.assign([], { _h: 390 });
  // Prices are filled in place from the live public stream (refreshTermWatchlist), so a tick never redraws the chart page.
  const wl = TERM_DEFAULT_COINS.map((coin) => `<button class="term-wl-row${coin === c ? " on" : ""}" data-term-coin="${esc(coin)}"><span class="term-wl-sym">${esc(coin)}</span><span class="term-wl-px" data-term-px="${esc(coin)}"><span class="small num" data-term-mid="1">–</span><span class="small num" data-term-ch="1"></span></span></button>`).join("");
  return pageGuideHtml({ sec: "terminal", tab: null }) + instrumentHeaderHtml(c) + `<div class="term-shell">
      <aside class="term-pane"><h2>Watchlist <span class="small muted">${TERM_DEFAULT_COINS.length}</span></h2><div class="term-wl">${wl}</div></aside>
      <section class="term-pane">
        <h2><span>${esc(c)} · Pro Chart</span><span class="aside small muted">Licensed · public market data</span></h2>
        ${priceHtml(c, [], lv)}
        <h2 style="margin-top:6px"><span>${esc(c)} · Live L2 Depth & Impact</span><span class="small muted">Public order book</span></h2>
        ${depthHtml(c, 190)}
      </section>
      <aside class="term-pane term-right">
        <h2>Plan the execution</h2>
        <p class="fos-licensed-note">Size a parent order for ${esc(c)} in the execution-algo workbench (TWAP, VWAP, IS, POV, Iceberg, SOR) and see its schedule and estimated saving before you trade.</p>
        <div class="toolbar"><a class="button ghost small" href="#/licensed/algos">Execution algos ›</a><a class="button ghost small" href="#/licensed/costs">Cost &amp; netting ›</a></div>
        <p class="small muted">Read-only: the licensed terminal never places, cancels or routes an order.</p>
      </aside>
    </div>`;
}
// The licensed watchlist's live public mid and 24 h change (the public mid against the public prevDayPx), written in place after every
// draw and every live frame. A coin with no public print keeps its dash.
function refreshTermWatchlist() {
  if (typeof document === "undefined" || !view || typeof view.querySelectorAll !== "function") return;
  const cells = $$("[data-term-px]", view);
  if (!cells.length) return;
  const st = liveSnap() || {}, mids = publicOf(st.mids), ctx = publicOf(st.ctx);
  for (const cell of cells) {
    const coin = cell.getAttribute("data-term-px"), mid = mids[coin], prev = ctx[coin] && ctx[coin].prev;
    const midEl = cell.querySelector("[data-term-mid]"), chEl = cell.querySelector("[data-term-ch]");
    const midTxt = isNum(mid) ? px(mid).replace(/<[^>]+>/g, "") : "–";
    if (midEl && midEl.textContent !== midTxt) midEl.textContent = midTxt;
    const ch = isNum(mid) && isNum(prev) && prev > 0 ? mid / prev - 1 : null;
    const chTxt = isNum(ch) ? `${ch > 0 ? "+" : ch < 0 ? "−" : ""}${Math.abs(ch * 100).toFixed(2)}%` : "";
    if (chEl && chEl.textContent !== chTxt) { chEl.textContent = chTxt; chEl.className = `small num${isNum(ch) ? (ch > 0 ? " up" : ch < 0 ? " down" : "") : ""}`; }
  }
}
// Licensed Markets: the live 24h movers (live.js adds them at the top of this page) and public market context; nothing about our book.
function licensedMarketsHtml(R) {
  const body = R.tab === "outcomes"
    ? `<div class="row"><section class="card">${nc("Polymarket and Kalshi", "Prediction and weather market prices appear here once a public feed is connected; nothing is estimated in their place.")}</section>
        <section class="card"><h2>Settlement and spreads</h2><div class="small muted">Contract prices, bid/ask spreads and settlement dates, read from public market data only.</div></section></div>`
    : `<div class="row"><section class="card full"><h2>Market context</h2><div class="small muted">Live 24h movers and realised volatility from the public Hyperliquid mainnet tape (live stream, updated every few seconds). Open a coin on the Pro chart for candles, overlays and L2 depth.</div>
        <div class="toolbar" style="margin-top:8px"><a class="button ghost small" href="#/terminal">Pro chart &amp; depth ›</a><a class="button ghost small" href="#/markets/options">Vol surface ›</a></div></section></div>`;
  return pageGuideHtml(R) + body;
}

function arbMatrixTable(a2) {
  const xm = a2 && a2.cross_venue_matrix;
  if (!xm || xm.error) return `<div class="err">Cross-venue matrix unavailable: ${esc((xm && xm.error) || "not in this read")}</div>`;
  const sp = Array.isArray(xm.spreads) ? xm.spreads : [];
  return tbl([
    { h: "Coin", f: (r) => `<a href="#/coin/${encodeURIComponent(r.coin)}"><b>${esc(r.coin)}</b></a>` },
    { h: "Long Venue", f: (r) => `${pill(r.long_venue, "long")} <span class="small num">${upct(r.long_ann, 1)}</span>` },
    { h: "Short Venue", f: (r) => `${pill(r.short_venue, "short")} <span class="small num">${upct(r.short_ann, 1)}</span>` },
    { h: "Ann. Spread", n: 1, f: (r) => `<span class="arb-pos">${upct(r.ann_spread, 1)}</span>` },
    { h: "RT Cost", n: 1, f: (r) => `${num(r.rt_cost_bp, 1)} bp` },
    { h: "Breakeven", n: 1, f: (r) => isNum(r.breakeven_days) ? `${num(r.breakeven_days, 1)} d` : DASH },
  ], sp, { empty: "Need at least 2 recorded venue funding feeds (or Hyperliquid predictedFundings with Binance rates) to compute cross-venue spreads." });
}

function arbMatrixHtml() {
  const a2 = D("/api/apex2"), a2m = M("/api/apex2");
  if (!a2) return `<div class="card">${failNote("/api/apex2", null, "the cross-venue matrix")}</div>`;
  const xm = a2.cross_venue_matrix || {};
  const vRows = Array.isArray(xm.venues) ? xm.venues : [];
  const hlTop = Array.isArray(xm.hl_funding_leaders) ? xm.hl_funding_leaders : [];
  return `<div class="row"><section class="card full"><h2>Cross-Venue Annualised Funding & Arbitrage Matrix <span class="aside">${pill(`${(xm.connected_venues || []).length} feeds active`, (xm.connected_venues || []).length >= 2 ? "ok" : "warn")} ${src(xm.source || "data/venues/funding", tms(xm.at) || a2m.at, a2m.cached)}</span></h2>
    <span class="small muted">${esc(xm.clock_rule || "Every venue annualised on its own interval clock.")} Read-only scanner: no orders are placed from this view.</span>
    ${arbMatrixTable(a2)}</section></div>
    <div class="row"><section class="card wide"><h2>Multi-Venue Feed & Order-Path Readiness</h2>${tbl([
      { h: "Venue", f: (v) => `<b>${esc(v.label)}</b>` },
      { h: "Feed", f: (v) => v.connected ? pill(`${v.coins} coins`, "ok") : v.has_data ? pill(`${v.coins} coins (stale)`, "warn") : pill("not connected") },
      { h: "Interval", n: 1, f: (v) => isNum(v.default_interval_h) ? `${v.default_interval_h} h` : DASH },
      { h: "Taker / Maker", n: 1, f: (v) => `${num(v.taker_bp, 1)} / ${num(v.maker_bp, 1)} bp` },
      { h: "Order path", f: (v) => pill(v.order_path || "none", v.order_path === "live" ? "ok" : "") },
    ], vRows)}</section>
    <section class="card"><h2>Hyperliquid Funding Leaders (Annualised)</h2>${tbl([
      { h: "Coin", f: (r) => `<a href="#/coin/${encodeURIComponent(r.coin)}"><b>${esc(r.coin)}</b></a>` },
      { h: "Ann. Rate", n: 1, f: (r) => pct(r.ann, 1) },
      { h: "Interval", n: 1, f: (r) => `${num(r.interval_h, 0)} h` },
    ], hlTop.slice(0, 12), { empty: "No Hyperliquid funding snapshots recorded yet." })}</section></div>`;
}

function intafacedMmTable(a2) {
  const mm = a2 && a2.intafaced_mm;
  if (!mm || mm.error) return `<div class="err">Intafaced MM status unavailable: ${esc((mm && mm.error) || "not in this read")}</div>`;
  return tbl([
    { h: "Engine Module", f: (m) => `<b>${esc(m.label)}</b>` },
    { h: "File", f: (m) => `<code>${esc(m.path)}</code>` },
    { h: "Status", f: (m) => m.present ? pill("ready", "ok") : pill("missing", "bad") },
    { h: "Function", f: (m) => `<span class="small soft">${esc(m.role)}</span>` },
  ], mm.modules || []);
}

function intafacedDeskHtml() {
  const a2 = D("/api/apex2"), a2m = M("/api/apex2");
  if (!a2) return `<div class="card">${failNote("/api/apex2", null, "the Intafaced market-maker desk")}</div>`;
  const mm = a2.intafaced_mm || {};
  const env = mm.pilot_envelope || {};
  return `<div class="row"><section class="card full"><h2>Intafaced Exchange House Market-Maker Desk <span class="aside"><span class="mm-badge">${num(mm.ready_modules, 0)} / ${num(mm.total_modules, 0)} core engines ready</span> ${pill(mm.adapter_status || "staged", "info")}</span></h2>
    <p class="small soft">${esc(mm.adapter_boundary || "Decoupled adapter boundary.")}</p>
    ${intafacedMmTable(a2)}
    ${src("APEX MM & Multi-Venue OMS Spine", tms(mm.at) || a2m.at, a2m.cached)}</section></div>
    <div class="row"><section class="card"><h2>Current Risk Envelope (Pilot & House Guardrails)</h2>
      ${line("Hard capital cap", usd(env.hard_cap_usd, 0))}
      ${line("Max gross leverage", isNum(env.max_gross) ? num(env.max_gross, 1) + "x" : DASH)}
      ${line("Per-coin cap", upct(env.max_coin, 1))}
      ${line("Real margin ceiling", upct(env.margin_max, 0))}
      <span class="small muted">Enforced by apex/live/mainnet.py, apex/desk/venue_spine.py, and 24 audit switches in oms_switches.py.</span></section>
    <section class="card"><h2>Client Flow & Inventory Hedging (Staged)</h2>
      ${nc("Intafaced Exchange live venue adapter", "Once the separate-repo Intafaced adapter connects through MultiVenueAdapter, this desk streams net client exposure, house quotes, external venue hedges, insurance fund reserves, and spread capture.")}</section></div>`;
}

function portHeatmapHtml(pa) {
  if (!pa || pa.error || !pa.primary) return '<div class="small muted">Not enough forward daily records yet to compute institutional portfolio metrics.</div>';
  const b = (pa.books || {})[pa.primary] || {}, m = b.metrics || {}, rows = b.monthly || [];
  const kpis = `<div class="port-grid">
    ${kpi(tip("CAGR", "Compounded annual growth rate over recorded forward days."), pct(m.cagr, 1), `${num(m.days, 0)} days`)}
    ${kpi(tip("Sharpe", "Annualised return divided by annualised volatility."), num(m.sharpe, 2), `Sortino ${num(m.sortino, 2)}`)}
    ${kpi(tip("Calmar", "CAGR divided by absolute maximum drawdown."), num(m.calmar, 2), `Max DD ${pct(m.max_dd, 2)}`)}
    ${kpi(tip("VaR / CVaR 95%", "Historical 5th-percentile daily loss and expected tail loss."), pct(m.var_95, 2), `CVaR ${pct(m.cvar_95, 2)} · Win ${upct(m.win_rate, 0)}`)}
  </div>`;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const hm = rows.length ? `<div class="tw"><table class="hm-tbl"><thead><tr><th>Year</th>${months.map((x) => `<th class="n">${x}</th>`).join("")}<th class="n">YTD</th></tr></thead><tbody>${rows.map((r) => {
    const ms = r.months || {};
    const cells = months.map((_, i) => {
      const v = ms[String(i + 1)] ?? ms[i + 1];
      const cls = !isNum(v) ? "" : v > 0.02 ? "hm-hi" : v > 0 ? "hm-up" : v < -0.02 ? "hm-lo" : v < 0 ? "hm-dn" : "";
      return `<td class="n ${cls}">${isNum(v) ? pct(v, 1) : DASH}</td>`;
    }).join("");
    return `<tr><td><b>${esc(r.year)}</b></td>${cells}<td class="n"><b>${pct(r.ytd, 1)}</b></td></tr>`;
  }).join("")}</tbody></table></div>` : "";
  return `${kpis}${hm}<span class="small muted">Computed from primary forward book <code>${esc(pa.primary)}</code> via <code>apex/app/analytics_pro.py</code> (read-only).</span>`;
}

function licensingHtml() {
  const a2 = D("/api/apex2"), a2m = M("/api/apex2");
  if (!a2) return `<div class="card">${failNote("/api/apex2", null, "the LP & licensing view")}</div>`;
  const br = a2.brand || {}, pa = a2.port_analytics || {};
  const tiers = Array.isArray(br.editions_catalog) ? br.editions_catalog : [];
  return `<div id="fv-client-suite" class="fv-panel-host" data-v31-client-room="1"></div>
    <details class="ic-more-drawer" style="margin-top:14px"><summary><b>Full Institutional Analytics, Monthly Heatmap &amp; Evidence-to-Size Governor</b></summary>
      <div style="margin-top:14px;display:flex;flex-direction:column;gap:14px">
        <div class="row"><section class="card full"><div id="fv-investor-roi" class="fv-panel-host"></div></section></div>
        <div class="row"><section class="card full"><h2>Institutional Portfolio Analytics &amp; Monthly Return Heatmap <span class="aside">${src("analytics_pro.py", tms(pa.at) || a2m.at, a2m.cached)}</span></h2>${portHeatmapHtml(pa)}</section></div>
        <div class="row"><section class="card full"><h2>Commercial Edition Tiers</h2><div class="tier-grid">${tiers.map((t) => `<div class="tier-card"><div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><h3>${esc(t.tier)}</h3>${pill(t.status || "Ready", t.status === "Active Core" ? "ok" : "info")}</div><div class="small muted">${esc(t.audience)}</div><ul>${(t.capabilities || []).map((c) => `<li>${esc(c)}</li>`).join("")}</ul></div>`).join("")}</div></section></div>
        <div class="row"><section class="card full"><h2>Evidence-to-size governor (Live Capital Discipline)</h2>${evidenceSizingHtml(a2, a2m)}</section></div>
      </div>
    </details>`;
}

function mountCharts() {
  if (typeof window === "undefined") return;
  const licensed = UI.edition === "terminal";                 // the licensed edition's chart never carries our fills or levels
  const A = licensed ? { ok: false } : acc();
  if (window.ApexChart) {
    for (const host of $$(".tv-host", view)) {
      const coin = host.dataset.chartCoin, iv = host.dataset.chartIv || UI.interval, h = Number(host.dataset.chartH) || 340;
      const cd = D("/api/candles", { coin, interval: iv });
      if (!cd || !cd.ok || !Array.isArray(cd.candles)) continue;
      const fills = (A.ok && Array.isArray(A.fills) ? A.fills : []).filter((f) => f.coin === coin).map((f) => ({ t: tms(f.t), px: f.px, side: f.side, qty: f.qty }));
      const levels = licensed ? [] : _coinLevels(coin, A);
      // Wave 40-E: a refresh that changed nothing the chart draws (same candles, overlays, height, fills and levels) keeps the live
      // chart, its zoom and its hover; only a real change remounts it.
      const last = cd.candles[cd.candles.length - 1];
      const key = [coin, iv, h, cd.candles.length, last ? last.join(",") : "", JSON.stringify(UI.overlays || {}), fills.length,
        fills.length ? fills[fills.length - 1].t : "", levels.map((l) => l.label + l.px).join("|")].join("~");
      if (host.__chartCandles === cd.candles && host.__chartKey === key && host.firstChild) continue;
      host.__chartCandles = cd.candles;
      host.__chartKey = key;
      window.ApexChart.mount(host, { coin, interval: iv, candles: cd.candles, fills, levels, overlays: UI.overlays || {}, height: h });
    }
  }
  if (window.ApexDepth) {
    for (const host of $$(".depth-host", view)) {
      const coin = host.dataset.depthCoin;
      const dd = D("/api/depth", { coin });
      if (!dd || !dd.ok || !Array.isArray(dd.bids) || !Array.isArray(dd.asks)) continue;
      if (host.__dd === dd && host.__d) continue;                // the same read: nothing to redraw
      host.__dd = dd;
      const data = { bids: dd.bids, asks: dd.asks, analytics: dd.analytics };
      // One depth instance per host: updated in place, never mounted twice (depth.js also clears any canvas left in the host).
      if (host.__d && typeof host.__d.update === "function") host.__d.update(data);
      else host.__d = window.ApexDepth.mount(host, { data });
    }
  }
}

const WOW_CTRLS = { ticker: null, constellation: null, riskDial: null, regimeRibbon: null, waterfall: null, liqMagnet: null, admin: null, arsenal: null, options: null, predictions: null, cockpitVenueHub: null, treasuryVenueHub: null, fvEquity: null, fvAlloc: null, fvFunnel: null, fvProof: null, fvTotal12: null, fvFlash: null, fvStacksTotal12: null, fvStacksFlash: null };

function workspaceBarHtml() {
  if (typeof window === "undefined" || !window.ApexWidgets || typeof window.ApexWidgets.renderWorkspaceBar !== "function") return "";
  const ck = D("/api/cockpit");
  const presets = (ck && Array.isArray(ck.workspaces) && ck.workspaces.length) ? ck.workspaces : window.ApexWidgets.DEFAULT_WORKSPACES;
  return window.ApexWidgets.renderWorkspaceBar(presets, UI.workspace, { label: "APEX Institutional Workspaces" });
}

function briefCardHtml(compact, opts) {
  const ck = D("/api/cockpit"), ckm = M("/api/cockpit");
  if (!ck || !ck.brief) return compact ? "" : failNote("/api/cockpit", null, "the executive desk brief");
  if (typeof window !== "undefined" && window.ApexCockpit && typeof window.ApexCockpit.renderPlainEnglishBrief === "function") {
    return window.ApexCockpit.renderPlainEnglishBrief(ck.brief, {
      title: compact ? "5-Second Executive Desk Brief" : "Plain-English Institutional Desk Brief",
      glossaryOpen: false,
      strip: opts && opts.strip === false ? false : undefined,
    });
  }
  const b = ck.brief;
  return `<section class="card full"><h2>5-Second Executive Desk Brief <span class="aside">${pill("Grade " + (b.health_grade || "–"), b.status_tone || "")} ${src("Cockpit narrator", ckm.at, ckm.cached)}</span></h2>
    <p class="small soft"><b>${esc(b.headline || "")}</b></p>
    ${Array.isArray(b.bullets) ? `<ul class="small muted">${b.bullets.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : ""}</section>`;
}

function grandMainHeroHtml() {
  const ck = D("/api/cockpit"), gm = ck && ck.grand_main_stack;
  if (gm && gm.provenance_tier === "LOAD_ERROR") {
    return `<section class="card full" data-gm-hero="1"><h2>Best Stack of Everything · Wave 20 Grand All-Waves Super-Stack <span class="aside">${pill("PAPER SHADOW · LOAD ERROR", "warn")}</span></h2>
      <span class="small soft">Unable to read on-disk state under <code>state/paper/grand_main_stack/</code> (fail-closed; never fabricated).</span></section>`;
  }
  if (!gm || (!gm.summary_present && !gm.forward_active)) {
    return `<section class="card full" data-gm-hero="1"><h2>Best Stack of Everything · Wave 20 Grand All-Waves Super-Stack <span class="aside">${pill("PAPER SHADOW · NOT INITIALIZED", "warn")}</span></h2>
      <span class="small soft">No on-disk state found under <code>state/paper/grand_main_stack/</code> yet (never fabricated). Enable <code>state/paper/grand_main_stack/ENABLED</code> and run <code>python -m apex.fund.grand_main_live_shadow</code> to start live realistic paper shadow ticks.</span></section>`;
  }
  const ft = gm.forward_tick || {}, vs = gm.verified_study || {}, hy = gm.sleeve_hygiene || {};
  const liveBadge = gm.forward_active
    ? pill(isNum(ft.ledger_entries) && ft.ledger_entries > 0 ? `LIVE REALISTIC PAPER · Tick #${ft.ledger_entries}` : "LIVE REALISTIC PAPER", "ok")
    : (gm.enabled ? pill("PAPER SHADOW ENABLED · AWAITING TICK", "warn") : pill("SIMULATED STUDY · SHADOW OFF", "warn"));
  const ledgerBadge = ft.ledger_valid === true
    ? pill(isNum(ft.ledger_entries) ? `Ledger VALID (${ft.ledger_entries})` : "Ledger VALID", "ok")
    : pill("Ledger unverified", "warn");
  const navStr = ft.all_exchanges_nav_usd || vs.ending_nav_usd;
  const navNum = (navStr !== null && navStr !== undefined && navStr !== "") ? Number(navStr) : NaN;
  const navDisp = Number.isFinite(navNum) ? `$${navNum.toLocaleString("en-US", { maximumFractionDigits: 0 })}` : DASH;
  const cagrDisp = isNum(vs.cagr_pct) ? `${vs.cagr_pct >= 0 ? "+" : ""}${vs.cagr_pct.toFixed(2)}%` : DASH;
  const liftDisp = isNum(vs.w20_cagr_delta_pp) ? ` · ${vs.w20_cagr_delta_pp >= 0 ? "+" : ""}${vs.w20_cagr_delta_pp.toFixed(2)} pp vs W19` : "";
  const srDisp = isNum(vs.sharpe) ? `SR ${vs.sharpe.toFixed(2)}` : DASH;
  const ddDisp = isNum(vs.max_dd_pct) ? `MaxDD -${vs.max_dd_pct.toFixed(2)}%` : DASH;
  const enbDisp = isNum(vs.avg_enb) ? `ENB ${vs.avg_enb.toFixed(2)}` : "";
  const oosDisp = isNum(vs.oos_cagr_pct) ? `4-Fold OOS ${vs.oos_cagr_pct >= 0 ? "+" : ""}${vs.oos_cagr_pct.toFixed(1)}%` : "";
  const hlCagr = isNum(vs.hl_only_cagr_pct) ? `${vs.hl_only_cagr_pct >= 0 ? "+" : ""}${vs.hl_only_cagr_pct.toFixed(2)}%` : DASH;
  const hlNavNum = (ft.hl_only_nav_usd !== null && ft.hl_only_nav_usd !== undefined && ft.hl_only_nav_usd !== "") ? Number(ft.hl_only_nav_usd) : NaN;
  const hlSubParts = [];
  if (isNum(vs.hl_only_eligible_sleeves)) hlSubParts.push(`${vs.hl_only_eligible_sleeves} HL sleeves · 0 Binance`);
  if (Number.isFinite(hlNavNum)) hlSubParts.push(`NAV $${hlNavNum.toLocaleString("en-US", { maximumFractionDigits: 0 })}`);
  const hlSub = hlSubParts.length ? hlSubParts.join(" · ") : "Pure Hyperliquid paper book";
  const targets = Array.isArray(gm.live_target_sleeves) ? gm.live_target_sleeves : [];
  const hlTargets = Array.isArray(gm.hl_only_target_sleeves) ? gm.hl_only_target_sleeves : [];
  const venues = Array.isArray(gm.venue_split_100k) ? gm.venue_split_100k : [];
  const ims = gm.independent_multi_stack || {};
  const net = ims.same_account_netting || {};
  const sleeveMeta = (id) => (typeof window !== "undefined" && window.ApexFrontier && typeof window.ApexFrontier.humanSleeveMeta === "function")
    ? window.ApexFrontier.humanSleeveMeta(id)
    : { title: String(id || "").replace(/_/g, " "), mechanism: "" };
  const tTbl = tbl([
    { h: "Active Strategy Engine", f: (r) => { const m = sleeveMeta(r.sleeve_id); return `<b>${esc(m.title)}</b>${m.mechanism ? `<div class="small muted">${esc(m.mechanism)}</div>` : ""}`; } },
    { h: "Target Weight", n: 1, f: (r) => `<b>${num(r.weight, 2)}x</b>` },
    { h: "Per $100k", n: 1, f: (r) => money(r.notional_per_100k_usd, 0) },
  ], targets.slice().sort((a, b) => Math.abs(b.weight || 0) - Math.abs(a.weight || 0)), { empty: "No active engines on this bar.", click: (r) => `data-inspect-sleeve="${esc(r.sleeve_id)}"` });
  const vTbl = tbl([
    { h: "Venue (Independent Margin)", f: (r) => `<b>${esc(r.label)}</b>` },
    { h: "Allocation", n: 1, f: (r) => `${num(r.share_pct, 1)}%` },
    { h: "Per $100k", n: 1, f: (r) => `<b>${money(r.usd_at_100k, 0)}</b>` },
    { h: "Status", f: (r) => pill(r.execution_status, /ACTIVE|LIVE|READY/i.test(String(r.execution_status || "")) ? "ok" : "") },
  ], venues, { empty: "Venue split unavailable." });
  const hlLine = hlTargets.length
    ? `<div class="small muted pro-only" style="margin-top:6px"><b>Pure Hyperliquid-Only live targets (${hlTargets.length}):</b> ${hlTargets.map((x) => `<span class="mono">${esc(x.sleeve_id)}</span> (${num(x.weight, 2)}x)`).join(" · ")}</div>`
    : "";
  const dateStart = vs.date_start || "";
  const dateEnd = ft.latest_bar_date || vs.date_end || "";
  const spanClause = (dateStart || dateEnd) ? `${esc(dateStart || DASH)}–${esc(dateEnd || DASH)}, ` : "";
  const hygieneClause = isNum(hy.total_sleeves)
    ? ` <b>Why only ${esc(String((isNum(hy.active_diamonds) ? hy.active_diamonds : 0) + (isNum(hy.active_diversifiers) ? hy.active_diversifiers : 0)))} of ${esc(String(hy.total_sleeves))} sleeves deploy capital:</b> weak or fee-losing strategies are held at 0% weight automatically.`
    : "";
  const arsenalBtnLabel = isNum(hy.total_sleeves) ? `Full Strategy Library (${esc(String(hy.total_sleeves))}) ›` : "Full Strategy Library ›";
  const gmMode = UI.heroMode || "real_pc";
  const modeExtra = gmMode === "omnibus_82"
    ? `<div id="fv-stacks-frontier" class="fv-panel-host" style="margin-top:10px"></div><div class="pro-only">${omnibusDetailHtml(gm)}</div>`
    : gmMode === "total_12pillar"
      ? `<div id="fv-stacks-radar" class="fv-panel-host" style="margin-top:10px"></div><div id="fv-stacks-total12" class="fv-panel-host pro-only" style="margin-top:10px"></div><div id="fv-stacks-flashloan" class="fv-panel-host pro-only" style="margin-top:10px"></div>`
      : `<div id="fv-stacks-board" class="fv-panel-host" style="margin-top:10px"></div>`;
  const netCompTxt = isNum(net.netting_compression_pct) ? `-${net.netting_compression_pct.toFixed(1)}%` : DASH;
  const netSubTxt = isNum(net.gross_leverage_unnetted)
    ? `${net.gross_leverage_unnetted.toFixed(2)}x → ${net.net_leverage_market.toFixed(2)}x net · +$${Number(net.annual_fee_saved_usd || 0).toLocaleString("en-US", { maximumFractionDigits: 0 })}/yr saved`
    : "Opposing legs netted internally";
  return `<section class="card full" data-gm-hero="1" data-active-hero-mode="${esc(gmMode)}">
    <h2>APEX Alpha Engines · 6 Independent Same-Account Stacks <span class="aside">${liveBadge} <span class="pro-only">${pill("PAPER_SHADOW_ONLY · 0 Real Orders", "info")} ${ledgerBadge}</span></span></h2>
    ${heroModeSwitcherHtml(gm)}
    <span class="small soft">Six uncorrelated systematic pods running independently on one account with pre-execution netting, no-mid-fill realistic costs, and ≤80% per-venue margin caps (${spanClause}real spreads &amp; funding).${hygieneClause}</span>
    <section class="kpis" style="margin-top:10px">
      ${kpi("Simulated Annual Return (Study)", esc(cagrDisp), `Paper NAV ${esc(navDisp)} · Pure HL ${esc(hlCagr)}`)}
      ${kpi("Risk-Adjusted Quality", esc(srDisp), `${esc(ddDisp)}${oosDisp ? " · " + esc(oosDisp) : ""}`)}
      ${kpi("Same-Account Netting", esc(netCompTxt), esc(netSubTxt))}
      ${kpi("Active Core Engines", `${targets.length} active`, `${esc(ft.regime || "Normal")} regime · Bar ${esc(ft.latest_bar_date || DASH)}`)}
    </section>
    ${modeExtra}
    <div class="row wow-two-col" style="margin-top:14px">
      <div><h3 class="small" style="margin:0 0 8px;color:#cfd4dc">Active Deployed Engines (click any row for details)</h3>${tTbl}${hlLine}</div>
      <div><h3 class="small" style="margin:0 0 8px;color:#cfd4dc">Capital Allocation by Venue</h3>${vTbl}</div>
    </div>
    <div class="toolbar" style="margin-top:10px"><a class="button ghost small" href="#/strategies/predictions">Live Signals &amp; Spreads ›</a> <a class="button ghost small" href="#/strategies/arsenal">${arsenalBtnLabel}</a> <a class="button ghost small" href="#/treasury/venues">4-Layer Venue Hub ›</a> ${guardedLink("#/treasury/golive", "Go Live Setup ›", 'class="button ghost small"')}</div>
  </section>`;
}

// Wave 41-F: the cockpit_viz.js 3-second strip, drawn once at the top of #/home/cockpit (workspace, stack readiness, engines, provenance).
function cockpitStripHtml(ck) {
  if (typeof window === "undefined" || !window.ApexCockpit || typeof window.ApexCockpit.renderCockpitStrip !== "function") return "";
  const gm = (ck && ck.grand_main_stack) || {};
  const fe = frontierEnginesForEdition();
  const ws = (UI.workspace && String(UI.workspace)) || "Grand Main Cockpit";
  try {
    return window.ApexCockpit.renderCockpitStrip((ck && ck.brief) || {}, {
      workspace: ws.replace(/_/g, " "),
      bookStatus: gm.forward_active ? "PAPER_SHADOW_FORWARD" : gm.summary_present ? "OFFLINE_SUMMARY_PREVIEW" : "",
      activeEngines: fe && isNum(fe.engines_verified) ? fe.engines_verified : undefined,
      dataOrigin: (ck && ck.brief && ck.brief.data_origin) || undefined,
    });
  } catch (e) { return ""; }
}

function cockpitHtml() {
  const ck = D("/api/cockpit"), ckm = M("/api/cockpit");
  if (!ck) return `<div class="card">${failNote("/api/cockpit", null, "the visual intelligence cockpit")}</div>`;
  const ckStrip = cockpitStripHtml(ck);
  const wsBar = workspaceBarHtml();
  const gl = Array.isArray(ck.glossary) ? ck.glossary : [];
  const glHtml = gl.length ? `<section class="card full"><details><summary><b>Institutional Glossary (${gl.length} plain-English terms)</b></summary>
    <div style="margin-top:8px">${gl.map((g) => line(`<b>${esc(g.term)}</b>`, `<span class="small soft">${esc(g.plain_english || g.definition || "")}</span>`)).join("")}</div></details></section>` : "";
  return `${ckStrip ? `<div class="row" data-fos-cockpit-strip-row="1">${ckStrip}</div>` : ""}${wsBar ? `<div class="row"><section class="card full wow-ws-card">${wsBar}</section></div>` : ""}
    <div class="row">${grandMainHeroHtml()}</div>
    <div class="row">${briefCardHtml(false, { strip: !ckStrip })}</div>
    <div class="row">
      <section class="card full"><h2>Multi-Venue Constellation · 3-Tier Execution Topology <span class="aside"><span class="small muted">Click any venue card to inspect 4-layer connectivity below</span> ${src("Venue network & funding topology", ckm.at, ckm.cached)}</span></h2>
        <div class="cockpit-canvas-wrap"><canvas id="ck-constellation" class="cockpit-canvas" width="980" height="490" aria-label="Multi-venue constellation 3-tier execution topology"></canvas></div></section>
    </div>
    <div class="row"><section class="card full arsenal-shell-card"><div id="cockpit-venue-hub" class="arsenal-host"></div></section></div>
    <div class="row wow-two-col">
      <section class="card"><h2>Portfolio Risk Dial & Crisis Survival <span class="aside">${pill(moneyWord(), "info")}</span></h2>
        <div class="cockpit-canvas-wrap"><canvas id="ck-risk-dial" class="cockpit-canvas" width="680" height="310" aria-label="Portfolio risk gauge dial and stress survival"></canvas></div></section>
      <section class="card"><h2>4-State Regime DNA & Strategy Sleeve Ribbon <span class="aside"><a href="#/strategies/studio">Open Simulation Studio ›</a></span></h2>
        <div class="cockpit-canvas-wrap"><canvas id="ck-regime-ribbon" class="cockpit-canvas" width="700" height="310" aria-label="4-state regime DNA ribbon and strategy sleeve risk budgets"></canvas></div></section>
    </div>
    ${glHtml ? `<div class="row">${glHtml}</div>` : ""}`;
}

function simStudioHtml() {
  const ss = D("/api/sim-studio");
  if (!ss) return `<div class="card">${failNote("/api/sim-studio", null, "the interactive simulation studio")}</div>`;
  return `<section class="card full sim-studio-shell"><div id="sim-studio-host" class="sim-studio-host"></div></section>`;
}

function arsenalHtml() {
  const ar = D("/api/arsenal");
  const organizer = strategyOrganizerHtml();
  const perfLedger = unifiedPerfLedgerHtml();
  const resurrection = resurrectionLabHtml();
  if (!ar) return `${organizer}${perfLedger}${resurrection}<div class="card">${failNote("/api/arsenal", null, "the complete strategy arsenal")}</div>`;
  return `${organizer}${perfLedger}${resurrection}<section class="card full arsenal-shell-card"><div id="arsenal-host" class="arsenal-host"></div></section>`;
}

function optionsSurfaceHtml() {
  const op = D("/api/options");
  if (!op) return `<div class="card">${failNote("/api/options", null, "the live SVI options surface")}</div>`;
  return `<section class="card full arsenal-shell-card"><div id="options-surface-host" class="arsenal-host"></div></section>`;
}

function predictionsHtml() {
  const pr = D("/api/predictions");
  if (!pr) return `<div class="card">${failNote("/api/predictions", null, "the live predictions and performance hub")}</div>`;
  return `<section class="card full arsenal-shell-card"><div id="predictions-host" class="arsenal-host"></div></section>`;
}

function parseDefconLevel(raw) {
  const s = String(raw || "").trim();
  if (!s) return null;
  const m = s.match(/DEFCON[_ ]?([1-5])(?![0-9])/i);
  return m ? Number(m[1]) : null;
}

function resolveWarRoomDefcon(mn, ov, ks) {
  const m = (mn && typeof mn === "object") ? mn : {};
  const o = (ov && typeof ov === "object") ? ov : {};
  const k = (ks && typeof ks === "object") ? ks : {};
  const iw = (o.intel_workbench && typeof o.intel_workbench === "object") ? o.intel_workbench : {};
  const sum = (o.intel_summary && typeof o.intel_summary === "object")
    ? o.intel_summary
    : ((iw.intel_summary && typeof iw.intel_summary === "object") ? iw.intel_summary : null);

  // 1. Mainnet execution safety posture
  const isFlatten = Boolean(m.flatten);
  const isHalt = Boolean(m.halt);
  const isArmed = Boolean(m.armed);
  const mnLevel = isFlatten ? 1 : (isHalt ? 3 : (isArmed ? 4 : 5));
  const mnState = isFlatten
    ? "MAINNET FLATTEN"
    : isHalt
      ? "MAINNET HALT"
      : isArmed
        ? "MAINNET ARMED"
        : "MAINNET SAFE LOCK";

  // 2. Market-Intel live DEFCON (strictly ignores simulated fixtures and stale snapshots)
  const intelLive = Boolean(sum && sum.present !== false && !sum.is_simulated && !sum.is_stale);
  let intelLevel = 5;
  if (intelLive) {
    const parsed = parseDefconLevel(sum.defcon)
      ?? parseDefconLevel(sum.defcon_level)
      ?? parseDefconLevel(sum.headline);
    if (parsed !== null) {
      intelLevel = parsed;
    } else if (String(sum.status || "").toUpperCase() === "CRIT") {
      intelLevel = 2;
    }
  }
  const INTEL_NAMES = { 1: "EMERGENCY", 2: "SEVERE", 3: "ELEVATED", 4: "GUARDED", 5: "CALM" };

  // 3. Alert Triage & active non-mainnet FLATTEN / live CRIT alerts
  const tr = (o.alert_triage && typeof o.alert_triage === "object")
    ? o.alert_triage
    : ((iw.alert_triage && typeof iw.alert_triage === "object") ? iw.alert_triage : shellTriage());
  const act = (tr && Array.isArray(tr.actionable_live))
    ? tr.actionable_live.filter((a) => a && !a.stale && !a.is_stale && !a.is_simulated)
    : [];
  const critRows = act.filter((a) => String(a.severity || "").toUpperCase() === "CRIT");
  const reportedCrit = (tr && isNum(tr.live_crit_count) && tr.live_crit_count > 0) ? Math.floor(tr.live_crit_count) : 0;
  const critCount = Math.max(critRows.length, reportedCrit);

  const flags = Array.isArray(o.flags) ? o.flags : [];
  const flagFlatten = flags.some((f) => {
    if (!f || typeof f !== "object" || f.is_simulated || f.is_stale || f.stale) return false;
    const r = String(f.runner || "").toLowerCase();
    return String(f.flag || "").toUpperCase() === "FLATTEN" && r !== "mainnet" && !r.endsWith("/mainnet");
  });
  const triageFlatten = act.some((a) => {
    if (String(a.scope || "").toLowerCase() === "mainnet") return false;
    return /\bFLATTEN\b/i.test(`${a.label || ""} ${a.summary || ""}`);
  });
  const ksNonMainnetFlatten = Object.entries(k).some(([name, v]) => {
    if (!v || typeof v !== "object") return false;
    const n = String(name || "").toLowerCase();
    return n !== "mainnet" && Boolean(v.flatten);
  });
  const hasRunnerFlatten = flagFlatten || triageFlatten || ksNonMainnetFlatten;
  const isTestnetFlatten = hasRunnerFlatten && (
    ksNonMainnetFlatten
    || act.some((a) => String(a.scope || "").toLowerCase() === "testnet" && /\bFLATTEN\b/i.test(`${a.label || ""} ${a.summary || ""}`))
    || flags.some((f) => f && String(f.flag || "").toUpperCase() === "FLATTEN" && String(f.runner || "").toLowerCase().includes("testnet"))
  );

  let triageLevel = 5;
  let triageReason = "";
  if (hasRunnerFlatten) {
    triageLevel = 2;
    triageReason = isTestnetFlatten ? "TESTNET FLATTEN" : "RUNNER FLATTEN";
  } else if (critCount > 0) {
    triageLevel = 2;
    triageReason = `${critCount} LIVE CRIT ALERT${critCount === 1 ? "" : "S"}`;
  }

  // 4. Reconcile: lowest DEFCON number (highest severity) wins, clearly labeling mainnet vs market-intel vs alert-triage
  const effLevel = Math.min(mnLevel, intelLevel, triageLevel);
  let defcon;
  if (mnLevel === effLevel && mnLevel < 5) {
    defcon = mnLevel === 1
      ? { level: 1, code: "DEFCON 1", label: "MAINNET FLATTEN ACTIVE", cls: "bad", source: "mainnet" }
      : mnLevel === 3
        ? { level: 3, code: "DEFCON 3", label: "MAINNET HALT ACTIVE", cls: "warn", source: "mainnet" }
        : { level: 4, code: "DEFCON 4", label: "MAINNET LIVE ARMED", cls: "warn", source: "mainnet" };
  } else if (intelLevel === effLevel && intelLevel < 5) {
    defcon = {
      level: intelLevel,
      code: `DEFCON ${intelLevel}`,
      label: `MARKET INTEL ${INTEL_NAMES[intelLevel] || "ALERT"} · ${mnState}`,
      cls: intelLevel <= 2 ? "bad" : "warn",
      source: "market-intel",
    };
  } else if (triageLevel === effLevel && triageLevel < 5) {
    defcon = {
      level: triageLevel,
      code: `DEFCON ${triageLevel}`,
      label: `${triageReason} · ${mnState}`,
      cls: "bad",
      source: "alert-triage",
    };
  } else {
    defcon = { level: 5, code: "DEFCON 5", label: "NOMINAL · SAFE LOCK", cls: "ok", source: "nominal" };
  }

  const extraTags = [];
  if (intelLevel <= 3 && defcon.source !== "market-intel") {
    extraTags.push({ text: `MARKET INTEL DEFCON ${intelLevel} (${INTEL_NAMES[intelLevel]})`, cls: "is-amber" });
  }
  if (hasRunnerFlatten && defcon.source !== "alert-triage") {
    extraTags.push({ text: isTestnetFlatten ? "TESTNET FLATTEN ACTIVE" : "RUNNER FLATTEN ACTIVE", cls: "is-amber" });
  } else if (critCount > 0 && defcon.source !== "alert-triage") {
    extraTags.push({ text: `${critCount} LIVE CRIT ALERT${critCount === 1 ? "" : "S"}`, cls: "is-amber" });
  }

  return { defcon, mnLevel, intelLevel, triageLevel, critCount, hasRunnerFlatten, extraTags };
}

function warRoomHtml() {
  const wr = D("/api/war-room"), wrm = M("/api/war-room");
  const dq = D("/api/ddq"), mn = D("/api/mainnet") || {}, a2 = D("/api/apex2") || {}, ks = D("/api/kill_status") || {}, ov = D("/api/overview") || {};
  if (!wr) return `<div class="card">${failNote("/api/war-room", null, "the executive war room")}</div>`;
  const hasWR = typeof window !== "undefined" && window.ApexWarRoom;
  const wf = wr.pnl_waterfall || {};
  const liq = wr.liquidation_clusters || {};
  const cn = wr.ai_council || {};
  const gl = wr.go_live || {};
  const gates = Array.isArray(gl.gates) ? gl.gates : [];
  const passN = gates.filter((g) => g && String(g.status).toUpperCase() === "PASS").length;
  const warnN = gates.filter((g) => g && String(g.status).toUpperCase() === "WARN").length;
  const blockN = gates.filter((g) => g && String(g.status).toUpperCase() === "BLOCK").length;
  const scorePct = isNum(gl.readiness_score_pct) ? Math.min(95, gl.readiness_score_pct) : null;

  const mnT = mainnetTag(D("/api/mainnet"));
  const isFlatten = Boolean(mn.flatten);
  const isHalt = Boolean(mn.halt);
  const dcState = resolveWarRoomDefcon(mn, ov, ks);
  const defcon = dcState.defcon;
  const extraDefconTagsHtml = dcState.extraTags.map((t) => `<span class="lh-tag ${t.cls}">${esc(t.text)}</span>`).join("");

  const netPnl = isNum(wf.start_equity) && isNum(wf.end_equity) ? wf.end_equity - wf.start_equity : null;
  const netBp = isNum(netPnl) && wf.start_equity > 0 ? (netPnl / wf.start_equity) * 10000 : null;
  const wfSample = wf.source === "sample_institutional_model";            // war_room_data's built-in illustration when no attribution state exists
  const residualKnown = !wfSample && (wf.reconciled === true || isNum(wf.residual_usd));   // a seal needs a reported residual or reconcile flag
  const reconciled = residualKnown && wf.reconciled !== false && (!isNum(wf.residual_usd) || Math.abs(wf.residual_usd) < 1e-4);

  const nearBp = isNum(liq.nearest_magnet_bp) ? liq.nearest_magnet_bp : null;
  const imb = isNum(liq.imbalance_ratio) ? liq.imbalance_ratio : null;
  const imbLabel = imb === null ? "Imbalance not reported" : imb > 0.05 ? `Short Squeeze +${(imb * 100).toFixed(0)}%` : imb < -0.05 ? `Long Flush ${(imb * 100).toFixed(0)}%` : "Balanced Book";

  const consPct = isNum(cn.consensus_score_pct) ? cn.consensus_score_pct : (isNum(cn.consensus_pct) ? cn.consensus_pct : null);
  const tally = (t) => (t && isNum(t.closed) && isNum(t.total) ? `${t.closed}/${t.total}` : "–");
  const omsT = tally(cn.audit_tallies && cn.audit_tallies.oms), termT = tally(cn.audit_tallies && cn.audit_tallies.terminal);
  const secF = ((((dq && dq.sections) || {}).custody_and_key_security) || {}).facts || {};
  const secTxt = typeof secF.security_checks_passed === "string" && typeof secF.static_security_audit_ok === "boolean"
    ? `${secF.security_checks_passed} Security Audit ${secF.static_security_audit_ok ? "PASS" : "FAIL"}` : "Security audit not in the DDQ yet";

  const sc = (dq && dq.section_counts) || {};
  const ddqStatus = (dq && dq.overall_status) ? String(dq.overall_status) : "DDQ not generated";
  const ddqTxt = dq && dq.overall_status && isNum(sc.verified) && isNum(sc.total) ? `${ddqStatus} (${sc.verified}/${sc.total})` : ddqStatus;
  const ddqTone = dq && dq.overall_status === "VERIFIED" ? "up" : "warn-t";

  const mnKs = ks["mainnet"] || {};
  const stops = stopsFor("live") || {};
  const clk = a2.clock || {};
  const clkSkew = clk.measured && isNum(clk.skew_s) ? `${clk.skew_s > 0 ? "+" : ""}${num(clk.skew_s, 1)}s` : "Not measured";
  const clkOk = clk.measured && isNum(clk.skew_s) && Math.abs(clk.skew_s) <= (clk.warn_s || 5);

  const councilHtml = hasWR && typeof window.ApexWarRoom.renderAiCouncilRoom === "function"
    ? window.ApexWarRoom.renderAiCouncilRoom(cn, { theme: UI.themeId })
    : `<section class="card full"><h2>AI Multi-Model Council (Advisory Only)</h2><div class="small muted">Consensus ${isNum(consPct) ? `${num(consPct, 1)}%` : "not reported"}</div></section>`;
  const goLiveHtml = hasWR && typeof window.ApexWarRoom.renderGoLiveMissionControl === "function"
    ? window.ApexWarRoom.renderGoLiveMissionControl(gl, { theme: UI.themeId })
    : `<section class="card full"><h2>Go-Live 10-Gate Mission Control</h2><div class="small muted">Verdict: ${esc(gl.verdict || "PENDING")}</div></section>`;
  const profitGasHtml = hasWR && typeof window.ApexWarRoom.renderProfitWaterfallGasWatchdogHtml === "function"
    ? window.ApexWarRoom.renderProfitWaterfallGasWatchdogHtml(wr, { theme: UI.themeId, edition: UI.edition })
    : "";
  const stage1FleetHtml = hasWR && typeof window.ApexWarRoom.renderStage1FleetCommand === "function"
    ? window.ApexWarRoom.renderStage1FleetCommand(wr.stage1_live_fleet || null, {
        theme: UI.themeId,
        edition: UI.edition,
        filter: UI.wrStage1Filter || "ALL",
      })
    : "";

  const tab = UI.wrTab || "radar";
  const orient = UI.wrOrient === "horizontal" ? "horizontal" : "vertical";
  const gf = UI.wrGateFilter || "ALL";

  return `<div class="wr-bunker" data-war-room-bunker="1">
    <section class="wr-hero">
      <div class="wr-hero-top">
        <div class="wr-hero-title">
          <div class="wr-defcon-row">
            <span class="wr-defcon is-${defcon.cls}" data-defcon-level="${esc(String(defcon.level))}" data-defcon-source="${esc(defcon.source)}"><i class="wr-pulse"></i>${esc(defcon.code)} · ${esc(defcon.label)}</span>
            ${extraDefconTagsHtml}
            <span class="lh-tag ${mnT[1] ? "is-amber" : mn.config ? "is-ok" : "is-info"}">${esc(mnT[0])}</span>
            <span class="lh-tag is-info">READ-ONLY · ZERO ORDER AUTHORITY</span>
          </div>
          <h2>APEX War Room &amp; Mission Control</h2>
          <p class="small soft">Forensic PnL breakdown, live liquidation magnets, 3-model AI safety council, and the 10-gate launch board — organized into 3 clean command views.</p>
        </div>
        <div class="wr-hero-actions">
          <a class="lh-btn-ghost" href="#/risk/limits">Circuit Breakers &rsaquo;</a>
          ${VIEWER ? "" : `<a class="lh-btn-ghost" href="#/home/launch">Launch Hub &rsaquo;</a>`}
          <a class="lh-btn-primary" href="/reports/ddq.html" target="_blank" rel="noopener noreferrer">AIMA DDQ (PDF) &nearr;</a>
          <a class="lh-btn-ghost" href="/reports/monthly_lp.html" target="_blank" rel="noopener noreferrer">Monthly LP &nearr;</a>
        </div>
      </div>

      <div class="wr-kpi-strip">
        <div class="wr-kpi">
          <span>Go-Live Readiness</span>
          <b class="${blockN > 0 ? "down" : "up"}">${isNum(scorePct) ? `${num(scorePct, 0)}%` : DASH} <small>/ 95% cap</small></b>
          <small>${passN} pass · ${warnN} attention · ${blockN} blocked</small>
        </div>
        <div class="wr-kpi">
          <span>PnL Attribution Seal</span>
          <b class="${isNum(netPnl) && !wfSample && netPnl < 0 ? "down" : "up"}">${wfSample ? "Sample model" : `${susd(netPnl)}${isNum(netBp) ? ` <small>(${netBp >= 0 ? "+" : ""}${num(netBp, 0)} bp)</small>` : ""}`}</b>
          <small>${wfSample ? "Illustration only · no attribution state on disk" : !residualKnown ? "Residual not reported" : reconciled ? "&#10003; 0.00 residual (reconciled)" : "Residual drift flagged"}</small>
        </div>
        <div class="wr-kpi">
          <span>Nearest Liq. Magnet</span>
          <b class="${isNum(nearBp) && nearBp < 0 ? "up" : "down"}">${isNum(nearBp) ? `${nearBp >= 0 ? "+" : ""}${num(nearBp, 0)} bp` : DASH} <small>${esc(liq.symbol || "")}</small></b>
          <small>${esc(imbLabel)}</small>
        </div>
        <div class="wr-kpi">
          <span>AI Safety Council</span>
          <b class="up">${isNum(consPct) ? `${num(consPct, 0)}%` : DASH} <small>Consensus</small></b>
          <small>${esc(omsT)} OMS · ${esc(termT)} UI Closed</small>
        </div>
      </div>

      <div class="wr-tabs" role="tablist" aria-label="War Room command views">
        <button type="button" class="wr-tab${tab === "radar" ? " is-on" : ""}" data-wr-tab="radar" role="tab" aria-selected="${tab === "radar"}">1. Tactical Radar &amp; Attribution</button>
        <button type="button" class="wr-tab${tab === "council" ? " is-on" : ""}" data-wr-tab="council" role="tab" aria-selected="${tab === "council"}">2. AI Safety Council${Array.isArray(cn.providers) ? ` (${cn.providers.length})` : ""}</button>
        <button type="button" class="wr-tab${tab === "gates" ? " is-on" : ""}" data-wr-tab="gates" role="tab" aria-selected="${tab === "gates"}">3. 10-Gate Launch Control${gates.length ? ` (${passN}/${gates.length})` : ""}</button>
        <span class="wr-tab-src">${src("war_room_data.py", wrm.at, wrm.cached)}</span>
      </div>
    </section>

    <div class="wr-panel" data-wr-panel="radar"${tab !== "radar" ? " hidden" : ""}>
      <div class="wr-charts-grid">
        <section class="card wr-chart-card">
          <div class="wr-canvas-bar">
            <h2>8-Component PnL Attribution Waterfall</h2>
            <span class="lh-tag ${reconciled ? "is-ok" : "is-amber"}">${wfSample ? "SAMPLE MODEL · NOT A RESULT" : !residualKnown ? "Residual not reported" : reconciled ? "&#10003; 0.00 Residual" : "Check Residual"}</span>
          </div>
          <div class="wr-canvas-wrap"><canvas id="wr-waterfall" class="wr-canvas" width="760" height="340" aria-label="8-component PnL attribution waterfall"></canvas></div>
        </section>
        <section class="card wr-chart-card">
          <div class="wr-canvas-bar">
            <h2>Liquidation-Cluster Magnet Ladder</h2>
            <div class="wr-seg-mini" role="group" aria-label="Ladder orientation">
              <button type="button" class="${orient === "vertical" ? "is-on" : ""}" data-wr-orient="vertical">Ladder</button>
              <button type="button" class="${orient === "horizontal" ? "is-on" : ""}" data-wr-orient="horizontal">Horizontal</button>
            </div>
          </div>
          <div class="wr-canvas-wrap"><canvas id="wr-liq-magnet" class="wr-canvas" width="760" height="340" aria-label="Liquidation cluster magnet bar"></canvas></div>
        </section>
      </div>

      <section class="wr-defense-strip" aria-label="Live operational defense telemetry">
        <div class="wr-def-item">
          <span>Kill-Switch Lock</span>
          <b class="${isFlatten ? "down" : isHalt ? "warn-t" : "up"}">${isFlatten ? "FLATTEN ARMED" : isHalt ? "HALTED" : (mnKs.loop_alive ? "Heartbeat Alive" : "Standby · Disarmed")}</b>
          <small>${!VIEWER && mn.config && isNum(mn.config.cap_usd) ? `Mainnet cap ${usd(mn.config.cap_usd, 0)} · ` : ""}${mn.config && isNum(mn.config.max_dd) && isNum(mn.config.max_day) ? `${num(mn.config.max_dd * 100, 0)}% DD / ${num(mn.config.max_day * 100, 0)}% Day stop` : "Stops: mainnet config not read"}</small>
        </div>
        <div class="wr-def-item">
          <span>Exchange Resting Stops</span>
          <b class="${stops.on ? "up" : "warn-t"}">${stops.on ? `Active (${(stops.resting || []).length} resting)` : "Off (Mainnet Idle)"}</b>
          <small>Reduce-only stops protect positions even if PC sleeps</small>
        </div>
        <div class="wr-def-item">
          <span>Exchange Clock Sync</span>
          <b class="${clkOk ? "up" : "warn-t"}">${esc(clkSkew)}</b>
          <small>Max safe drift 5.0s against Hyperliquid L1</small>
        </div>
        <div class="wr-def-item">
          <span>Investor DDQ &amp; Audit</span>
          <b class="${ddqTone}">${esc(ddqTxt)}</b>
          <small>${esc(secTxt)} · Owner Sign-Off Lock</small>
        </div>
      </section>
      ${profitGasHtml}
    </div>

    <div class="wr-panel" data-wr-panel="council"${tab !== "council" ? " hidden" : ""}>
      <div class="row">${councilHtml}</div>
    </div>

    <div class="wr-panel" data-wr-panel="gates"${tab !== "gates" ? " hidden" : ""}>
      <div class="wr-gfilters" role="group" aria-label="Filter launch gates">
        <span class="small muted">Filter gates:</span>
        <button type="button" class="wr-gchip${gf === "ALL" ? " is-on" : ""}" data-wr-gfilter="ALL">All${gates.length ? ` ${gates.length}` : ""}</button>
        <button type="button" class="wr-gchip${gf === "PASS" ? " is-on" : ""}" data-wr-gfilter="PASS">Passed (${passN})</button>
        <button type="button" class="wr-gchip${gf === "WARN" ? " is-on" : ""}" data-wr-gfilter="WARN">Attention (${warnN})</button>
        <button type="button" class="wr-gchip${gf === "BLOCK" ? " is-on" : ""}" data-wr-gfilter="BLOCK">Blocked (${blockN})</button>
        ${guardedLink("#/treasury/golive", "Open Go-Live Setup &rsaquo;", 'class="lh-btn-ghost" style="margin-left:auto"')}
      </div>
      <div class="row">${goLiveHtml}</div>
    </div>

    ${stage1FleetHtml}
  </div>`;
}

function mountWowWidgets(R) {
  if (typeof window === "undefined" || typeof document === "undefined") return;
  // 1. Live Telemetry Ticker Tape (strictly read-only; respects Hide Balance)
  const slot = $("#wow-ticker");
  // Wave 40-E IP firewall: the ticker carries NAV, P&L, leverage, the mainnet arming state, the MM desk and the tear sheet. In the
  // licensed edition it is destroyed, emptied and hidden, whatever DATA holds (a copy warmed from this device or a PRIME tab).
  if (slot && UI.edition === "terminal") {
    if (WOW_CTRLS.ticker && typeof WOW_CTRLS.ticker.destroy === "function") { try { WOW_CTRLS.ticker.destroy(); } catch (_) { } }
    WOW_CTRLS.ticker = null;
    if (slot.innerHTML !== "") slot.innerHTML = "";
    if (!slot.hidden) slot.hidden = true;
  } else if (slot && window.ApexTicker && typeof window.ApexTicker.mountTicker === "function") {
    const A = acc(), Rk = riskOf(A), a2 = D("/api/apex2") || {}, ov = D("/api/overview") || {}, mn = D("/api/mainnet") || {};
    const flags = Array.isArray(ov.flags) ? ov.flags : [];
    const hasFlatten = !!(mn.flatten || flags.some((f) => f && f.flag === "FLATTEN"));
    const hasHalt = !!(mn.halt || flags.some((f) => f && f.flag === "HALT"));
    const portSnap = {};
    if (A.ok && !HIDE && isNum(A.equity)) portSnap.nav = A.equity;
    if (A.ok && isNum(A.day)) portSnap.daily_pnl = A.day;
    if (isNum(Rk.gx)) portSnap.gross_leverage = Rk.gx;
    if (isNum(Rk.net) && A.ok && isNum(A.equity) && A.equity > 0) portSnap.net_leverage = Rk.net / A.equity;
    const tickerData = {
      mode: hasFlatten ? "FLATTEN" : hasHalt ? "HALTED" : (UI.money === "live" ? (mn.armed ? "MAINNET ARMED" : "MAINNET DISARMED") : UI.money === "testnet" ? "TESTNET DEMO" : "PAPER SIM"),
      portfolio: portSnap,
      cross_venue_matrix: a2.cross_venue_matrix || null,
      intafaced_mm: a2.intafaced_mm || null,
      investor_tearsheet: a2.investor_tearsheet || null,
      flags,
    };
    if (WOW_CTRLS.ticker && slot.firstChild) WOW_CTRLS.ticker.update(tickerData);
    else WOW_CTRLS.ticker = window.ApexTicker.mountTicker(slot, tickerData, { marquee: false });
    const tickHidden = !!(R && ((R.sec === "home" && R.tab === "launch") || (R.sec === "treasury" && R.tab === "licensing") || (R.sec === "risk" && R.tab === "warroom")));
    if (slot.hidden !== tickHidden) slot.hidden = tickHidden;     // leaving the licensed edition unhides it cleanly
  }
  // 1b. Frontier Flagship Home Interactive Visuals (Home > Overview & Stacks / Cockpit Mode 3) & Wave 31 Client Suite
  if (window.ApexFrontier) {
    const ck = D("/api/cockpit");
    const gm = ck && ck.grand_main_stack;
    const clientSuite = $("#fv-client-suite", view);
    if (clientSuite && typeof window.ApexFrontier.mountInstitutionalClientSuite === "function") {
      const a2 = D("/api/apex2") || {};
      const csPayload = { brand: a2.brand || {}, investor_tearsheet: a2.investor_tearsheet || {}, themes: a2.themes || [], grand_main: gm || {} };
      const csOpts = { themeId: UI.themeId, isViewer: VIEWER };
      if (WOW_CTRLS.fvClientSuite && WOW_CTRLS.fvClientSuite._el === clientSuite) WOW_CTRLS.fvClientSuite.update(csPayload, csOpts);
      else {
        if (WOW_CTRLS.fvClientSuite && WOW_CTRLS.fvClientSuite.destroy) WOW_CTRLS.fvClientSuite.destroy();
        WOW_CTRLS.fvClientSuite = window.ApexFrontier.mountInstitutionalClientSuite(clientSuite, csPayload, csOpts);
        if (WOW_CTRLS.fvClientSuite) WOW_CTRLS.fvClientSuite._el = clientSuite;
      }
    }
    if (gm) {
      const scen = activeHeroScenario(gm);
      const allocOpts = {
        theme: UI.themeId,
        initialCapitalUsd: UI.simCapitalUsd || 100000,
        cagrPct: scen.cagrPct,
        maxDdPct: scen.maxDdPct,
        modeLabel: scen.modeLabel,
        provenanceLabel: scen.provenanceLabel,
        onCapitalChange: (capUsd) => {
          UI.simCapitalUsd = capUsd;
          store.set("simCapitalUsd", capUsd);
          if (WOW_CTRLS.fvTotal12 && typeof WOW_CTRLS.fvTotal12.setCapital === "function") WOW_CTRLS.fvTotal12.setCapital(capUsd);
        },
      };
      if (R && R.sec === "home" && R.tab === "launch" && !VIEWER) {
        const fvLaunch = $("#fv-home-launch-hub", view);
        if (fvLaunch && typeof window.ApexFrontier.mountLiveLaunchHub === "function") {
          const A = acc("live");
          const mn = D("/api/mainnet") || {};
          const visibleAlerts = needs().filter((n) => !/\[Testnet\]|testnet/i.test(String(n && n.text || "")));
          const lOpts = {
            theme: UI.themeId,
            money: "live",
            moneyLabel: "Real Mainnet",
            hideBalance: HIDE,
            activeAccount: A && A.ok ? {
              ok: true,
              money: "live",
              venue: A.venue,
              equity: A.equity,
              pnl: A.pnl,
              day: A.day,
              openCount: Array.isArray(A.open) ? A.open.length : 0,
            } : { ok: false, money: "live", venue: "Hyperliquid mainnet", error: A ? A.error : "" },
            mainnetArmed: !!(mn && mn.armed),
            alertCount: visibleAlerts.length,
          };
          if (WOW_CTRLS.fvLaunch && WOW_CTRLS.fvLaunch._el === fvLaunch) WOW_CTRLS.fvLaunch.update(gm, lOpts);
          else {
            if (WOW_CTRLS.fvLaunch && WOW_CTRLS.fvLaunch.destroy) WOW_CTRLS.fvLaunch.destroy();
            WOW_CTRLS.fvLaunch = window.ApexFrontier.mountLiveLaunchHub(fvLaunch, gm, lOpts);
            if (WOW_CTRLS.fvLaunch) WOW_CTRLS.fvLaunch._el = fvLaunch;
          }
        }
      }
      if (R && R.sec === "home" && (!R.tab || R.tab === "overview")) {
        const fvMot = $("#fv-home-motion", view);
        if (fvMot && typeof window.ApexFrontier.mountCapitalInMotionCanvas === "function") {
          if (WOW_CTRLS.fvMotion && WOW_CTRLS.fvMotion._el === fvMot) WOW_CTRLS.fvMotion.update(gm);
          else {
            if (WOW_CTRLS.fvMotion && WOW_CTRLS.fvMotion.destroy) WOW_CTRLS.fvMotion.destroy();
            WOW_CTRLS.fvMotion = window.ApexFrontier.mountCapitalInMotionCanvas(fvMot, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvMotion) WOW_CTRLS.fvMotion._el = fvMot;
          }
        }
        const fvStacks = $("#fv-home-stacks", view);
        if (fvStacks && typeof window.ApexFrontier.mountIndependentStacksBoard === "function") {
          if (WOW_CTRLS.fvStacks && WOW_CTRLS.fvStacks._el === fvStacks) WOW_CTRLS.fvStacks.update(gm);
          else {
            if (WOW_CTRLS.fvStacks && WOW_CTRLS.fvStacks.destroy) WOW_CTRLS.fvStacks.destroy();
            WOW_CTRLS.fvStacks = window.ApexFrontier.mountIndependentStacksBoard(fvStacks, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvStacks) WOW_CTRLS.fvStacks._el = fvStacks;
          }
        }
        const fvFront = $("#fv-home-frontier", view);
        if (fvFront && typeof window.ApexFrontier.mountTopographicFrontierCanvas === "function") {
          if (WOW_CTRLS.fvFrontier && WOW_CTRLS.fvFrontier._el === fvFront) WOW_CTRLS.fvFrontier.update(gm);
          else {
            if (WOW_CTRLS.fvFrontier && WOW_CTRLS.fvFrontier.destroy) WOW_CTRLS.fvFrontier.destroy();
            WOW_CTRLS.fvFrontier = window.ApexFrontier.mountTopographicFrontierCanvas(fvFront, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvFrontier) WOW_CTRLS.fvFrontier._el = fvFront;
          }
        }
        const fvRadar = $("#fv-home-radar", view);
        if (fvRadar && typeof window.ApexFrontier.mountEdgeCaseRadarAndOscilloscope === "function") {
          if (WOW_CTRLS.fvRadar && WOW_CTRLS.fvRadar._el === fvRadar) WOW_CTRLS.fvRadar.update(gm);
          else {
            if (WOW_CTRLS.fvRadar && WOW_CTRLS.fvRadar.destroy) WOW_CTRLS.fvRadar.destroy();
            WOW_CTRLS.fvRadar = window.ApexFrontier.mountEdgeCaseRadarAndOscilloscope(fvRadar, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvRadar) WOW_CTRLS.fvRadar._el = fvRadar;
          }
        }
        const fvEq = $("#fv-home-equity", view);
        if (fvEq && typeof window.ApexFrontier.mountHeroEquityCanvas === "function") {
          if (WOW_CTRLS.fvEquity && WOW_CTRLS.fvEquity._el === fvEq) WOW_CTRLS.fvEquity.update(gm);
          else {
            if (WOW_CTRLS.fvEquity && WOW_CTRLS.fvEquity.destroy) WOW_CTRLS.fvEquity.destroy();
            WOW_CTRLS.fvEquity = window.ApexFrontier.mountHeroEquityCanvas(fvEq, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvEquity) WOW_CTRLS.fvEquity._el = fvEq;
          }
        }
        const fvAlloc = $("#fv-home-allocator", view);
        if (fvAlloc && typeof window.ApexFrontier.mountCapitalAllocator === "function") {
          if (WOW_CTRLS.fvAlloc && WOW_CTRLS.fvAlloc._el === fvAlloc) {
            WOW_CTRLS.fvAlloc.update(gm, allocOpts);
          } else {
            if (WOW_CTRLS.fvAlloc && WOW_CTRLS.fvAlloc.destroy) WOW_CTRLS.fvAlloc.destroy();
            WOW_CTRLS.fvAlloc = window.ApexFrontier.mountCapitalAllocator(fvAlloc, gm, allocOpts);
            if (WOW_CTRLS.fvAlloc) WOW_CTRLS.fvAlloc._el = fvAlloc;
          }
        }
        const fvFunnel = $("#fv-home-funnel", view);
        if (fvFunnel && typeof window.ApexFrontier.mountSleeveFunnel === "function") {
          if (WOW_CTRLS.fvFunnel && WOW_CTRLS.fvFunnel._el === fvFunnel) WOW_CTRLS.fvFunnel.update(gm);
          else {
            if (WOW_CTRLS.fvFunnel && WOW_CTRLS.fvFunnel.destroy) WOW_CTRLS.fvFunnel.destroy();
            WOW_CTRLS.fvFunnel = window.ApexFrontier.mountSleeveFunnel(fvFunnel, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvFunnel) WOW_CTRLS.fvFunnel._el = fvFunnel;
          }
        }
        const fvProof = $("#fv-home-proof", view);
        if (fvProof && typeof window.ApexFrontier.mountProofStrip === "function") {
          if (WOW_CTRLS.fvProof && WOW_CTRLS.fvProof._el === fvProof) WOW_CTRLS.fvProof.update(gm);
          else {
            if (WOW_CTRLS.fvProof && WOW_CTRLS.fvProof.destroy) WOW_CTRLS.fvProof.destroy();
            WOW_CTRLS.fvProof = window.ApexFrontier.mountProofStrip(fvProof, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvProof) WOW_CTRLS.fvProof._el = fvProof;
          }
        }
        const fvT12 = $("#fv-home-total12", view);
        if (fvT12 && typeof window.ApexFrontier.mountTotalSystem12PillarChart === "function") {
          const t12Opts = {
            theme: UI.themeId,
            selectedProfile: UI.totalProfile,
            capitalUsd: UI.simCapitalUsd || 200000,
            onProfileSelect: (pid) => {
              UI.totalProfile = pid;
              store.set("totalProfile", pid);
              scheduleRender();
            },
          };
          if (WOW_CTRLS.fvTotal12 && WOW_CTRLS.fvTotal12._el === fvT12) WOW_CTRLS.fvTotal12.update(gm.total_system_12pillar_suite, t12Opts);
          else {
            if (WOW_CTRLS.fvTotal12 && WOW_CTRLS.fvTotal12.destroy) WOW_CTRLS.fvTotal12.destroy();
            WOW_CTRLS.fvTotal12 = window.ApexFrontier.mountTotalSystem12PillarChart(fvT12, gm.total_system_12pillar_suite, t12Opts);
            if (WOW_CTRLS.fvTotal12) WOW_CTRLS.fvTotal12._el = fvT12;
          }
        }
        const fvFl = $("#fv-home-flashloan", view);
        if (fvFl && typeof window.ApexFrontier.mountFlashloanMevPanel === "function") {
          if (WOW_CTRLS.fvFlash && WOW_CTRLS.fvFlash._el === fvFl) WOW_CTRLS.fvFlash.update(gm.flashloan_mev_suite);
          else {
            if (WOW_CTRLS.fvFlash && WOW_CTRLS.fvFlash.destroy) WOW_CTRLS.fvFlash.destroy();
            WOW_CTRLS.fvFlash = window.ApexFrontier.mountFlashloanMevPanel(fvFl, gm.flashloan_mev_suite, { theme: UI.themeId });
            if (WOW_CTRLS.fvFlash) WOW_CTRLS.fvFlash._el = fvFl;
          }
        }
      }
      const stBoard = $("#fv-stacks-board", view);
      if (stBoard && typeof window.ApexFrontier.mountIndependentStacksBoard === "function") {
        if (WOW_CTRLS.fvStacksBoard && WOW_CTRLS.fvStacksBoard._el === stBoard) WOW_CTRLS.fvStacksBoard.update(gm);
        else {
          if (WOW_CTRLS.fvStacksBoard && WOW_CTRLS.fvStacksBoard.destroy) WOW_CTRLS.fvStacksBoard.destroy();
          WOW_CTRLS.fvStacksBoard = window.ApexFrontier.mountIndependentStacksBoard(stBoard, gm, { theme: UI.themeId });
          if (WOW_CTRLS.fvStacksBoard) WOW_CTRLS.fvStacksBoard._el = stBoard;
        }
      }
      const stFront = $("#fv-stacks-frontier", view);
      if (stFront && typeof window.ApexFrontier.mountTopographicFrontierCanvas === "function") {
        if (WOW_CTRLS.fvStacksFront && WOW_CTRLS.fvStacksFront._el === stFront) WOW_CTRLS.fvStacksFront.update(gm);
        else {
          if (WOW_CTRLS.fvStacksFront && WOW_CTRLS.fvStacksFront.destroy) WOW_CTRLS.fvStacksFront.destroy();
          WOW_CTRLS.fvStacksFront = window.ApexFrontier.mountTopographicFrontierCanvas(stFront, gm, { theme: UI.themeId });
          if (WOW_CTRLS.fvStacksFront) WOW_CTRLS.fvStacksFront._el = stFront;
        }
      }
      const stRadar = $("#fv-stacks-radar", view);
      if (stRadar && typeof window.ApexFrontier.mountEdgeCaseRadarAndOscilloscope === "function") {
        if (WOW_CTRLS.fvStacksRadar && WOW_CTRLS.fvStacksRadar._el === stRadar) WOW_CTRLS.fvStacksRadar.update(gm);
        else {
          if (WOW_CTRLS.fvStacksRadar && WOW_CTRLS.fvStacksRadar.destroy) WOW_CTRLS.fvStacksRadar.destroy();
          WOW_CTRLS.fvStacksRadar = window.ApexFrontier.mountEdgeCaseRadarAndOscilloscope(stRadar, gm, { theme: UI.themeId });
          if (WOW_CTRLS.fvStacksRadar) WOW_CTRLS.fvStacksRadar._el = stRadar;
        }
      }
      const stT12 = $("#fv-stacks-total12", view);
      if (stT12 && typeof window.ApexFrontier.mountTotalSystem12PillarChart === "function") {
        const stOpts = {
          theme: UI.themeId,
          selectedProfile: UI.totalProfile,
          capitalUsd: UI.simCapitalUsd || 200000,
          onProfileSelect: (pid) => { UI.totalProfile = pid; store.set("totalProfile", pid); scheduleRender(); },
        };
        if (WOW_CTRLS.fvStacksTotal12 && WOW_CTRLS.fvStacksTotal12._el === stT12) WOW_CTRLS.fvStacksTotal12.update(gm.total_system_12pillar_suite, stOpts);
        else {
          if (WOW_CTRLS.fvStacksTotal12 && WOW_CTRLS.fvStacksTotal12.destroy) WOW_CTRLS.fvStacksTotal12.destroy();
          WOW_CTRLS.fvStacksTotal12 = window.ApexFrontier.mountTotalSystem12PillarChart(stT12, gm.total_system_12pillar_suite, stOpts);
          if (WOW_CTRLS.fvStacksTotal12) WOW_CTRLS.fvStacksTotal12._el = stT12;
        }
      }
      const stFl = $("#fv-stacks-flashloan", view);
      if (stFl && typeof window.ApexFrontier.mountFlashloanMevPanel === "function") {
        if (WOW_CTRLS.fvStacksFlash && WOW_CTRLS.fvStacksFlash._el === stFl) WOW_CTRLS.fvStacksFlash.update(gm.flashloan_mev_suite);
        else {
          if (WOW_CTRLS.fvStacksFlash && WOW_CTRLS.fvStacksFlash.destroy) WOW_CTRLS.fvStacksFlash.destroy();
          WOW_CTRLS.fvStacksFlash = window.ApexFrontier.mountFlashloanMevPanel(stFl, gm.flashloan_mev_suite, { theme: UI.themeId });
          if (WOW_CTRLS.fvStacksFlash) WOW_CTRLS.fvStacksFlash._el = stFl;
        }
      }
      if (typeof window.ApexFrontier.mountExecutionRoiPanel === "function") {
        const roiPerf = $("#fv-perf-roi", view);
        if (roiPerf) {
          if (WOW_CTRLS.fvPerfRoi && WOW_CTRLS.fvPerfRoi._el === roiPerf) WOW_CTRLS.fvPerfRoi.update(gm);
          else {
            if (WOW_CTRLS.fvPerfRoi && WOW_CTRLS.fvPerfRoi.destroy) WOW_CTRLS.fvPerfRoi.destroy();
            WOW_CTRLS.fvPerfRoi = window.ApexFrontier.mountExecutionRoiPanel(roiPerf, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvPerfRoi) WOW_CTRLS.fvPerfRoi._el = roiPerf;
          }
        }
        const roiInv = $("#fv-investor-roi", view);
        if (roiInv) {
          if (WOW_CTRLS.fvInvRoi && WOW_CTRLS.fvInvRoi._el === roiInv) WOW_CTRLS.fvInvRoi.update(gm);
          else {
            if (WOW_CTRLS.fvInvRoi && WOW_CTRLS.fvInvRoi.destroy) WOW_CTRLS.fvInvRoi.destroy();
            WOW_CTRLS.fvInvRoi = window.ApexFrontier.mountExecutionRoiPanel(roiInv, gm, { theme: UI.themeId });
            if (WOW_CTRLS.fvInvRoi) WOW_CTRLS.fvInvRoi._el = roiInv;
          }
        }
      }
    }
  }
  // 2. Visual Intelligence Cockpit Canvases (Home > Cockpit)
  if (R && R.sec === "home" && R.tab === "cockpit" && window.ApexCockpit) {
    const ck = D("/api/cockpit");
    if (ck) {
      const cvConst = $("#ck-constellation", view);
      const vhHost = $("#cockpit-venue-hub", view);
      const vcData = ck.venue_connectivity || D("/api/venues/connectivity");
      if (vhHost && vcData && window.ApexVenueHub && typeof window.ApexVenueHub.mountVenueHub === "function") {
        if (WOW_CTRLS.cockpitVenueHub && WOW_CTRLS.cockpitVenueHub._el === vhHost) WOW_CTRLS.cockpitVenueHub.update(vcData);
        else {
          if (WOW_CTRLS.cockpitVenueHub && WOW_CTRLS.cockpitVenueHub.destroy) WOW_CTRLS.cockpitVenueHub.destroy();
          WOW_CTRLS.cockpitVenueHub = window.ApexVenueHub.mountVenueHub(vhHost, vcData, { theme: UI.themeId });
          if (WOW_CTRLS.cockpitVenueHub) WOW_CTRLS.cockpitVenueHub._el = vhHost;
        }
      }
      if (cvConst) {
        if (WOW_CTRLS.constellation && WOW_CTRLS.constellation._el === cvConst) WOW_CTRLS.constellation.update(ck.constellation);
        else {
          if (WOW_CTRLS.constellation && WOW_CTRLS.constellation.destroy) WOW_CTRLS.constellation.destroy();
          WOW_CTRLS.constellation = window.ApexCockpit.renderVenueConstellation(cvConst, ck.constellation, {
            theme: UI.themeId,
            onSelect: (vid) => {
              if (!WOW_CTRLS.cockpitVenueHub || !vid) return;
              const match = vcData && Array.isArray(vcData.venues) && vcData.venues.find((x) => x.id === vid || x.constellation_id === vid);
              WOW_CTRLS.cockpitVenueHub.selectVenue(match ? match.id : vid);
            },
          });
          if (WOW_CTRLS.constellation) WOW_CTRLS.constellation._el = cvConst;
        }
      }
      const cvDial = $("#ck-risk-dial", view);
      if (cvDial) {
        const A = acc(), Rk = riskOf(A), bm = (ck.brief && ck.brief.metrics) || {};
        const gmCrises = ck.grand_main_stack && Array.isArray(ck.grand_main_stack.seven_crisis_stress) ? ck.grand_main_stack.seven_crisis_stress : null;
        const dialData = {
          margin_util_pct: isNum(Rk.margin) ? Rk.margin * 100 : (isNum(bm.margin_util_pct) ? bm.margin_util_pct : null),
          gross_leverage: isNum(Rk.gx) ? Rk.gx : (isNum(bm.gross) ? bm.gross : null),
          max_dd_pct: isNum(Rk.dd) ? Math.abs(Rk.dd) * 100 : (isNum(bm.max_dd_pct) ? bm.max_dd_pct : null),
          health_score: (ck.brief && isNum(ck.brief.health_score)) ? ck.brief.health_score : null,
          health_grade: (ck.brief && ck.brief.health_grade) ? ck.brief.health_grade : "N/A",
          crises: gmCrises,
        };
        if (WOW_CTRLS.riskDial && WOW_CTRLS.riskDial._el === cvDial) WOW_CTRLS.riskDial.update(dialData);
        else { if (WOW_CTRLS.riskDial && WOW_CTRLS.riskDial.destroy) WOW_CTRLS.riskDial.destroy(); WOW_CTRLS.riskDial = window.ApexCockpit.renderRiskGaugeDial(cvDial, dialData, { theme: UI.themeId }); if (WOW_CTRLS.riskDial) WOW_CTRLS.riskDial._el = cvDial; }
      }
      const cvReg = $("#ck-regime-ribbon", view);
      if (cvReg) {
        if (WOW_CTRLS.regimeRibbon && WOW_CTRLS.regimeRibbon._el === cvReg) WOW_CTRLS.regimeRibbon.update(ck.regime_dna);
        else { if (WOW_CTRLS.regimeRibbon && WOW_CTRLS.regimeRibbon.destroy) WOW_CTRLS.regimeRibbon.destroy(); WOW_CTRLS.regimeRibbon = window.ApexCockpit.renderRegimeRibbon(cvReg, ck.regime_dna, { theme: UI.themeId }); if (WOW_CTRLS.regimeRibbon) WOW_CTRLS.regimeRibbon._el = cvReg; }
      }
    }
  }
  // 3. Interactive Simulation & Strategy Studio (Strategies > Simulation studio)
  if (R && R.sec === "strategies" && R.tab === "studio" && window.ApexSimStudio && typeof window.ApexSimStudio.mountSimStudio === "function") {
    const ss = D("/api/sim-studio"), host = $("#sim-studio-host", view);
    if (ss && host && !host.dataset.simMounted) {
      host.dataset.simMounted = "1";
      window.ApexSimStudio.mountSimStudio(host, ss);
    }
  }
  // 4. Executive War-Room Canvases & Gate Filters (Risk > War room)
  if (R && R.sec === "risk" && R.tab === "warroom" && window.ApexWarRoom) {
    const wr = D("/api/war-room");
    if (wr) {
      const cvWf = $("#wr-waterfall", view);
      if (cvWf && (UI.wrTab || "radar") === "radar") {
        if (WOW_CTRLS.waterfall && WOW_CTRLS.waterfall._el === cvWf && WOW_CTRLS.waterfall._theme === UI.themeId && typeof WOW_CTRLS.waterfall.update === "function") {
          WOW_CTRLS.waterfall.update(wr.pnl_waterfall);
        } else {
          if (WOW_CTRLS.waterfall && WOW_CTRLS.waterfall.destroy) WOW_CTRLS.waterfall.destroy();
          WOW_CTRLS.waterfall = window.ApexWarRoom.renderPnlWaterfall(cvWf, wr.pnl_waterfall, { theme: UI.themeId });
          if (WOW_CTRLS.waterfall) { WOW_CTRLS.waterfall._el = cvWf; WOW_CTRLS.waterfall._theme = UI.themeId; }
        }
      }
      const cvLiq = $("#wr-liq-magnet", view);
      const orient = UI.wrOrient === "horizontal" ? "horizontal" : "vertical";
      if (cvLiq && (UI.wrTab || "radar") === "radar") {
        if (WOW_CTRLS.liqMagnet && WOW_CTRLS.liqMagnet._el === cvLiq && WOW_CTRLS.liqMagnet._theme === UI.themeId && WOW_CTRLS.liqMagnet.orientation === orient && typeof WOW_CTRLS.liqMagnet.update === "function") {
          WOW_CTRLS.liqMagnet.update(wr.liquidation_clusters);
        } else {
          if (WOW_CTRLS.liqMagnet && WOW_CTRLS.liqMagnet.destroy) WOW_CTRLS.liqMagnet.destroy();
          WOW_CTRLS.liqMagnet = window.ApexWarRoom.renderLiquidationMagnetBar(cvLiq, wr.liquidation_clusters, { theme: UI.themeId, orientation: orient });
          if (WOW_CTRLS.liqMagnet) { WOW_CTRLS.liqMagnet._el = cvLiq; WOW_CTRLS.liqMagnet._theme = UI.themeId; }
        }
      }
      const gf = UI.wrGateFilter || "ALL";
      $$(".wr-gate-tile", view).forEach((tile) => {
        const st = String(tile.getAttribute("data-gate-status") || "").toUpperCase();
        tile.hidden = gf !== "ALL" && st !== gf;
      });
    }
  }
  // 5. Owner-Only Super-Admin Multi-Tenant Control Plane (Admin)
  if (R && R.sec === "admin" && !VIEWER && window.ApexAdminConsole && typeof window.ApexAdminConsole.mountAdminConsole === "function") {
    const cp = D("/api/admin/control-plane"), host = $("#admin-console-host", view);
    if (cp && host) {
      if (WOW_CTRLS.admin && WOW_CTRLS.admin._el === host) WOW_CTRLS.admin.update(cp);
      else {
        if (WOW_CTRLS.admin && WOW_CTRLS.admin.destroy) WOW_CTRLS.admin.destroy();
        WOW_CTRLS.admin = window.ApexAdminConsole.mountAdminConsole(host, cp, { theme: UI.themeId });
        if (WOW_CTRLS.admin) WOW_CTRLS.admin._el = host;
      }
    }
  }
  // 6. Complete Old + New Strategy Arsenal, APEX Prime v3 & 10-Pillar Certifier (Strategies > Prime stack and arsenal)
  if (R && R.sec === "strategies" && (!R.tab || R.tab === "arsenal") && window.ApexArsenal && typeof window.ApexArsenal.mountArsenalView === "function") {
    const ar = D("/api/arsenal"), host = $("#arsenal-host", view);
    if (ar && host) {
      if (WOW_CTRLS.arsenal && WOW_CTRLS.arsenal._el === host) WOW_CTRLS.arsenal.update(ar);
      else {
        if (WOW_CTRLS.arsenal && WOW_CTRLS.arsenal.destroy) WOW_CTRLS.arsenal.destroy();
        WOW_CTRLS.arsenal = window.ApexArsenal.mountArsenalView(host, ar, { theme: UI.themeId });
        if (WOW_CTRLS.arsenal) WOW_CTRLS.arsenal._el = host;
      }
    }
  }
  // 7. Live Gatheral SVI Options Volatility Surface & Funding-Financed Tail-Crash Insurance (Markets > Options)
  if (R && R.sec === "markets" && R.tab === "options" && window.ApexArsenal && typeof window.ApexArsenal.mountOptionsView === "function") {
    const raw = D("/api/options"), host = $("#options-surface-host", view), lic = UI.edition === "terminal";
    // The licensed edition sees the public surface only: our tail-hedge plan (budget spent, legs, equity, funding surplus) is dropped
    // before the view is drawn, and the view is told it is licensed and read-only.
    const op = raw && lic ? Object.assign({}, raw, { tail_hedge_plan: {} }) : raw;
    const opOpts = { theme: UI.themeId, licensed: isLicensed(), viewer: VIEWER || isLicensed() };
    if (op && host) {
      if (WOW_CTRLS.options && WOW_CTRLS.options._el === host && WOW_CTRLS.options._lic === lic) WOW_CTRLS.options.update(op);
      else {
        if (WOW_CTRLS.options && WOW_CTRLS.options.destroy) WOW_CTRLS.options.destroy();
        WOW_CTRLS.options = window.ApexArsenal.mountOptionsView(host, op, opOpts);
        if (WOW_CTRLS.options) { WOW_CTRLS.options._el = host; WOW_CTRLS.options._lic = lic; }
      }
    }
  }
  // 8. Live Predictions, On-Disk Forward Desk & Multi-Stack Equity/Correlation Telemetry (Strategies > Predictions and performance)
  if (R && R.sec === "strategies" && R.tab === "predictions" && window.ApexPredictions && typeof window.ApexPredictions.mountPredictionsView === "function") {
    const pr = D("/api/predictions"), host = $("#predictions-host", view);
    if (pr && host) {
      if (WOW_CTRLS.predictions && WOW_CTRLS.predictions._el === host) WOW_CTRLS.predictions.update(pr);
      else {
        if (WOW_CTRLS.predictions && WOW_CTRLS.predictions.destroy) WOW_CTRLS.predictions.destroy();
        WOW_CTRLS.predictions = window.ApexPredictions.mountPredictionsView(host, pr, { theme: UI.themeId });
        if (WOW_CTRLS.predictions) WOW_CTRLS.predictions._el = host;
      }
    }
  }
  // 9. Treasury > Venues and accounts — 4-Layer Multi-Venue Connectivity Command Center
  if (R && R.sec === "treasury" && R.tab === "venues" && window.ApexVenueHub && typeof window.ApexVenueHub.mountVenueHub === "function") {
    const vc = D("/api/venues/connectivity"), host = $("#treasury-venue-hub", view);
    if (vc && host) {
      if (WOW_CTRLS.treasuryVenueHub && WOW_CTRLS.treasuryVenueHub._el === host) WOW_CTRLS.treasuryVenueHub.update(vc);
      else {
        if (WOW_CTRLS.treasuryVenueHub && WOW_CTRLS.treasuryVenueHub.destroy) WOW_CTRLS.treasuryVenueHub.destroy();
        WOW_CTRLS.treasuryVenueHub = window.ApexVenueHub.mountVenueHub(host, vc, { theme: UI.themeId });
        if (WOW_CTRLS.treasuryVenueHub) WOW_CTRLS.treasuryVenueHub._el = host;
      }
    }
  }
}

PAGES.admin = {
  needs() {
    return VIEWER ? [] : [["/api/admin/control-plane"]];
  },
  render(R) {
    if (VIEWER) {
      return `<section class="card bad"><h2>403 · Super-Admin Access Restricted</h2>
        <p class="small soft">The APEX Multi-Tenant Licensee, User Tracking &amp; Revenue Control Plane is strictly restricted to the platform founder (<code>SUPER_ADMIN</code>). View-only LP links and external tenant seats cannot access cross-tenant telemetry, commercial billing, or governance audit logs.</p>
        <p class="small muted">Return to <a href="#/home">Home</a> or <a href="#/treasury/licensing">Investors and licensing</a>.</p></section>`;
    }
    const cp = D("/api/admin/control-plane"), cpm = M("/api/admin/control-plane");
    if (!cp) return `<div class="card">${failNote("/api/admin/control-plane", null, "the super-admin control plane")}</div>`;
    const tab = (R && R.tab) || "control";
    const lv = cp.local_viewer_links || { count: 0, items: [], remote_hosts_count: 0 };
    const localCard = `<section class="card full v14-admin-local">
      <h2>Local PC Team Links &amp; Tailscale Access <span class="aside">${pill(`${lv.count} active viewer link${lv.count === 1 ? "" : "s"}`, lv.count ? "info" : "")} <a href="#/system/phones">Manage links &amp; alerts ›</a></span></h2>
      ${lv.items && lv.items.length
        ? tbl([
            { h: "Team Member", f: (v) => `<b>${esc(v.name)}</b>` },
            { h: "Role", f: (v) => pill(v.role || "LP_READ_ONLY_VIEWER", "info") },
            { h: "Token Fingerprint (16-hex)", f: (v) => `<code class="mono">${esc(v.token_fingerprint || "—")}</code>` },
            { h: "Created", f: (v) => when(v.created) },
          ], lv.items)
        : '<div class="small muted">No local Tailscale view-only links created yet. Open <a href="#/system/phones">System › Phones and alerts</a> to issue or revoke read-only team/LP links.</div>'}
      ${src("Masked local viewer registry (zero raw tokens)", cpm.at, cpm.cached)}</section>`;
    const focusNote = tab === "tenants"
      ? '<div class="v14-tab-banner">Focused View · <b>Commercial Licensee Directory &amp; Tier Catalog</b> — filter organizations, inspect seat caps, and verify white-label entitlements below.</div>'
      : tab === "telemetry"
        ? '<div class="v14-tab-banner">Focused View · <b>Real-Time Masked User Tracking &amp; Session Telemetry</b> — 16-hex fingerprinted sessions, seat utilization, and local viewer links below.</div>'
        : tab === "audit"
          ? '<div class="v14-tab-banner">Focused View · <b>Tamper-Evident SHA-256 Governance Audit Chain &amp; Security Anomalies</b> — cryptographic sequence verification below.</div>'
          : "";
    return `${focusNote}<section class="card full admin-shell-card" data-admin-tab="${esc(tab)}"><div id="admin-console-host" class="admin-console-host" data-tab="${esc(tab)}"></div></section>${tab === "telemetry" || tab === "control" ? `<div class="row">${localCard}</div>` : ""}`;
  },
};

const _THEME_INLINE_KEYS = [];
function applyTheme(themeId) {
  if (typeof themeId === "string" && themeId.trim()) {
    UI.themeId = themeId.trim();
    store.set("themeId", UI.themeId);
  }
  applyBrand();
}
let BRAND_KEY = null;
function applyBrand() {
  const a2 = D("/api/apex2"), br = a2 && a2.brand;
  if (typeof document === "undefined") return;
  const activeTheme = UI.themeId || "apex-ember";
  // Wave 40-E: the theme, edition and brand variables are written only when they change. Rewriting them on every draw restyled the
  // whole document and woke every chart's MutationObserver several times a minute.
  const themesNow = (a2 && Array.isArray(a2.themes)) ? a2.themes : [];
  const chosenNow = themesNow.find((t) => t && t.id === activeTheme);
  const key = JSON.stringify([activeTheme, UI.edition, chosenNow ? chosenNow.css_vars || null : null,
    br ? [br.tagline || null, br.edition || null, br.short_name || null, !!br.custom_loaded, br.accent || null] : null]);
  if (key === BRAND_KEY) return;
  BRAND_KEY = key;
  if (document.documentElement && document.documentElement.setAttribute) {
    document.documentElement.setAttribute("data-theme", activeTheme);
  }
  if (br) {
    const tg = $("#brand-tagline"), ed = $("#brand-edition");
    if (tg && br.tagline) tg.textContent = "SYSTEMATIC TRADING";
    if (ed && br.edition) ed.textContent = `${br.short_name || "APEX"} · ${br.edition}`;
  }
  const themes = (a2 && Array.isArray(a2.themes)) ? a2.themes : [];
  const chosen = themes.find((t) => t.id === activeTheme);
  if (document.documentElement && document.documentElement.style) {
    while (_THEME_INLINE_KEYS.length) {
      try { document.documentElement.style.removeProperty(_THEME_INLINE_KEYS.pop()); } catch (_) {}
    }
    if (chosen && chosen.css_vars) {
      for (const [k, v] of Object.entries(chosen.css_vars)) {
        document.documentElement.style.setProperty(k, v);
        _THEME_INLINE_KEYS.push(k);
      }
    } else if (activeTheme === "apex-ember" && br && br.custom_loaded && br.accent) {
      document.documentElement.style.setProperty("--acid", br.accent);
      _THEME_INLINE_KEYS.push("--acid");
    }
  }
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

/* ========================================================================================== the classic page's panels, ported (2026-11-20)
   Owner: "make sure nothing is lost from the first panel and everything is on the new one". Each block below is the classic page's own
   panel, drawn with this page's parts (cards, tbl, pills, src). apex/app/static/v2/PARITY.md lists every classic page, panel, control and
   read with the place it has here. */
const money = (v, d = 2) => usd(v, d);
const signed$ = (v, d = 2) => susd(v, d);
const PALETTE = ["#b7f0b1", "#38e8d6", "#c08cff", "#ffc65c", "#ff7080", "#8fc0ff", "#ff925c", "#34d399", "#9ca3b0", "#ffa83d", "#60a5fa", "#2dd4bf"];
const OWNER_ONLY_NOTE = '<div class="muted small">Owner only: a view-only link does not see this, as on the classic page.</div>';
const hhmmUTC = (ms) => new Date(ms).toISOString().slice(11, 16);
function niceTicks(lo, hi, n = 4) {
  const span = hi - lo || Math.abs(hi) || 1;
  const step0 = span / n, mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => span / s <= n) || step0;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(10));
  return out;
}
// Several lines on one chart with a legend (the classic page's growth-of-1, runner equity and portfolio charts). Same drawing as lineChart.
function multiChart(series, o = {}) {
  const live = (series || []).map((s, i) => ({ name: s.name, color: s.color || PALETTE[i % PALETTE.length], pts: (s.pts || []).filter((p) => p && isNum(p[0]) && isNum(p[1])) })).filter((s) => s.pts.length > 1);
  if (!live.length) return `<div class="muted small">${esc(o.empty || "Not enough readings to draw a line yet.")}</div>`;
  const W = 1000, H = o.h || 200;
  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  for (const s of live) for (const p of s.pts) { if (p[0] < x0) x0 = p[0]; if (p[0] > x1) x1 = p[0]; if (p[1] < y0) y0 = p[1]; if (p[1] > y1) y1 = p[1]; }
  if (isNum(o.base)) { y0 = Math.min(y0, o.base); y1 = Math.max(y1, o.base); }
  if (x1 === x0) x1 = x0 + 1;
  if (y1 - y0 < 1e-12) { y0 -= 1; y1 += 1; }
  const pad = (y1 - y0) * 0.08; y0 -= pad; y1 += pad;
  const X = (t) => ((t - x0) / (x1 - x0)) * W, Y = (v) => (1 - (v - y0) / (y1 - y0)) * H, fmt = o.fmt || ((v) => num(v, 2));
  let grid = "", labels = "";
  for (let i = 0; i <= 3; i++) {
    const v = y0 + ((y1 - y0) * i) / 3, y = Y(v);
    grid += `<line x1="0" x2="${W}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}"/>`;
    labels += `<span class="yl" style="top:${((y / H) * 100).toFixed(2)}%">${esc(fmt(v))}</span>`;
  }
  const base = isNum(o.base) && y0 < o.base && y1 > o.base ? `<line class="zero" x1="0" x2="${W}" y1="${Y(o.base).toFixed(1)}" y2="${Y(o.base).toFixed(1)}"/>` : "";
  const paths = live.map((s) => `<path class="ml" stroke="${s.color}" d="${s.pts.map((p, i) => `${i ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join("")}"/>`).join("");
  const span = x1 - x0, tf = (t) => new Date(t).toLocaleString(undefined, span > 2 * 86400e3 ? { month: "short", day: "numeric" } : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const legend = live.length > 1 || o.legend ? `<div class="legend">${live.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.name)}</span>`).join("")}</div>` : "";
  return `<div class="chartbox" style="height:${H}px" role="img" aria-label="${esc(o.label || "chart")}"><div class="plot"><svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><g class="grid">${grid}</g>${base}${paths}</svg>${labels}</div>
    <span class="xl l">${esc(tf(x0))}</span><span class="xl r">${esc(tf(x1))}</span></div>${legend}`;
}
const growth = (pts) => (pts && pts.length ? pts.map((p) => [p[0], p[1] / pts[0][1]]) : []);
function spark(points, color) {
  if (!points || points.length < 2) return '<span class="faint small">–</span>';
  const vs = points.map((p) => p[1]), lo = Math.min(...vs), hi = Math.max(...vs), t0 = points[0][0], t1 = points[points.length - 1][0];
  const X = (t) => 2 + ((t - t0) / (t1 - t0 || 1)) * 116, Y = (v) => 28 - ((v - lo) / (hi - lo || 1)) * 26;
  const c = color || (vs[vs.length - 1] >= vs[0] ? "var(--up)" : "var(--down)");
  return `<svg class="spark" viewBox="0 0 120 30" preserveAspectRatio="none" aria-hidden="true"><polyline stroke="${c}" points="${points.map((p) => `${X(p[0]).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(" ")}"/></svg>`;
}
function wbar(w, max) {
  if (!isNum(w)) return DASH;
  const p = Math.min(50, (Math.abs(w) / (max || 0.1)) * 50);
  return `<div class="wbar"><div class="track"><i class="${w >= 0 ? "l" : "s"}" style="width:${p}%"></i></div><span class="num small">${pct(w, 2)}</span></div>`;
}
function marginBar(m) { if (!isNum(m)) return DASH; return `${gauge("", m, 1, (v) => upct(v), { barOnly: true })}<span class="small num">${(m * 100).toFixed(0)}%</span>`; }
function hlLog(t) {
  return esc(t).split("\n").map((l) => /error|traceback|failed|refused|exception|BLOCK/i.test(l) ? `<span class="hl-err">${l}</span>` : /warn|stale|skipped|held/i.test(l) ? `<span class="hl-warn">${l}</span>` : / PASS|\bok\b|traded/i.test(l) ? `<span class="hl-ok">${l}</span>` : l).join("\n");
}
const ageMs = (s, at) => (isNum(s) ? (at || Date.now()) - s * 1000 : null);
const agoS = (s) => (isNum(s) ? agoText(Date.now() - s * 1000) : "–");
const flagPills = (f) => (!f ? "" : [f.HALT ? pill("HALT", "warn") : "", f.FLATTEN ? pill("FLATTEN", "bad") : "", f.REFUSED ? pill("REFUSED", "bad") : ""].join(" "));
const activeCopy = (r, tn) => !r.testnet || (tn && r.base === tn.runner);
const seg = (name, cur, opts) => `<div class="chips" role="group">${opts.map(([k, t]) => `<button data-ui="${name}" data-v="${esc(k)}" class="${String(cur) === String(k) ? "on" : ""}" aria-pressed="${String(cur) === String(k)}">${t}</button>`).join("")}</div>`;
const moreBtn = (key, shown, total) => (total > shown ? `<button class="ghost small" data-more="${key}">Show ${Math.min(total - shown, shown)} more of ${total - shown}</button>` : "");
function figs(list) { return `<section class="kpis">${list.map((x) => kpi(x[0], x[1], x[2] || "")).join("")}</section>`; }

/* ---- markdown, small and safe (the classic page's Docs reader); a link to another document opens it here */
let currentDoc = "";
function resolveDoc(u) {
  const clean = u.split("#")[0];
  if (!clean) return currentDoc;
  const base = currentDoc.includes("/") ? currentDoc.slice(0, currentDoc.lastIndexOf("/") + 1) : "";
  const parts = (clean.startsWith("/") ? clean.slice(1) : base + clean).split("/");
  const st = [];
  for (const p of parts) { if (p === "..") st.pop(); else if (p && p !== ".") st.push(p); }
  return st.join("/");
}
function md(src) {
  const lines = String(src || "").replace(/\r/g, "").split("\n");
  let out = "", i = 0;
  const inline = (s) => esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m, t, u) => /^https:[/]{2}/i.test(u) ? `<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>` : `<a href="#/system/docs/${encodeURIComponent(resolveDoc(u))}">${t}</a>`);
  while (i < lines.length) {
    const l = lines[i];
    if (/^```/.test(l)) { let b = ""; i++; while (i < lines.length && !/^```/.test(lines[i])) b += lines[i++] + "\n"; i++; out += `<pre><code>${esc(b)}</code></pre>`; continue; }
    const h = l.match(/^(#{1,4})\s+(.*)/);
    if (h) { out += `<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`; i++; continue; }
    if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      const cells = (s) => s.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      let t = `<div class="tw"><table><thead><tr>${cells(l).map((c) => `<th>${inline(c)}</th>`).join("")}</tr></thead><tbody>`;
      i += 2;
      while (i < lines.length && /^\s*\|/.test(lines[i])) { t += `<tr>${cells(lines[i]).map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`; i++; }
      out += t + "</tbody></table></div>"; continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(l)) {
      const ordered = /^\s*\d+\./.test(l); let t = ordered ? "<ol>" : "<ul>";
      while (i < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[i])) {
        let item = lines[i].replace(/^\s*([-*]|\d+\.)\s+/, ""); i++;
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !/^\s*([-*]|\d+\.)\s+/.test(lines[i])) item += " " + lines[i++].trim();
        t += `<li>${inline(item)}</li>`;
      }
      out += t + (ordered ? "</ol>" : "</ul>"); continue;
    }
    if (/^>\s?/.test(l)) { let b = ""; while (i < lines.length && /^>\s?/.test(lines[i])) b += lines[i++].replace(/^>\s?/, "") + " "; out += `<blockquote>${inline(b)}</blockquote>`; continue; }
    if (/^\s*$/.test(l)) { i++; continue; }
    if (/^-{3,}\s*$/.test(l)) { out += "<hr>"; i++; continue; }
    let p = l; i++;
    while (i < lines.length && lines[i].trim() && !/^(#{1,4}\s|```|\s*([-*]|\d+\.)\s|\s*\||>)/.test(lines[i])) p += " " + lines[i++];
    out += `<p>${inline(p)}</p>`;
  }
  return out;
}

/* ---- what each account is, in plain words (the classic page's own text) */
const ACCOUNTS = {
  fund: { short: "Fund", money: "paper", start: "$100,000 simulated",
    what: "A simulated hedge fund. Three strategy teams (carry, momentum, trend) each propose positions in about 30 large crypto coins; a CIO gives each team a risk budget, one combined book is built, a risk officer checks it, and it trades every hour on a paper account at real Hyperliquid prices." },
  crypto_book: { short: "Crypto book", money: "paper", start: "$100,000 simulated",
    what: "The original paper book of the same three strategies (xs_carry, xs_mom, ts_trend) on the same coins, sized straight from the backtest with no committee in between. It is the registry's one 'funded' strategy: funded with paper money, on a 12-week forward trial. The Fund is checked against it." },
  paper: { short: "paper (hl_core)", money: "paper", start: "$10,000 simulated", what: "Trades hl_core's daily targets: funding carry across coins plus a HYPE spot-and-short hedge. Flattens itself at a 10% drawdown or a −3% day." },
  stack: { short: "stack", money: "paper", start: "$10,000 simulated", what: "full_stack: the three best books at full size at once: daily carry, the HYPE hedge and the weekend fade, going on and off at their hours." },
  stack_c: { short: "stack_c", money: "paper", start: "$10,000 simulated", what: "stack with carry spread across 100 coins and no coin above 5% of capital." },
  stack_n: { short: "stack_n", money: "paper", start: "$10,000 simulated", what: "stack with the carry and token-unlock books netted against each other first." },
  stack_max: { short: "stack_max", money: "paper", start: "$10,000 simulated", what: "The largest book: stack_n plus trend, ML, macro and the bayes_band trend sleeve, eight parts in all, with a margin target and net-direction caps." },
  stack_lab: { short: "stack_lab", money: "paper", start: "$10,000 simulated", what: "stack_c plus the Bayesian trend sleeve, the one estate rule that held in every period tested." },
  stack_all: { short: "stack_all", money: "paper", start: "$10,000 simulated", what: "Everything that has held up, in one book: stack_max's eight parts (carry, unlocks, HYPE hedge, weekend fade, trend, ML, macro, bayes_band) plus the two chassis trend rules that passed their tests. Kept on paper as the tested-only comparison to stack_best." },
  stack_combo: { short: "stack_combo", money: "paper", start: "$10,000 simulated", what: "The combined book: every sleeve half at stack_best's fixed weight and half at stack_dyn's governed share, the carry lever half 1x and half governed. The testnet account copies this stack, and the mainnet pilot would run it." },
  stack_dyn: { short: "stack_dyn", money: "paper", start: "$10,000 simulated", what: "The dynamic stack: every sleeve at once, each sleeve's share set daily from its own forward record. Failing parts are cut automatically, new ones admitted on evidence, the carry leg levered between 1x and 3x on core_turbo_30's record. Paper, as the all-dynamic comparison." },
  stack_best: { short: "stack_best", money: "paper", start: "$10,000 simulated", what: "stack_all plus the owner's three picks from the estate's first forward week (superatr_stop_1h, superatr_breadth, lab_bayesian_trend), each at 12 % of equity. The picks failed their own tests; they run here on the owner's instruction. Paper, as a fixed-weight comparison to stack_dyn." },
  stack_max_1k: { short: "stack_max_1k", money: "paper", start: "$10,000 simulated", what: "stack_max with every sleeve concentrated as if the account were $1,000, to show a book a small real account could actually hold." },
};
function accountInfo(name) {
  if (name.endsWith("/testnet")) {
    const base = name.split("/")[0];
    return { short: `${base} on testnet`, money: "testnet", start: "demo funds",
      what: `The Hyperliquid testnet account copying ${base}: real orders and fills on Hyperliquid's practice exchange, with demo money that cannot be withdrawn. Every real leg is the runner's size times the gear. Markets the testnet cannot fill are carried on paper ("shadow legs").` };
  }
  const a = ACCOUNTS[name] || { short: name, money: "paper", start: "simulated", what: "A paper runner." };
  return name.startsWith("stack") ? { ...a, what: a.what + " Flattens itself at a 25% drawdown or a −8% day." } : a;
}
const moneyPill = (kind) => (kind === "testnet" ? `<span class="pill info" title="Hyperliquid practice exchange: real orders, demo money">testnet demo</span>` : `<span class="pill" title="Simulated money at real market prices">paper</span>`);

/* ---- what each warning means and where it is fixed (the classic page's attention list) */
const ATTENTION = [
  [/growth mode|ten times the fee/i, "A builder market lost Hyperliquid's growth-mode fee discount, so taking trades there now costs about ten times more. It only matters if a scored book trades that market.", "growth"],
  [/testnet copy's latest cycle had \d+ failed orders?.*(no resting order|thin testnet book|no testnet (buyer|seller))/i, "The practice exchange had nobody on the other side of this order within the allowed price range. Nothing is wrong with APEX: the market is kept on paper for a day and tried again. This clears by itself after the next hourly pass.", "testnet"],
  [/testnet copy's latest cycle had \d+ failed/i, "Some testnet orders were rejected. The copy tries again every hour. The Testnet account page lists each order and the exchange's reason.", "testnet"],
  [/testnet copy has not run/i, "The loop that copies a runner to the testnet account has stopped, so its losses are not being checked. The keepalive task restarts it within 15 minutes; Services shows whether it is back.", "services"],
  [/^no internet:/i, "The PC cannot reach the internet right now, so everything that reads the exchange is missing its pass. Nothing is lost: each one retries by itself every hour. If it stays, check the PC's Wi-Fi or router.", "logs"],
  [/exits the thin testnet books have not filled/i, "The practice exchange has almost nobody trading these coins, so the copy cannot sell them yet. It tries every hour, closing only, and widens its price step by step up to 5%. Nothing for you to do; on mainnet these books are deep.", "testnet"],
  [/testnet copy: /i, "The testnet copy refused to trade, for example because of a wrong account, a missing key or a failed safety check. The Testnet account page shows the reason and a button to clear it once fixed.", "testnet"],
  [/runner's latest cycle had \d+ failed/i, "Some of a paper runner's simulated orders failed, usually because a market had no price that hour. It tries again next hour; the runner's page lists them.", "runners"],
  [/flat after a limit/i, "A loss limit closed every position. The runner stays flat until someone clears its risk file, on purpose, once the cause is understood.", "runners"],
  [/stopped part way/i, "A pass crashed in the middle, so some of its orders may not have been sent. The runner tries again next hour; read the journal or log if it repeats.", "logs"],
  [/operator HALT or FLATTEN/i, "Someone halted or flattened this runner, possibly from this app. Lift it from the runner's page when you want it to trade again.", "runners"],
  [/fast watch/i, "The 5-minute limit watch is not running, so losses are checked only once an hour. Services → Run keepalive now starts it again.", "services"],
  [/hedge gap/i, "The HYPE spot and its short no longer match, so part of the book is unhedged. The runner fixes it on its next pass; if it persists, read the runner's notes.", "runners"],
  [/margin/i, "A runner is using more margin than its cap, or its margin could not be measured. The 5-minute watch cuts it back; if it repeats, lower the testnet gear or check the runner.", "runners"],
  [/delisted|holds markets with no price/i, "A runner holds or wants a market Hyperliquid has removed, so it cannot be priced or closed normally. The runner page shows which.", "runners"],
  [/FAILED its forward rule/i, "A forward test broke its pre-registered rule. That is a result, not a fault: the strategy does not get capital.", "forward"],
  [/funding is low/i, "Market conditions, not a fault: funding rates are low, so the carry and HYPE strategies earn far less than usual. Nothing to fix.", "papers"],
  [/funding (feed|missing)|could not read funding/i, "A funding-rate download failed or lagged, so a forward test is not being charged funding correctly. It usually catches up next hour.", "forward"],
  [/slippage/i, "Real fills cost more than the backtest assumed. The forward test's record already uses the real cost.", "forward"],
  [/record has a gap|was not scored today|score failed|missing coins|bars have a gap/i, "One scoring run failed, so that forward test misses a day or an hour of its record. Usually a data download; check Logs if it repeats.", "forward"],
  [/TWAP lifecycle failed/i, "One of the hourly public data reads for the TWAP study failed. It retries next hour; nothing to do unless it repeats for hours.", null],
  [/disk is low|memory is nearly gone/i, "The PC is short of disk or memory, which can stop the tick or the recorder. Free space or close programs.", "services"],
  [/recorder|tape covers|not taping/i, "The market recorder saves order books and trades that cannot be downloaded later, so a gap here is permanent. Services shows the recorder and the PC.", "services"],
  [/outcome/i, "An outcome-market feed or scorer is behind. These markets keep no history, so missed hours cannot be filled. Services shows the loops behind it.", "services"],
  [/\bstale\b|has not (run|traded)|not been checked|never run|last (wrote|write)/i, "Something has not updated on time, so its record has a hole. Services shows the tick, loop or feed behind it.", "services"],
  [/ledger|anchor/i, "The tamper-evident record of results failed a check. Logs shows the online ledger log.", "logs"],
  [/failed|error|refused/i, "Something did not complete. Logs has the step named here.", "logs"],
];
// The classic page each warning sent the owner to, and that page's place here.
const FIX_AT = { testnet: "testnet", services: "services", runners: "runners", forward: "forward", papers: "papers", logs: "logs", statarb: "statarb" };
function explain(msg) { for (const [rx, means, link] of ATTENTION) if (rx.test(msg)) return { means, link }; return { means: "The status check flagged this line. Forward tests shows the full check it comes from.", link: "forward" }; }
function tidyHealth(b) {           // "… had 9 failed orders (CHIP: reason, 1 cycle in a row; FIL: reason, …)": each reason once, with its markets
  const m = /^(.*?had \d+ failed orders?) \((.+)\)$/.exec(b);
  if (!m) return esc(b);
  const groups = {};
  m[2].split("; ").forEach((part) => { const k = /^([^:]+): (.*?)(?:, (\d+) cycles? in a row)?$/.exec(part); if (!k) { (groups[part] = groups[part] || []); return; }
    (groups[k[2]] = groups[k[2]] || []).push(k[1] + (k[3] && +k[3] > 1 ? ` (${k[3]} passes running)` : "")); });
  return `${esc(m[1])}.<ul class="attn-why">${Object.entries(groups).map(([why, coins]) => `<li><b>${esc(coins.join(", ") || "")}</b>${coins.length ? ": " : ""}${esc(why)}</li>`).join("")}</ul>`;
}
const growthNeeded = () => (((D("/api/overview") || {}).health || {}).bad || []).some((b) => /growth mode/i.test(b));
function attentionItem(b) {
  const e = explain(b), place = e.link && FIX_AT[e.link] ? OLD_PAGES[FIX_AT[e.link]] : null;
  let action = place && isRouteAllowedNow(place[0]) ? `<a href="${place[0]}">Open ${esc(place[1])} ›</a>` : "";
  const G = (D("/api/attention") || {}).growth_lost;
  if (e.link === "growth") action = (G || []).map((g) => g.used_by_books ? pill(`${g.market} is traded: keep`, "warn") : act("alert.ack_growth", { target: g.market }, `Clear ${esc(g.market)}`, "ghost small", `title="${esc(g.why)}"`)).join(" ") || (G ? "" : failNote("/api/attention", null, "the fee watch"));
  const extra = e.link === "growth" && G ? " " + G.map((g) => `${esc(g.market)}: ${esc(g.why)}.`).join(" ") : "";
  return `<div class="need col"><span class="txt">${tidyHealth(b)}</span><span class="small soft">${esc(e.means)}${extra}</span>${action ? `<span class="toolbar">${action}</span>` : ""}</div>`;
}

/* ---- the mainnet checklist in the owner's words (the classic page's ready-helpers) */
const READY_WHO = { owner: ["You", "warn", "Only you can do this"], system: ["Automatic", "", "Clears by itself at a later check"] };
function readyWho(i) { const w = READY_WHO[(i || {}).who]; if (i && i.ok) return '<span class="small muted">done</span>'; return w ? `<span class="pill ${w[1]}" title="${w[2]}">${w[0]}</span>` : ""; }
function readyDetail(i) { const d = `<span class="small">${esc((i || {}).detail || "")}</span>`; return i && !i.ok && i.todo ? `${d}<div class="small warn-t"><b>What to do:</b> ${esc(i.todo)}</div>` : d; }
function readyCount(items) {
  const all = (items || []).filter((i) => i && typeof i === "object"), red = all.filter((i) => !i.ok);
  return { green: all.length - red.length, total: all.length, need: red.filter((i) => i.who === "owner").length, known: all.some((i) => i.who) };
}
function readySum(items) { const c = readyCount(items); return `${c.green} of ${c.total} checks green${c.known ? ` · ${c.need} need${c.need === 1 ? "s" : ""} you` : ""}`; }

/* ---- Home › All accounts: the classic Overview's figures, its account board and the growth of 1 of every account */
function moneyBanner() {
  const mn = (D("/api/overview") || {}).mainnet;
  if (mn && mn.armed) return `<div class="banner bad v14-ribbon"><span class="v14-ribbon-dot bad"></span><b>Real money armed</b> · cap ${usd(mn.cap)} since ${when(mn.since)} · 80% margin / 2x gross limit ${guardedLink("#/treasury/golive", "Go live ›")}</div>`;
  return `<div class="banner v14-ribbon"><span class="v14-ribbon-dot ok"></span><b>No real money trading</b> · Paper ($0) active · Mainnet disarmed · Zero testnet ${guardedLink("#/treasury/golive", "Go live ›")} <a href="#/system/guide">Guide ›</a></div>`;
}
function sectionsHtml() {
  const list = SECTIONS.filter((s) => !(VIEWER && s.ownerOnly));
  return `<section class="card full"><h2>Every section, and the question it answers</h2><div class="sections">${list.map((s) => {
    const tabs = tabsOf(s), seen = VIEWER ? tabs.filter(([k]) => !(VIEWER_HIDDEN_TABS[s.id] || []).includes(k)) : tabs;
    const href = VIEWER && seen.length && tabs.length && seen[0][0] !== tabs[0][0] ? `#/${s.id}/${seen[0][0]}` : `#/${s.id}`;
    return `<a class="need" href="${href}"><span class="txt"><b>${esc(s.q)}?</b><span class="small muted"> ${esc(s.label)}${seen.length > 1 ? ": " + seen.map((t) => t[1]).join(", ") : ""}</span></span><span class="go">${esc(s.label)} ›</span></a>`;
  }).join("")}</div></section>`;
}
function boardTable(runners, books, tn) {
  const rows = [];
  (runners || []).forEach((r) => { if (!r.error && (activeCopy(r, tn) || UI.showInactive)) rows.push({ kind: "runner", ...r, inactive: !activeCopy(r, tn) }); });
  Object.values(books || {}).forEach((b) => !b.error && rows.push({ kind: "book", name: b.name, equity: b.equity, day_pnl: b.day_pnl, day_return: b.day_return, return: b.return, drawdown: b.drawdown, curve: b.curve, control: b.control, ran_age_s: b.health_age_s, status: b.health && b.health.consecutive_errors ? "error" : "ok" }));
  return tbl([
    { h: "Account", f: (r) => { const a = accountInfo(r.name); return `<b title="${esc(a.what)}">${esc(r.kind === "book" ? a.short : runnerLabel(r.name))}</b> ${a.money === "testnet" ? moneyPill("testnet") : ""}<div class="small muted">${r.inactive ? "handed over, no longer trading" : "from " + esc(a.start)}</div>`; } },
    { h: "Equity", n: 1, f: (r) => eqv(r.equity, 2) },
    { h: "Today", n: 1, f: (r) => `${susd(r.day_pnl, 2)}<div class="small">${pct(r.day_return)}</div>` },
    { h: "Since start", n: 1, f: (r) => pct(r.return) },
    { h: "Drawdown", n: 1, f: (r) => `<span class="${r.drawdown > 0.05 ? "down" : ""}">${upct(r.drawdown, 2)}</span>` },
    { h: "Model margin", tip: "Margin the runner models (a portfolio-margin assumption), not the exchange's", f: (r) => (r.kind === "book" ? DASH : marginBar(r.margin_use)) },
    { h: "Last cycle", f: (r) => `${statusPill(r.status)} <span class="small muted">${agoS(r.ran_age_s)}</span>${r.trigger ? `<div class="small muted">${esc(String(r.trigger))}</div>` : ""}` },
    { h: "Flags", f: (r) => (r.kind === "book" ? [(r.control || {}).paused ? pill("PAUSED", "warn") : "", (r.control || {}).level ? pill(`L${r.control.level}`, "warn") : ""].join(" ") || DASH : flagPills(r.flags) || DASH) },
    { h: "Curve", f: (r) => spark(r.curve) },
  ], rows, { click: (r) => `data-href="${r.kind === "book" ? "#/strategies/fund/" + encodeURIComponent(r.name) : "#/strategies/runners/" + encodeURIComponent(r.name)}"` });
}
function accountsHtml() {
  const o = D("/api/overview"), om = M("/api/overview");
  if (!o) return `<div class="card">${failNote("/api/overview", null, "the accounts")}</div>`;
  const tn = o.testnet || {}, rn = (o.runners || []).filter((r) => !r.error && activeCopy(r, tn)), paperRunners = rn.filter((r) => !r.testnet);
  const known = paperRunners.filter((r) => isNum(r.day_pnl)), today = known.length ? known.reduce((a, r) => a + r.day_pnl, 0) : null;
  const fund = (o.books || {}).fund || {}, cb = (o.books || {}).crypto_book || {}, flags = o.flags || [];
  const series = [];
  rn.forEach((r) => r.curve && r.curve.length > 1 && series.push({ name: runnerLabel(r.name), pts: growth(r.curve) }));
  [fund, cb].forEach((b) => b.curve && b.curve.length > 1 && series.push({ name: b.name === "fund" ? "fund" : "crypto book", pts: growth(b.curve) }));
  const s = src("Status overview", om.at, om.cached);
  return moneyBanner() + `<section class="kpis">
      ${kpi(`Fund ${moneyPill("paper")}`, eqv(fund.equity, 2), `${susd(fund.day_pnl, 2)} today, from $100,000 simulated`, s)}
      ${kpi(`Crypto book ${moneyPill("paper")}`, eqv(cb.equity, 2), `${susd(cb.day_pnl, 2)} today, from $100,000 simulated`, s)}
      ${kpi(`Testnet account ${moneyPill("testnet")}`, eqv(tn.equity, 2), `${susd(tn.day_pnl, 2)} in 24 h, copying ${esc(tn.runner || "?")} at ${num(tn.gear, 1)}×${tn.equity_error ? ` · <span class="warn-t">${esc(tn.equity_error)}</span>` : ""}`, s)}
      ${kpi("Paper runners today", susd(today, 2), `${paperRunners.length} runners, $10,000 simulated each`, s)}</section>
    <div class="row"><section class="card wide"><h2>Accounts <span class="aside">${seg("showInactive", UI.showInactive ? "1" : "0", [["0", "Trading now"], ["1", "Show handed-over copies"]])}</span></h2>
      ${boardTable(o.runners, o.books, tn)}<span class="small muted">Tap a row to open it. Hover a name for what it is.</span></section>
      <section class="card"><h2>Operator flags <span class="aside">${flags.length ? pill(String(flags.length), "warn") : pill("none", "ok")}</span></h2>${flags.length ? flags.map((f) => line(esc(runnerLabel(f.runner)), pill(f.flag, "warn"))).join("") : '<div class="muted small">Nothing halted or flattened. Halt, flatten, pause and circuit-breaker switches you set show here.</div>'}</section></div>
    <div class="row"><section class="card full"><h2>Growth of 1, every account</h2>${multiChart(series, { h: 260, base: 1, fmt: (v) => ((v - 1) * 100).toFixed(1) + "%", label: "growth of every account" })}${s}</section></div>`;
}

/* ---- the trading desk's own reading of the account (the classic Desk page), for Trade › Performance and Closed trades.
   Live is the real-money account and Testnet the testnet account, picked by acc() as everywhere else. The full stack (the account plus the
   legs carried beside it in simulation) exists for the testnet account only, as on the classic page. */
UI.desk = { win: "track", view: store.get("deskview", "full") === "account" ? "account" : "full", cmode: "pnl", outcome: "all", sortClosed: "new", q: "", rankBy: "pnl", stratBy: "ret", book: "all", more: {} };
const WIN_LABEL = { track: "Since start", "1d": "24 hours", "7d": "7 days", all: "All time" };
const trackLabel = (iso) => { if (!iso) return "Since start"; const d = new Date(iso); return "Since " + d.toLocaleDateString("en-GB", { day: "numeric", month: "short" }); };
const resetStamp = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : d.toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }).replace(",", ""); };
const fromStart = (A, k) => { const w = (A.windows || {})[k] || {}, t = (A.windows || {}).track || {}; return k === "track" || w.from_reset === true || (!!w.since && w.since === t.since); };
function periodLabel(A, k, plain) {
  if (fromStart(A, k)) return A.reset && A.track_since ? `since reset, ${resetStamp(A.track_since)}` : trackLabel(A.track_since).replace(/^S/, "s");
  return plain || (k === "all" ? "all time" : k === "1d" ? "last 24 hours" : k === "2d" ? "last 2 days" : "last 7 days");
}
const pfx = (v) => (v === null || v === undefined ? DASH : !isFinite(v) ? "∞" : num(v, 2));
const fpx = (v) => num(v, isNum(v) && Math.abs(v) < 1 ? 5 : 2);
function deskCtx(only) {
  const A0 = acc(only);
  if (!A0.ok || A0.money === "paper" || !A0.a) return { A0 };
  const dk = D("/api/desk") || {}, a = A0.a, real = A0.money === "live", S = UI.desk;
  if (!WIN_LABEL[S.win]) S.win = "track";
  const mine = dk.active === (real ? "mainnet" : "testnet");          // the desk's risk, engine and slippage are the active account's
  const W = ((a.windows || {})[S.win]) || a.stats || {};
  const FULL = !real && mine && dk.full ? dk.full : null, FS = FULL && FULL.ok && S.view !== "account" ? FULL : null;
  const FW = FS ? (FS.windows || {})[S.win] || {} : {}, fsOk = !!(FS && isNum(FW.total));
  const R0 = mine ? dk.risk || {} : {}, E = mine ? dk.engine || {} : {};
  const opens = (a.open || []).filter((p) => !/spot/.test(p.coin)), posUnknown = !!a.ok && a.open === null;
  return { A0, a, dk, real, S, mine, W, FULL, FS, FW, fsOk, R0, E, opens, posUnknown, nOpen: posUnknown ? DASH : num(opens.length, 0), PL: periodLabel(a, S.win), PT: periodLabel(a, "track") };
}
function paperOnlyNote(what) {
  return `<div class="card"><div class="muted">${esc(what)} is read from an exchange account: pick <b>Live</b> or <b>Testnet</b> at the top. A paper book's own record is on its runner page:
    ${paperSel() ? `<a href="#/strategies/runners/${encodeURIComponent(paperSel())}">${esc(paperSel())} ›</a>` : '<a href="#/strategies/runners">Strategies › Runners ›</a>'}</div></div>`;
}
// The treemap of the classic desk: rectangles whose areas are the position sizes, coloured by open P&L.
function squarify(items, W, H) {
  const total = items.reduce((a, i) => a + i.v, 0), out = [];
  if (!total || W <= 0 || H <= 0) return out;
  const k = (W * H) / total;
  let x = 0, y = 0, w = W, h = H, row = [];
  const rest = items.map((i) => ({ i, a: i.v * k }));
  const worst = (r, side) => { const s = r.reduce((a, b) => a + b.a, 0), mx = Math.max(...r.map((b) => b.a)), mn = Math.min(...r.map((b) => b.a)); return Math.max((side * side * mx) / (s * s), (s * s) / (side * side * mn)); };
  const lay = (r) => { const s = r.reduce((a, b) => a + b.a, 0);
    if (w >= h) { const cw = s / h; let cy = y; r.forEach((b) => { const ch = b.a / cw; out.push({ x, y: cy, w: cw, h: ch, item: b.i }); cy += ch; }); x += cw; w -= cw; }
    else { const ch = s / w; let cx = x; r.forEach((b) => { const cw = b.a / ch; out.push({ x: cx, y, w: cw, h: ch, item: b.i }); cx += cw; }); y += ch; h -= ch; } };
  while (rest.length) { const side = Math.min(w, h), nxt = rest[0]; if (!row.length || worst([...row, nxt], side) <= worst(row, side)) { row.push(nxt); rest.shift(); } else { lay(row); row = []; } }
  if (row.length) lay(row);
  return out;
}
// One diverging scale for every heatmap (2026-11-21, the same as live.js's): charcoal at zero, through deep green to acid for a gain and
// through deep red to coral for a loss, t from −1 to 1. The flat alpha tints before it came out olive and maroon on the dark cards.
const HEAT = { up: [[0, [28, 33, 27]], [0.4, [32, 76, 38]], [0.75, [76, 140, 46]], [1, [196, 236, 64]]],
  down: [[0, [28, 33, 27]], [0.4, [82, 28, 36]], [0.75, [150, 38, 52]], [1, [226, 62, 80]]] };
function heatFill(t) {
  t = isNum(t) ? Math.max(-1, Math.min(1, t)) : 0;
  const a = Math.abs(t), st = t >= 0 ? HEAT.up : HEAT.down;
  let i = 1;
  while (i < st.length - 1 && a > st[i][0]) i++;
  const [x0, c0] = st[i - 1], [x1, c1] = st[i], k = Math.min(1, (a - x0) / (x1 - x0));
  const c = c0.map((v, j) => Math.round(v + (c1[j] - v) * k));
  return { bg: `rgb(${c.join(",")})`, dark: (0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]) / 255 > 0.5 };
}
const heatRamp = () => `linear-gradient(90deg, ${Array.from({ length: 13 }, (_, i) => heatFill(i / 6 - 1).bg).join(", ")})`;
const heatLegend = (lo, hi, sides) => `<div class="ht-legend" aria-hidden="true"><span class="num">${lo}</span><i class="ht-ramp" style="background:${heatRamp()}"></i><span class="num">${hi}</span>${sides ? '<span class="ht-keys"><i class="ht-side long">L</i>long <i class="ht-side short">S</i>short</span>' : ""}</div>`;
function positionMap(open) {
  const items = (open || []).filter((p) => p.value > 0).map((p) => ({ v: p.value, p })).sort((a, b) => b.v - a.v);
  if (!items.length) return '<div class="muted small">No open positions.</div>';
  const W = 1000, H = 340;
  return `<div class="pm">${squarify(items, W, H).map((c) => {
    const p = c.item.p, r = p.value ? (p.upnl || 0) / p.value : 0, f = heatFill(r / 0.02), side = p.side === "long" ? "long" : "short";
    // the map is 1000 x 340 units drawn at the card's width: a desk card is about that wide, a phone's about 0.35 of it
    const tier = c.w > 150 && c.h > 110 ? "l" : c.w > 90 && c.h > 70 ? "m" : c.w > 50 && c.h > 30 ? "s" : "xs";
    const pnl = (p.upnl >= 0 ? "+" : "−") + "$" + Math.abs(p.upnl || 0).toFixed(Math.abs(p.upnl) >= 100 ? 0 : 2);
    return `<a class="pm-cell ht t-${tier} ${f.dark ? "ink-dark" : "ink-light"}" href="#/coin/${encodeURIComponent(String(p.coin).replace(/ spot$/, ""))}" style="left:${(c.x / W * 100).toFixed(2)}%;top:${(c.y / H * 100).toFixed(2)}%;width:${(c.w / W * 100).toFixed(2)}%;height:${(c.h / H * 100).toFixed(2)}%;background-color:${f.bg}"
      title="${esc(p.coin)} ${esc(p.side)} · $${Math.round(p.value)} · open P&L ${(p.upnl >= 0 ? "+" : "-") + "$" + Math.abs(p.upnl || 0).toFixed(2)} (${(r * 100).toFixed(2)}%)"><span class="ht-top">${tier === "xs" ? "" : `<b class="ht-coin">${esc(p.coin)}</b>`}${tier === "l" || tier === "m" ? `<i class="ht-side ${side}">${tier === "l" ? (side === "long" ? "Long" : "Short") : side === "long" ? "L" : "S"}</i>` : ""}</span>${tier === "l" || tier === "m" ? `<span class="ht-pnl num">${pnl}</span>` : ""}${tier === "l" ? `<span class="ht-pct num">${(r >= 0 ? "+" : "−") + Math.abs(r * 100).toFixed(2)}%</span>` : ""}</a>`; }).join("")}</div>${heatLegend("−2%", "+2%", true)}`;
}
// The running stack's parts as cards (the classic desk's "The stack's parts"): each card is that part's own forward paper record.
const FAM = { Carry: ["CA", "#ff6a2b"], Event: ["EV", "#ffc65c"], Trend: ["TR", "#8fc0ff"], ML: ["ML", "#c08cff"], Macro: ["MA", "#38e8d6"], Other: ["··", "#8e96a4"] };
const FAM_LABEL = { Carry: "Carry", Event: "Events", Trend: "Trend", ML: "Machine learning", Macro: "Macro", Other: "Other" };
function engineHtml(s, papers) {
  if (!s) return failNote("/api/strategies", null, "the stack's parts");
  const C = (s.stacks || []).find((x) => x.testnet) || (s.stacks || [])[0];
  if (!C) return '<div class="muted small">No stack is running.</div>';
  const R = s.rows || {}, sh = C.shares, fixed = !sh, lever = new Set(["core_turbo_30", "binance_carry", "unlock_hl"]), curves = {};
  ((papers || {}).books || []).forEach((b) => { if ((b.curve || []).length > 1) curves[b.name] = b.curve; });
  const share = (n) => (fixed ? 1 : ((sh[n] || {}).share || 0));
  const parts = [...(C.parts || [])].sort((a, b) => share(b) - share(a) || (((R[b] || {}).forward || {}).return ?? -9) - (((R[a] || {}).forward || {}).return ?? -9));
  const on = parts.filter((n) => share(n) > 0).length;
  const first = (t) => { const m = String(t || "").match(/^.*?[.!?](\s|$)/); return (m ? m[0] : String(t || "")).trim(); };
  const card = (n) => {
    const r = R[n] || {}, f = r.forward || {}, fam = FAM[r.kind] ? r.kind : "Other", [code, col] = FAM[fam], x = share(n), live = x > 0;
    const ret = isNum(f.return) ? f.return : null, wk = isNum(f.weeks) ? f.weeks : null;
    const tested = r.tested === "passed" ? ["passed its test", "ok"] : r.tested === "weak" ? ["weak alone, kept for balance", "warn"] : [r.tested || "untested", ""];
    return `<button type="button" class="pc ${live ? "" : "off"}" data-strategy="${esc(n)}" style="--pc:${col}"><span class="pc-top"><span class="pc-av">${code}</span><span class="pc-id"><b>${esc(n)}</b><i>${FAM_LABEL[fam]}</i></span>
      <em class="pc-sh">${fixed ? "fixed" : live ? num(x, 2) + (lever.has(n) ? "x" : "") : "bench"}</em></span><span class="small soft">${esc(first(((r.guide || {}).plain) || r.what || ""))}</span>
      <span>${ret !== null ? pct(ret) : `<span class="faint">${wk !== null ? "no result yet" : "no own record"}</span>`} <span class="small muted">${ret !== null ? `own paper record, ${wk} week${wk === 1 ? "" : "s"}` : wk !== null ? `on paper ${wk} weeks` : "scored only inside the stack and the paper Fund"}</span></span>
      ${curves[n] ? spark(curves[n]) : ""}<span class="small">${pill(tested[0], tested[1])} ${esc(String(f.verdict || "").toLowerCase())}${isNum(f.dd) ? ` · worst dip ${upct(f.dd, 1)}` : ""}</span></button>`;
  };
  return `<div class="small soft"><b>${esc(C.name)}</b>: ${on} of ${parts.length} parts trading in one book${fixed ? ", each at its fixed size" : ", shares set daily from each one's record"}${isNum(C.return) ? ` · the whole book on paper ${pct(C.return)} since ${esc(C.started || "it started")}` : ""}</div>
    <div class="pc-grid">${parts.map(card).join("")}</div><span class="small muted">Each card is that part's own paper record at mainnet prices, scored alone. How much of the account's profit each part made is not measured, so no card claims a share of it. Tap a card for how it works.</span>`;
}
// The testnet loop's last pass (/api/desk engine). A failed or unreachable try after it is shown under it; an unread log says so instead
// of "–, ? legs on the account" (2026-11-20 QA: the log's last line was "beat off" and the desk read nothing).
function lastPassKpi(eng) {
  if (!eng || (!eng.status && !eng.at)) return kpi("Last pass", DASH, `<span class="warn-t">${esc((eng && eng.error) || "the loop log has no pass yet")}</span>`, src("Testnet loop log", eng && eng.event_at ? tms(eng.event_at) : null));
  const legs = `${isNum(eng.failed) ? eng.failed + " failed · " : ""}${num(eng.real_legs || 0, 0)} legs on the account, ${num(eng.shadow_legs || 0, 0)} carried on paper`;
  const late = eng.event ? `<br><span class="warn-t small">Since then ${ago(tms(eng.event_at))}: ${esc(String(eng.event).slice(0, 120))}</span>` : "";
  return kpi("Last pass", esc(eng.status || DASH), legs + late, src("Testnet loop log", tms(eng.at)));
}

function engineNote(E, F, view) {
  const head = `${E.real_legs} markets trade on the account at ${num(E.gear || 1, 0)}x the stack's base size. ${E.shadow_legs} more are carried beside it in simulation (the HYPE hedge, and markets that are missing or too thin to fill here)`;
  if (!F || !F.ok) return `${head}. Their figure is not available: ${esc((F && F.error) || "the simulated legs could not be read")}.`;
  return `${head}: ${money(F.carried_gross, 0)} of positions at ${num(F.gear || 1, 0)}x, ${signed$(F.carried)} since the reset (${esc(resetStamp(F.since))}), perp and HYPE spot legs together, priced at ${esc(F.priced || "mainnet prices")}. ${view === "account" ? "They are not in the Account only figures above; the Full stack view adds them." : "They are in the Full stack figures above."}`;
}
function performanceHtml() {
  if (UI.money === "paper") return runnerDetailHtml(paperSel(), true);
  const X = deskCtx();
  if (!X.a) return accNote(X.A0);
  const { a: A, dk, real, S, W, FULL, FS, FW, fsOk, R0, E, opens, posUnknown, nOpen, PL, PT } = X;
  const FX = fsOk && FW.from_reset && isNum(FW.realized) && isNum(FS.carried_cost) && isNum(W.fees) && isNum(W.funding) && isNum(W.notional) ? FS : null;
  const fFees = FX ? W.fees + FS.carried_cost : null, fFund = FX ? W.funding + (FS.carried_funding || 0) : null;
  const fClosed = FX ? FW.realized + fFees - fFund - (FS.carried_other || 0) : null;
  const tot = fsOk ? FW.total : W.total_pnl, eqShown = FS ? FS.equity : A.equity, eq0 = isNum(tot) && isNum(eqShown) ? eqShown - tot : null;
  const totPct = S.win === "track" && isNum(tot) && eq0 > 0 ? tot / eq0 : null;
  const FX0 = FS && fsOk && FW.from_reset ? FS : null;
  const mshare = FX0 && isNum(FS.margin_use) ? FS.margin_use : isNum(A.margin_used) && A.equity ? A.margin_used / A.equity : null;
  const FE = FX0 && isNum((FS.exposure || {}).leverage) ? FS.exposure : null;
  const lev = FE && isNum(FE.leverage) ? FE.leverage : R0.leverage, levMax = real ? 2 : Math.max(FE ? 5 : 3, (R0.gear || 1) * 1.2), LS = FE ? FE : R0;
  const cN = FX0 ? (W.closed || 0) + (FS.carried_closed_n || 0) : W.closed || 0, cW = FX0 ? (W.wins || 0) + (FS.carried_wins || 0) : W.wins || 0, cL = FX0 ? (W.losses || 0) + (FS.carried_losses || 0) : W.losses || 0;
  const wr = FX0 ? (cN ? cW / cN : null) : W.win_rate;
  const paused = !real && E.status && E.on_account === false, stale = !real && isNum(E.age_s) && E.age_s > 2.2 * 3600;
  const banners = (paused ? `<div class="banner bad"><b>Trading is paused on the account.</b> ${esc(String(E.reason || "").replace(/^TESTNET NOT STARTED, paper only: /, "").slice(0, 220))} Open positions are held and the 5-minute stop check keeps running.</div>`
      : stale ? `<div class="banner warn"><b>The trading loop last ran ${agoS(E.age_s)}.</b> It should run every hour: check System › Status.</div>` : "")
    + (A.reset_warning ? `<div class="banner warn"><b>The reset is incomplete.</b> ${esc(A.reset_warning)}</div>` : "")
    + (A.equity_error ? `<div class="banner bad"><b>The account balance could not be read.</b> ${esc(A.equity_error)}. Equity and the figures that depend on it are left blank until the next read.</div>` : "")
    + (A.funding_error ? `<div class="banner warn"><b>Funding is not known for this read.</b> ${esc(A.funding_error)}: funding and realized P&L are left blank until the next read.</div>` : "");
  const fsLine = fsOk ? `account ${signed$(FW.account)} real fills ${FW.carried >= 0 ? "+" : "−"} ${money(Math.abs(FW.carried))} carried at mainnet prices`
    : FS && FW.from_reset ? "the account's P&L since the reset is not known, so neither is the full stack's" : FS ? "the carried legs were not being recorded when this period began: this is the account alone" : "";
  const totWhy = A.total_error && fromStart(A, S.win) ? `<span class="small ${isNum(W.total_pnl) ? "warn-t" : "err"}">${esc(A.total_error)}</span>` : "";
  const MF0 = !real && A.funding_mainnet && fromStart(A, S.win) ? A.funding_mainnet : null, MF = MF0 && MF0.matched > 0 && isNum(MF0.at_mainnet) && isNum(W.funding) ? MF0 : null, mfGap = MF ? MF.at_mainnet - MF.testnet : 0;
  const AM = !real && X.mine && dk.at_mainnet && dk.at_mainnet.ok && fromStart(A, S.win) ? dk.at_mainnet : null;
  const TM = !real && A.trades_mainnet && A.trades_mainnet.ok && A.trades_mainnet.matched > 0 && fromStart(A, S.win) ? A.trades_mainnet : null;
  const { mainnet: tmAtMain, testnet: tmAtTest } = TM || {}, pxGap = TM ? tmAtMain - tmAtTest : 0;      // the same trades priced at mainnet's and at the testnet's prices
  const base0 = fsOk && FW.from_reset ? FW.total : W.total_pnl, mnTotal = isNum(base0) ? base0 + (MF ? mfGap : 0) + pxGap : null;
  const bigGaps = AM ? (AM.rows || []).filter((r) => isNum(r.gap_bp) && Math.abs(r.gap_bp) >= 25).slice(0, 5) : [];
  const mfNote = (MF && Math.abs(mfGap) >= 1) || (TM && Math.abs(pxGap) >= 1) || (AM && isNum(AM.median_gap_bp) && AM.median_gap_bp >= 10) ? `<section class="card full"><h2>What mainnet would show</h2><p class="small soft">${MF && Math.abs(mfGap) >= 1 ? `Funding: the account paid ${signed$(MF.testnet)} since the reset; at mainnet's rates for the same coins and hours, ${signed$(MF.at_mainnet)} (${num(MF.matched, 0)} of ${num(MF.payments, 0)} payments matched${(MF.unmatched_coins || []).length ? `; kept at the testnet's amount: ${esc(MF.unmatched_coins.slice(0, 6).join(", "))}` : ""}). ` : ""}${TM ? `Prices: the same trades at mainnet's prices made ${signed$(tmAtMain)} before fees and funding, against ${signed$(tmAtTest)} at the testnet's (${num(TM.matched, 0)} of ${num(TM.coins, 0)} markets priced${(TM.missing || []).length ? `; kept at the testnet's: ${esc(TM.missing.slice(0, 6).join(", "))}` : ""}${(TM.unmarked || []).length ? `; left out of both: ${esc(TM.unmarked.slice(0, 6).join(", "))}` : ""}). ` : ""}${AM && isNum(AM.median_gap_bp) ? `Testnet prices sit a median ${num(AM.median_gap_bp, 0)} bp from mainnet's now${bigGaps.length ? ` (furthest: ${bigGaps.map((r) => `${esc(r.coin)} ${r.gap_bp > 0 ? "+" : ""}${num(r.gap_bp, 0)} bp`).join(", ")})` : ""}. ` : ""}${isNum(mnTotal) ? `With both, ${fsOk && FW.from_reset ? "the full stack" : "the account"} would be <b>${signed$(mnTotal)}</b> instead of ${signed$(base0)}.` : ""}</p></section>` : "";
  const CP = X.mine ? dk.compare || {} : {}, pc = (v) => (isNum(v) ? (v >= 0 ? "+" : "−") + Math.abs(v * 100).toFixed(2) + "%" : "–");
  const Wt = (A.windows || {}).track || {}, acctPct = isNum(Wt.total_pnl) && isNum(A.equity) && A.equity - Wt.total_pnl > 0 ? Wt.total_pnl / (A.equity - Wt.total_pnl) : null;
  const FWt = FULL && FULL.ok ? (FULL.windows || {}).track || {} : {}, fullPct = isNum(FWt.total) && isNum(FULL.equity) && FULL.equity - FWt.total > 0 ? FWt.total / (FULL.equity - FWt.total) : null;
  const SC = FULL && FULL.ok && FULL.standard && isNum(FULL.standard.capital) ? FULL.standard : null, stdPct = SC && fromStart(A, S.win) ? SC.return : null;
  const compare = !real && fromStart(A, S.win) && X.mine && dk.compare ? `<span class="small soft">account <b>${pc(acctPct)}</b> · full stack <b>${pc(fullPct)}</b>${isNum(stdPct) ? ` (<b>${pc(stdPct)}</b> on the capital it really needs)` : ""} · paper at mainnet prices <b>${CP.ok ? pc(CP.return) : "–"}</b>${CP.ok ? "" : ` <i>${esc(CP.error || "")}</i>`}</span>` : "";
  const stdNote = isNum(stdPct) && !HIDE ? `<span class="small muted"><b>Return on the capital it really needs: ${pc(stdPct)}.</b> A standard mainnet account takes no portfolio margin: spot HYPE ${money(SC.spot_hype, 0)} + margin ${money(SC.perp_margin, 0)} on ${money(SC.perp_gross, 0)} of perps (at an assumed ${num(SC.perp_lev, 0)}x, the HYPE hedge ${num(SC.hedge_lev, 0)}x) = ${money(SC.needed, 0)}.</span>` : "";
  const openPart = W.exact && isNum(W.open_pnl) ? W.open_pnl : W.open_change;
  const other = W.exact && isNum(W.residual) && Math.abs(W.residual) >= 0.005 ? ` · other ${signed$(W.residual)}` : "";
  const fsLeft = fsOk && isNum(FW.realized) && isNum(FW.open) ? FW.total - FW.realized - FW.open : null, fsOther = isNum(fsLeft) && Math.abs(fsLeft) >= 0.01 ? ` · other ${signed$(fsLeft)}` : "";
  const s = src(A0src(X), X.A0.at, X.A0.cached);
  const dialCard = (frac, big, label, sub, tone) => `<div class="card kpi"><span class="lbl">${label}</span><span class="big ${tone || ""}">${big}</span>${gauge("", isNum(frac) ? frac : null, 1, (v) => v, { barOnly: true })}<span class="note">${sub || ""}</span></div>`;
  const viewSeg = FULL ? seg("deskview", S.view, [["full", "Full stack (real + simulated)"], ["account", "Account only"]]) : "";
  // the chart: P&L, value, or against BTC, over the period chosen
  const CV = (A.curves || {})[S.win] || {}, mode0 = S.cmode || "pnl", mode = mode0 === "bench" ? "value" : mode0;
  let pts = (CV[mode] || []).slice();
  const acctPts = pts, fsPts = fsOk ? (((FS.curves || {})[S.win] || {}).pnl || []) : [];
  if (fsOk && mode0 !== "bench") pts = mode === "pnl" ? fsPts.slice() : fsPts.map((p) => [p[0], FS.equity - (FW.total - p[1])]);
  let chart;
  if (mode0 === "bench") {
    const B = dk.benchmark || {}, t0 = pts.length ? pts[0][0] : 0, accR = pts.length > 1 ? pts.map((p) => [p[0], p[1] / pts[0][1] - 1]) : [];
    let btc = (B.btc || []).filter((p) => p[0] >= t0); btc = btc.length > 1 ? btc.map((p) => [p[0], p[1] / btc[0][1] - 1]) : [];
    chart = multiChart([{ name: "Account", pts: accR, color: "#b7f0b1" }, { name: "BTC", pts: btc, color: "#8fc0ff" }], { h: 240, base: 0, fmt: (v) => (v * 100).toFixed(2) + "%", empty: "No history for this period yet.", label: "account against BTC" });
  } else {
    const C = CP, g = (FS && FS.gear) || 1, base = A.baseline_equity;
    const mline = !real && mode === "pnl" && fsOk && FW.from_reset && C.ok && (C.curve || []).length > 1 && isNum(base) ? [{ name: `Paper at mainnet prices, at the account's size${g !== 1 ? ` and ${num(g, 0)}x` : ""}`, pts: C.curve.map((x) => [x[0], x[1] * base * g]), color: "#8fc0ff" }] : [];
    const fmt = (v) => (mode === "pnl" ? kusd(v) : HIDE ? "$••••" : kusd(v));
    chart = fsOk ? multiChart([{ name: mode === "pnl" ? "Full stack P&L" : "Full-stack value", pts, color: "#b7f0b1" }, { name: mode === "pnl" ? "Account only" : "Account value", pts: acctPts, color: "#8e96a4" }, ...mline], { h: 240, base: mode === "pnl" ? 0 : undefined, fmt, label: "P&L" })
      : lineChart(pts, { zero: mode === "pnl", sign: mode === "pnl", fmt, label: mode === "pnl" ? "P&L" : "account value", empty: "The curve starts with the next reading, within a minute." });
  }
  const fsNotes = FS ? `<span class="small muted">The carried part is a simulation, not money in any account: ${num(FS.legs, 0)} legs the testnet cannot hold (perp and HYPE spot), counted from the same reset${isNum(FS.gear) && FS.gear !== 1 ? ` at the account's ${num(FS.gear, 0)}x` : ""}, priced at ${esc(FS.priced || "mainnet prices")}. Margin is the stack's own model for every leg, a portfolio-margin assumption. Account only shows the real fills alone.${(FS.stale || []).length ? ` <b>${num(FS.stale.length, 0)} leg(s) are at the shadow's last marks</b> (${esc(FS.stale.slice(0, 6).join(", "))}).` : ""}${(FS.notes || []).length ? ` <b>${FS.approximate ? "Approximate" : "Note"}:</b> ${esc(FS.notes.join("; "))}.` : ""}</span>`
    : FULL && !FULL.ok && S.view !== "account" ? `<span class="small warn-t">Full stack (real + simulated) is not available: ${esc(FULL.error || "the carried legs could not be read")}. Showing the account alone.</span>` : "";
  const AT = FS && fsOk && FW.from_reset ? FS.attribution : null;
  const v$ = (v) => (isNum(v) && Math.abs(v) >= 0.005 ? signed$(v) : "–");
  const attr = AT && AT.ok ? `<section class="card full"><h2>What earned, what cost <span class="aside small muted">since the reset · adds up to the full stack's ${signed$(AT.total)}</span></h2>${tbl([
      { h: "Part of the book", f: (g) => `<b>${esc(g.name)}</b>${g.simulated ? " " + pill("simulated") : ""}${isNum(g.size) && g.size ? `<div class="small muted">${money(g.size, 0)} held now${g.legs ? ` · ${num(g.legs, 0)} leg${g.legs === 1 ? "" : "s"}` : ""}</div>` : ""}` },
      { h: "Closed", n: 1, f: (g) => v$(g.closed) }, { h: "Costs", n: 1, f: (g) => v$(isNum(g.costs) ? -g.costs : null) }, { h: "Funding", n: 1, f: (g) => v$(g.funding) },
      { h: "Open now", n: 1, f: (g) => v$(g.open) }, { h: "Other", n: 1, f: (g) => v$(g.other) }, { h: "Total", n: 1, f: (g) => `<b>${signed$(g.total)}</b>` }], AT.groups || [])}
      <span class="small muted">Before costs the whole book made ${signed$(AT.before_costs)}; trading costs were ${money(AT.costs)}, funding ${signed$(AT.funding)}. Costs on the simulated legs are the paper venue's modelled ones.${(AT.hedge_payback || {}).days ? ` The hedge's costs are paid back by its funding in about ${num(AT.hedge_payback.days, 1)} days (an estimate).` : ""}</span></section>` : UI.money === "testnet" ? attributionHtml(dk) : "";
  // P&L by market, exposure and activity (the classic desk's Live tab)
  const bc = ((FS ? FS.by_coin : A.by_coin) || []).filter((r) => Math.abs(r.total) >= 0.005), best = bc.slice(0, 5), worst = bc.slice(-5).filter((r) => !best.includes(r)).reverse();
  const bmax = Math.max(1e-9, ...bc.map((r) => Math.abs(r.total)));
  const brow = (r) => `<div class="pl-row"><a href="#/coin/${encodeURIComponent(r.coin)}"><b>${esc(r.coin)}</b></a>${r.carried ? ' <span class="small muted">carried</span>' : ""}<span class="pl-bar"><span class="${r.total >= 0 ? "pos" : "neg"}" style="width:${(Math.abs(r.total) / bmax * 50).toFixed(1)}%"></span></span><span class="num">${signed$(r.total)}</span></div>`;
  const actv = A.activity || [], amax = Math.max(1, ...actv.map((b) => b[2])), afills = actv.reduce((x, b) => x + b[1], 0), avol = actv.reduce((x, b) => x + b[2], 0);
  const W1 = (A.windows || {})["1d"] || {}, P1 = periodLabel(A, "1d"), cost1 = isNum(W1.fees) && W1.notional ? W1.fees / W1.notional * 1e4 : null;
  const XF = FS ? FS.exposure || {} : null, XL = XF ? XF.longs : R0.longs, XS = XF ? XF.shorts : R0.shorts, lsum = (XL || 0) + (XS || 0), liq = (R0.liquidation || [])[0];
  const strats = D("/api/strategies"), papers = D("/api/papers");
  return banners + `<div class="toolbar">${seg("win", S.win, Object.entries(WIN_LABEL).map(([k, l]) => [k, k === "track" ? trackLabel(A.track_since) : l]))}<span class="pro-only">${viewSeg}</span></div>
    <section class="kpis">
      ${kpi(FS ? "Portfolio value" : "Account equity", eqv(eqShown, 2), `${HIDE ? "balance hidden" : `${isNum(A.available) ? `${money(A.available, 0)} available` : ""}${isNum(A.margin_used) ? ` · ${money(A.margin_used, 0)} margin` : ""}`}<span class="pro-only">${FS ? `<br>account ${eqv(A.equity, 2)} + carried simulated ${HIDE ? "$••••" : signed$(FS.carried)}` : ""}${A.equity_counts ? `<br>account equity counts ${esc(A.equity_counts)}` : ""}</span>`, s)}
      ${kpi(esc(`P&L · ${PL}`), `${isNum(tot) ? susd(tot, 2) : DASH}${isNum(totPct) ? ` <span class="of">${(totPct >= 0 ? "+" : "−") + Math.abs(totPct * 100).toFixed(2)}%</span>` : ""}`,
        `${totWhy}${fsOk && isNum(FW.realized) ? `realized ${signed$(FW.realized)} · open ${signed$(FW.open)}` : `realized ${signed$(W.net_realized)} · open ${signed$(openPart)}`}<span class="pro-only">${fsLine ? "<br>" + fsLine : ""}${compare ? "<br>" + compare : ""}</span>`, s)}
      ${dialCard(mshare, isNum(mshare) ? (mshare * 100).toFixed(1) + "%" : DASH, "Margin used", isNum(A.available) && !HIDE ? money(A.available, 0) + " free" : "", isNum(mshare) && mshare > 0.8 ? "down" : "")}
      ${dialCard(isNum(lev) ? lev / levMax : null, isNum(lev) ? lev.toFixed(2) + "x" : DASH, "Leverage", `long ${money(LS.longs, 0)} · short ${money(LS.shorts, 0)}`)}
    </section>
    <section class="kpis pro-only">
      ${dialCard(wr, isNum(wr) ? Math.round(wr * 100) + "%" : DASH, FX0 ? "Win rate, full stack" : "Win rate", `${cW} of ${cN} closed · ${cL} lost${W.closed ? " · profit factor " + pfx(W.profit_factor) : ""}`)}
      ${kpi(fsOk && isNum(FW.realized) ? "Realized, full stack" : "Realized", signed$(fsOk && isNum(FW.realized) ? FW.realized : W.net_realized), FX ? `closed ${signed$(fClosed)} − fees ${money(fFees)} + funding ${signed$(fFund)}` : `closed − fees + funding · ${esc(PL)}`)}
      ${kpi(FS ? "Open P&L now, full stack" : "Open P&L now", signed$(FS ? FS.upnl : A.upnl), FS ? `${nOpen} on the account ${signed$(A.upnl)} + ${num(FS.legs, 0)} carried ${signed$(FS.carried_upnl)}` : `${nOpen} positions${A.rebased && isNum(A.upnl_exchange) ? ` · ${signed$(A.upnl_exchange)} from each position's original entry` : ""}`)}
      ${FX ? kpi("Fees, funding and volume, full stack", `−${money(fFees)}`, `funding ${signed$(fFund)}${MF ? ` (account at mainnet's rates ${signed$(MF.at_mainnet)})` : ""} · volume ${money(W.notional + FS.carried_volume, 0)}`)
        : kpi("Fees, funding and volume", isNum(W.fees) ? "−" + money(W.fees) : DASH, `${isNum(W.notional) && W.notional ? (W.fees / W.notional * 1e4).toFixed(1) + " bp of volume · " : ""}funding ${signed$(W.funding)}${MF ? ` (at mainnet's rates ${signed$(MF.at_mainnet)})` : ""} · volume ${isNum(W.notional) ? money(W.notional, 0) : DASH} in ${num(W.fills || 0, 0)} fills`)}
    </section>
    <div class="row"><section class="card full"><h2>${esc(mode === "pnl" ? "Performance" : mode0 === "bench" ? "Against BTC" : "Account Value")} <span class="aside">${seg("cmode", mode0, [["pnl", "P&L"], ["value", "Value"], ["bench", "vs BTC"]])}</span></h2>${chart}
      <span class="small muted pro-only">${fromStart(A, S.win) && A.baseline_equity ? `counted from ${esc(resetStamp(A.track_since))}${HIDE ? "" : ", at " + money(A.baseline_equity, 0)}` : "realized and open together, as Hyperliquid counts it"}</span><span class="pro-only">${fsNotes}${stdNote}</span>${s}</section></div>
    <div class="row"><section class="card full"><div id="fv-perf-roi" class="fv-panel-host"></div></section></div>
    ${fsOk ? `<section class="kpis pro-only">${kpi("Account", signed$(FW.account), "real testnet fills")}${kpi("Carried, in the mainnet pilot", FW.from_reset ? signed$(FS.carried_held) : DASH, "simulated · legs the pilot would hold")}${kpi("Carried, not in the pilot", FW.from_reset ? signed$(FS.carried_not_held) : DASH, "simulated · HYPE hedge, isolated builder markets")}${kpi("Carried funding and other", FW.from_reset ? signed$(FS.carried_unsplit) : DASH, `simulated · carried, all ${signed$(FW.carried)} · full stack ${signed$(FW.total)}`)}</section>` : ""}
    ${mfNote ? `<div class="row pro-only">${mfNote}</div>` : ""}${attr ? `<div class="row pro-only">${attr}</div>` : ""}
    <div class="row"><section class="card wide"><h2>Position map <span class="aside small muted">size &amp; open P&amp;L</span></h2>${posUnknown ? '<div class="muted small">The open positions could not be read just now.</div>' : positionMap(opens)}</section>
      <section class="card"><h2>Top movers <span class="aside small muted">${esc(PT)}</span></h2>${bc.length ? `<div class="pl">${best.map(brow).join("")}${worst.length ? '<div class="pl-gap"></div>' + worst.map(brow).join("") : ""}</div>` : '<div class="muted small">No trades in this period yet.</div>'}</section></div>
    <div class="row pro-only"><section class="card"><h2>Exposure <span class="aside small muted">${XF ? `full stack · ${num(XF.positions, 0)} positions: ${num(XF.account_positions, 0)} on the account, ${num(XF.carried_positions || 0, 0)} carried` : `${nOpen} markets`}</span></h2>
        <div class="ls"><span class="l" style="width:${lsum ? (XL / lsum * 100).toFixed(1) : 50}%"><b>Long</b> ${money(XL, 0)}</span><span class="s"><b>Short</b> ${money(XS, 0)}</span></div>
        ${line("Net", signed$(XF ? XF.net : R0.net, 0))}${line("Gross", `${money(XF ? XF.gross : R0.gross, 0)}${XF ? ` <span class="small muted">account ${money(XF.account_gross, 0)}</span>` : ""}`)}
        ${line("Largest position", (R0.top || [])[0] ? `${esc(R0.top[0].coin)} ${money(R0.top[0].value, 0)} <span class="small muted">${A.equity ? (R0.top[0].value / A.equity * 100).toFixed(1) + "% of equity" : ""}</span>` : DASH)}
        ${line("Maintenance margin", `${isNum(A.maintenance) ? money(A.maintenance, 0) : DASH} <span class="small muted">${isNum(A.maintenance) && A.equity ? "equity is " + (A.equity / Math.max(1, A.maintenance)).toFixed(1) + "x this" : ""}</span>`)}
        ${line("Nearest liquidation", posUnknown || !Array.isArray(R0.liquidation) ? DASH : liq && liq.dist < 1 ? `${esc(liq.coin)} <span class="small muted">${(liq.dist * 100).toFixed(0)}% away</span>` : '<span class="small muted">none within 100%</span>')}</section>
      <section class="card"><h2>Activity <span class="aside small muted">${esc(P1)}</span></h2><div class="actbars">${actv.map((b) => `<span title="${esc(hhmmUTC(b[0]))} UTC · ${b[1]} fills · $${Math.round(b[2]).toLocaleString("en-US")} traded" class="${b[1] ? "" : "z"}" style="height:${b[1] ? Math.max(6, b[2] / amax * 100).toFixed(1) : 2}%"></span>`).join("")}</div>
        ${line("Fills", num(afills, 0))}${line("Traded", money(avol, 0))}${line(`Cost, ${esc(P1)}`, `${isNum(cost1) ? cost1.toFixed(1) + " bp fees" : DASH}${X.mine && isNum((dk.slippage || {}).mean_bp) ? ` <span class="small muted">slippage ${dk.slippage.mean_bp.toFixed(1)} bp ${esc(PT)}</span>` : ""}`)}</section></div>
    <div class="row pro-only"><section class="card full"><h2>The stack's parts <a class="aside" href="#/strategies/stacks">how each one works ›</a></h2>${engineHtml(strats, papers)}${!real && E.shadow_legs ? `<span class="small muted">${engineNote(E, FULL, S.view)}</span>` : ""}</section></div>`;
}
const A0src = (X) => X.A0.src || "the account";

/* ---- Trade › Closed trades: the classic desk's Positions tab, with its filters and the accounting downloads */
function closedHtml() {
  const A = acc(), dk = D("/api/desk") || {}, S = UI.desk;
  if (!A.ok) return accNote(A);
  const X = UI.money === "paper" ? { a: null } : deskCtx();
  const W = X.a ? X.W : {}, iso = W.since || "";
  const all = A.closed || [];
  const cl = all.filter((c) => (c.closed || "") >= iso && (S.outcome === "all" || (S.outcome === "win" ? c.pnl > 0 : c.pnl < 0)) && (!S.q || String(c.coin).toLowerCase().includes(S.q.toLowerCase())));
  const sorted = [...cl].sort(S.sortClosed === "best" ? (a, b) => b.pnl - a.pnl : S.sortClosed === "worst" ? (a, b) => a.pnl - b.pnl : (a, b) => String(b.closed || "").localeCompare(String(a.closed || "")));
  const nC = 25 * (S.more.closed || 1);
  const sum = cl.length ? `${pill(`${cl.length} positions`)} ${pill(`${Math.round((cl.filter((c) => c.pnl > 0).length / cl.length) * 100)}% won`)} ${signed$(cl.reduce((x, c) => x + (c.pnl || 0), 0))} net` : '<span class="muted small">Nothing matches.</span>';
  const FS = X.a ? X.FS : null, op = [...((FS ? FS.open : A.open) || [])].sort((a, b) => (b.upnl || 0) - (a.upnl || 0)), nO = 15 * (S.more.open || 1);
  const why = (p) => p.why || ((D("/api/testnet/markets") || {}).rows || []).filter((r) => r.where === "simulated" && r.coin === String(p.coin).replace(" spot", "")).map((r) => r.why)[0] || "";
  const s = src(A.src, A.at, A.cached), real = UI.money === "live";
  const openT = tbl([
    { h: "Position", f: (p) => `<a href="#/coin/${encodeURIComponent(String(p.coin).replace(/ spot$/, ""))}"><b>${esc(p.coin)}</b></a> ${sidePill(p.side)}${p.carried ? `<div class="small muted">carried in simulation${why(p) ? ": " + esc(why(p)) : ""}${p.pilot === false ? " · not in the mainnet pilot" : ""}</div>` : ""}` },
    { h: "Size", n: 1, f: (p) => money(p.value, 0) },
    { h: "Entry", n: 1, f: (p) => fpx(p.entry) + (isNum(p.entry_exchange) ? `<div class="small muted">${fpx(p.entry_exchange)} original entry</div>` : "") },
    { h: "Mark", n: 1, f: (p) => fpx(p.mark) + (p.marked_at ? `<div class="small warn-t">marked at ${esc(hhmmUTC(tms(p.marked_at)))} UTC</div>` : "") },
    { h: "Open P&L", n: 1, f: (p) => signed$(p.upnl) + (isNum(p.upnl_entry) ? `<div class="small muted">${signed$(p.upnl_entry)} from original entry</div>` : "") }], op.slice(0, nO), { empty: X.a && X.posUnknown ? "Not known: the open positions could not be read just now." : "No open positions." });
  const closedT = tbl([{ h: "Closed", f: (c) => when(c.closed) }, { h: "Position", f: (c) => `<b>${esc(c.coin)}</b> ${sidePill(c.side)}` },
    { h: "Entry → exit", n: 1, f: (c) => `${isNum(c.entry) ? fpx(c.entry) + " → " : ""}${fpx(c.exit)}` }, { h: "P&L", n: 1, f: (c) => signed$(c.pnl) }, { h: "Return", n: 1, f: (c) => pct(c.ret) }], sorted.slice(0, nC), { empty: "No closed positions match." });
  const acctName = real ? "Mainnet account" : UI.money === "testnet" ? "Testnet account" : `Paper book ${A.name}`;
  const exp = UI.money === "paper" ? "" : `<section class="card full"><h2>Download for accounting <span class="aside small muted">${esc(acctName)} · every record since the account began, at original entries · CSV for Excel</span></h2>
    ${VIEWER ? OWNER_ONLY_NOTE : `${X.a && X.a.conversions ? `<span class="small muted">Not counted as trading: ${num(X.a.conversions.fills, 0)} spot sales that turned ${money(X.a.conversions.notional, 0)} of tokens into dollars (last ${when(X.a.conversions.last)}), fee ${money(X.a.conversions.fees)}. They are in the "Every fill" file.</span>` : ""}
      <div class="toolbar">${["closed", "fills", "funding"].map((k) => `<a class="button ghost" href="/export/${k}.csv?account=${real ? "mainnet" : "testnet"}" download>${{ closed: "Closed positions", fills: "Every fill", funding: "Funding payments" }[k]}</a>`).join("")}</div>`}</section>`;
  return `<div class="row"><section class="card full"><h2>Open positions <span class="aside small muted">${FS ? `Full stack · ${X.nOpen} on the account, ${num(FS.legs, 0)} carried in simulation` : esc(acctName)} · best to worst open P&L</span></h2>${openT}${moreBtn("open", Math.min(nO, op.length), op.length)}${s}</section></div>
    <div class="row"><section class="card full"><h2>Closed positions <span class="aside small muted">${X.a ? esc(X.PL) : "this book"} · net of fees</span></h2>
      <div class="toolbar">${seg("outcome", S.outcome, [["all", "All"], ["win", "Wins"], ["loss", "Losses"]])}${seg("sortClosed", S.sortClosed, [["new", "Newest"], ["best", "Best"], ["worst", "Worst"]])}<input class="field" id="dk-q" placeholder="Coin" value="${esc(S.q)}" autocomplete="off" inputmode="search" aria-label="Filter by coin"></div>
      <div class="toolbar">${sum}</div>${closedT}${moreBtn("closed", Math.min(nC, sorted.length), sorted.length)}</section></div>
    ${exp ? `<div class="row">${exp}</div>` : ""}`;
}

/* ---- Trade › Model books: the classic desk's Models and Strategies tabs (every stack as a simulated book; every strategy's daily record) */
function modelsHtml() {
  const dk = D("/api/desk"), S = UI.desk;
  if (!dk) return `<div class="card">${failNote("/api/desk", null, "the model books")}</div>`;
  const P = dk.paper || {}, key = S.rankBy === "win" ? (b) => (b.stats || {}).win_rate ?? -1 : (b) => ((b.stats || {}).realized || 0) + (b.upnl || 0);
  const ranked = [...(P.books || [])].sort((a, b) => key(b) - key(a)), maxAbs = Math.max(1, ...ranked.map((b) => Math.abs(((b.stats || {}).realized || 0) + (b.upnl || 0))));
  const fl = (dk.closed || []).filter((c) => S.book === "all" || c.book === S.book), nB = 25 * (S.more.bclosed || 1), ps = P.stats || {};
  const sall = (dk.strategies || []).filter((x) => isNum(x.win_rate) && x.days >= 3);
  const sr = sall.sort(S.stratBy === "win" ? (a, b) => b.win_rate - a.win_rate || b.total - a.total : (a, b) => b.total - a.total), nS = 30 * (S.more.strat || 1);
  const s = src("Desk: paper model books", M("/api/desk").at, M("/api/desk").cached);
  return `<div class="row"><section class="card wide"><h2>Model books, best to worst <span class="aside">${seg("rankBy", S.rankBy, [["pnl", "By P&L"], ["win", "By win rate"]])}</span></h2>
      <span class="small muted">Each stack as a simulated $10,000 book at real prices, no orders. P&L here is trade P&L: realized on closed positions plus open P&L now; funding and fees are in each book's equity. Tap a book for its closed positions.</span>
      ${tbl([{ h: "#", n: 1, f: (b, i) => String(i + 1) }, { h: "Book", f: (b) => `<b>${esc(b.book)}</b>${S.book === b.book ? " " + pill("shown below", "ok") : ""}` },
        { h: "Win rate", n: 1, f: (b) => upct((b.stats || {}).win_rate, 0) }, { h: "Closed", n: 1, f: (b) => `${num((b.stats || {}).closed || 0, 0)} · ${num((b.stats || {}).wins || 0, 0)} won` },
        { h: "Profit factor", n: 1, f: (b) => ((b.stats || {}).closed ? pfx((b.stats || {}).profit_factor) : DASH) },
        { h: "Trade P&L", n: 1, f: (b) => { const tot = ((b.stats || {}).realized || 0) + (b.upnl || 0); return `${signed$(tot, 0)}<div class="bar"><i style="width:${Math.min(100, (Math.abs(tot) / maxAbs) * 100).toFixed(1)}%;background:${tot >= 0 ? "var(--up)" : "var(--down)"}"></i></div>`; } }],
        ranked, { empty: "No model books in this read.", click: (b) => `data-ui="book" data-v="${esc(S.book === b.book ? "all" : b.book)}"` })}${s}</section>
    <section class="card"><h2>${S.book === "all" ? "All model books" : esc(S.book)}: closed positions <span class="aside">${S.book !== "all" ? `<button class="ghost small" data-ui="book" data-v="all">Show all books</button>` : `<span class="small muted">${num(ps.closed || 0, 0)} closed${isNum(ps.win_rate) ? " · " + Math.round(ps.win_rate * 100) + "% won" : ""}</span>`}</span></h2>
      ${tbl([{ h: "Closed", f: (c) => when(c.closed) }, ...(S.book === "all" ? [{ h: "Book", f: (c) => `<span class="small muted">${esc(c.book)}</span>` }] : []), { h: "Position", f: (c) => `<b>${esc(c.coin)}</b> ${sidePill(c.side)}` }, { h: "P&L", n: 1, f: (c) => signed$(c.pnl) }, { h: "Return", n: 1, f: (c) => pct(c.ret) }], fl.slice(0, nB), { empty: "No closed positions match." })}${moreBtn("bclosed", Math.min(nB, fl.length), fl.length)}</section></div>
    <div class="row"><section class="card full"><h2>Strategies, best to worst <span class="aside">${seg("stratBy", S.stratBy, [["ret", "By return"], ["win", "By winning days"]])}</span></h2>
      <span class="small muted">Every strategy scored forward each day in simulation, no orders. Winning days is its share of days that made money.</span>
      ${tbl([{ h: "#", n: 1, f: (x, i) => String(i + 1) }, { h: "Strategy", f: (x) => `<b>${esc(x.name)}</b><div class="small muted">${x.up} of ${x.up + x.down} days up · worst day ${pct(x.worst)}</div>` },
        { h: "Winning days", n: 1, f: (x) => upct(x.win_rate, 0) }, { h: "Return", n: 1, f: (x) => pct(x.total) }, { h: "Max DD", n: 1, f: (x) => pct(x.max_dd, 2, false) }], sr.slice(0, nS), { empty: "No strategy has three scored days yet." })}
      ${moreBtn("strat", Math.min(nS, sr.length), sr.length)}${s}</section></div>`;
}

/* ---- Trade › Testnet account: the classic Testnet page, every control with its own flow (gear, glide, force, restart, reset, leverage,
   the runner followed, a refusal), its figures, its legs and its logs. Always the testnet account, whatever the switch shows. */
function waterfall(parts) {
  if (!parts) return '<div class="muted small">No gap measurement yet.</div>';
  const rows = Object.entries(parts).filter(([, v]) => isNum(v)), mx = Math.max(0.001, ...rows.map(([, v]) => Math.abs(v)));
  const label = { testnet_prices: "Testnet prices", tracking: "Tracking", funding_testnet: "Funding (testnet)", funding_tracking: "Funding tracking", fees: "Fees", slippage: "Slippage", paper_costs: "Paper costs", rest: "Unexplained" };
  return `<div class="wf">${rows.map(([k, v]) => `<div class="wf-row"><span>${esc(label[k] || k)}</span><div class="track"><i style="${v >= 0 ? `left:50%;width:${(v / mx) * 50}%;background:var(--up)` : `right:50%;width:${(-v / mx) * 50}%;background:var(--down)`}"></i></div><span class="num">${pct(v, 2)}</span></div>`).join("")}</div>`;
}
UI.testnetTab = "fills";
// A fill's result. The exchange's refusal arrives as its whole JSON answer ("ExchangeError: hyperliquid {"status":"ok","response":...") and
// 90 characters of it never reached the reason; a skipped order (at the size limit) was shown as failed (2026-11-20 QA). The reason the
// exchange gave is pulled out, the full text stays in the tooltip.
function fillWhy(err) {
  const e = String(err || "");
  const m = e.match(/"error"\s*:\s*"((?:[^"\\]|\\.)*)"/);
  return m ? m[1].replace(/\\"/g, '"') : e.replace(/^ExchangeError:\s*/, "");
}
function fillResult(x) {
  if (x.ok) return pill("filled", "ok");
  const e = String(x.error || ""), skip = /^skipped\b/i.test(e), why = skip ? e.replace(/^skipped:\s*/i, "") : fillWhy(e);
  return `${pill(skip ? "skipped" : "failed", skip ? "warn" : "bad")} <span class="small" title="${esc(e)}">${esc(why.length > 110 ? why.slice(0, 108) + "…" : why)}</span>`;
}

const TESTNET_ARCHIVE_READONLY = true;
function testnetHtml() {
  const t = D("/api/testnet"), tm = M("/api/testnet");
  if (!t) return `<div class="card">${failNote("/api/testnet", null, "the historical testnet archive")}</div>`;
  const s = t.summary || {}, st = t.status || {}, gap = t.gap || {}, fl = t.flags || {}, sub = t.runner ? `state/hl_core_exec/${t.runner}/testnet` : "";
  const gearPick = UI.gearPick ?? t.gear, tnPick = UI.tnPick || t.runner;
  const A = acc("testnet"), L = A.ok ? A.a : null, Wt = L ? (L.windows || {}).track || {} : {}, v = L ? (((L.curves || {}).track || {}).value || []) : [];
  const ctl = (title, text, btn) => `<div class="ctl"><div><b>${title}</b><div class="small soft">${text}</div></div><div class="toolbar">${btn}</div></div>`;
  const ctrl = VIEWER ? '<div class="muted small">View-only link: no controls.</div>'
    : TESTNET_ARCHIVE_READONLY ? '<div class="muted small" data-testnet-readonly="1"><b>Retired · Read-only historical archive.</b> Testnet execution is retired under the Paper ($0) + Live Mainnet policy; no testnet controls are active here.</div>'
    : [
    ctl("Gear", `Real legs at gear × the runner's size. Read every pass; 1 to 5.${isNum(t.gear_target) && t.gear_target !== t.gear ? ` <b class="warn-t">Moving to ${num(t.gear_target, 1)}×, one step an hour${t.gear_wait ? `; next step waits: ${esc(t.gear_wait)}` : ""}.</b> Set stops it here.` : " Set jumps at once; Glide moves one step an hour, which costs less on thin books."}`,
      `<input type="range" id="gear" min="1" max="5" step="0.5" value="${gearPick}" aria-label="Gear"><span class="num" id="gear-v">${num(gearPick, 1)}×</span><button class="caution small" id="gear-set" ${gearPick === t.gear && !isNum(t.gear_target) ? "disabled" : ""}>Set</button><button class="ghost small" id="gear-glide" ${gearPick === t.gear ? "disabled" : ""}>Glide</button>`),
    ctl("Force one pass", fl.FORCE ? "Pending: the next loop pass trades to targets, then removes the flag." : "Trade to targets on the next loop pass (after a gear or balance change).", fl.FORCE ? act("testnet.cancel_flag", { value: "FORCE" }, "Cancel", "ghost small") : act("testnet.force", {}, "Force", "caution")),
    ctl("Restart copy and watch", fl.RESTART ? "Pending: the scheduled keepalive restarts them within 15 minutes." : "Restarts on the current code, runner and gear at keepalive's next scheduled run (every 15 minutes).", fl.RESTART ? act("testnet.cancel_flag", { value: "RESTART" }, "Cancel", "ghost small") : act("testnet.restart", {}, "Restart", "caution")),
    ctl("Reset the performance count", "Counts P&amp;L, win rate and every period from now. Closes nothing.", act("testnet.reset", {}, "Reset", "danger")),
    ctl("Lower leverage at a size limit", fl.LEVERAGE_AUTO ? "On: when the exchange refuses to grow a position past the size its leverage allows, that market's leverage is stepped down one notch and the order goes again next pass." : "Off: a position that reaches the size its leverage allows stays there (the order is skipped, not failed). Turn on to let the copy step that market's leverage down and keep building.",
      fl.LEVERAGE_AUTO ? act("testnet.leverage_auto", { value: false }, "Turn off", "ghost small") : act("testnet.leverage_auto", { value: true }, "Turn on", "caution")),
    ctl("Runner followed", "Switching hands the account to another stack runner at the next restart. Request a restart afterwards.",
      `<select class="field" id="tn-runner" aria-label="Runner to follow">${(t.runners || []).map((r) => `<option ${r === tnPick ? "selected" : ""}>${esc(r)}</option>`).join("")}</select><button class="danger small" id="tn-switch" ${tnPick === t.runner ? "disabled" : ""}>Switch</button>`),
    t.runner ? ctl("Halt / flatten this account", `Per-account flags in ${esc(sub)}.`, `<a href="#/strategies/runners/${encodeURIComponent(t.runner + "/testnet")}">Open the account ›</a>`) : "",
  ].join("");
  const refused = t.refused ? `<section class="card full bad"><h2 class="down">${TESTNET_ARCHIVE_READONLY ? "Historical testnet refusal record (read-only archive)" : "The testnet copy is holding after a refusal"}</h2><pre class="block">${esc(t.refused)}</pre>${TESTNET_ARCHIVE_READONLY ? '<div class="muted small">Archive only — testnet execution is retired.</div>' : `<div class="toolbar">${act("testnet.clear_refused", { target: t.runner }, "Clear refusal", "danger")}</div>`}</section>` : "";
  const fs = t.fill_stats || {};
  const tmk = D("/api/testnet/markets");
  const live = UI.tnLive ? D("/api/testnet/live") : null;
  const liveHtml = !UI.tnLive ? "" : !live ? failNote("/api/testnet/live", null, "the testnet account on the exchange") : !live.ok ? `<div class="err">${esc(live.error)}</div>`
    : `${src("Public clearinghouse read, no key used", tms(live.at))}<section class="kpis">${kpi("Account value", eqv(live.account_value, 2))}${kpi("Unrealised P&L", susd(live.upnl, 2))}${kpi("Margin used", money(live.margin_used))}${kpi("Available", money(live.withdrawable))}</section>
      ${line("Open notional", money(live.ntl, 0))}${line("Margin in use", isNum(live.margin_share) ? (live.margin_share * 100).toFixed(1) + "%" : DASH)}
      ${tbl([{ h: "Market", f: (x) => `<b>${esc(x.coin)}</b>` }, { h: "Size", n: 1, f: (x) => `<span class="${x.qty > 0 ? "up" : "down"}">${qty(x.qty)}</span>` }, { h: "Entry", n: 1, f: (x) => px(x.entry) }, { h: "Value", n: 1, f: (x) => money(x.value, 0) },
        { h: "Unrealised", n: 1, f: (x) => susd(x.upnl, 2) }, { h: "Leverage", n: 1, f: (x) => `${esc(x.lev ?? "")}× ${esc(x.lev_type || "")}` }, { h: "Liquidation", n: 1, f: (x) => px(x.liq) }, { h: "Funding", n: 1, f: (x) => susd(isNum(x.funding_since_open) ? -x.funding_since_open : null, 2) }], live.positions || [])}`;
  const gapCell = (r) => (isNum(r.gap_bp) ? `<span class="${Math.abs(r.gap_bp) >= 100 ? "down" : Math.abs(r.gap_bp) >= 30 ? "warn-t" : "muted"}">${r.gap_bp >= 0 ? "+" : "−"}${(Math.abs(r.gap_bp) / 100).toFixed(2)}%</span>` : DASH);
  const legsT = !tmk ? failNote("/api/testnet/markets", null, "the testnet markets") : !tmk.ok ? `<div class="muted small">${esc(tmk.error || "Not read.")}</div>` : (() => {
    const why = Object.entries((tmk.simulated || {}).why || {}).sort((a, b) => b[1] - a[1]), bg = tmk.by_gear || {}, real = tmk.real || {}, sim = tmk.simulated || {};
    return `${src(`Read from the exchange · book = what rests within ${((tmk.band || 0) * 100).toFixed(1)}% of the price`, tms(tmk.at))}
      <section class="kpis">${kpi("On the account", `${num(real.legs, 0)} legs`, `${money(real.usd, 0)} in real orders, at ${num(tmk.gear, 1)}× the stack's size`)}${kpi("Simulated beside it", `${num(sim.legs, 0)} legs`, `${money(sim.usd_1x, 0)} at the stack's own size, mainnet prices`)}
        ${kpi("Open P&L from testnet pricing", signed$(real.price_effect, 0), `of ${signed$(real.upnl, 0)} open. Not bankable: the gap between the testnet's prices and mainnet's`)}${kpi("Legs one order can fill", [1, 2, 3, 5].map((g) => (bg[g] || {}).legs ?? "–").join(" · "), "at 1×, 2×, 3× and 5×")}</section>
      ${tmk.costs && tmk.costs.fills ? `<span class="small muted">Trading cost since the count was reset: ${money(tmk.costs.notional, 0)} traded in ${tmk.costs.fills} fills, <b>${money(tmk.costs.fees, 0)}</b> in fees and <b>${money(tmk.costs.slippage, 0)}</b> lost to the distance between each fill and the market price (${isNum(tmk.costs.slip_bp) ? tmk.costs.slip_bp.toFixed(0) : "–"} bp a trade).</span>` : ""}
      ${why.length ? `<span class="small muted">Why legs are simulated: ${why.map(([k, x]) => `${esc(k)} <b>${money(x, 0)}</b>`).join(" · ")}.</span>` : ""}
      ${tbl([{ h: "Market", f: (r) => `<a href="#/coin/${encodeURIComponent(r.coin)}"><b>${esc(r.coin)}</b></a> <span class="small muted">${esc(r.side)}</span>` },
        { h: "Where", f: (r) => (r.where === "account" ? pill("account", "ok") : `${pill("simulated")}<div class="small muted">${esc(r.why || "")}</div>`) },
        { h: "Leg at 1×", n: 1, f: (r) => money(r.usd_1x, 0) }, { h: "Book", n: 1, f: (r) => (isNum(r.depth_usd) ? money(r.depth_usd, 0) : DASH) },
        { h: "Fits up to", n: 1, f: (r) => (isNum(r.fits_gear) ? `<b class="${r.fits_gear >= tmk.gear ? "up" : r.fits_gear >= 1 ? "" : "down"}">${r.fits_gear >= 5 ? "5×+" : r.fits_gear.toFixed(1) + "×"}</b>` : DASH) },
        { h: "Testnet vs mainnet", n: 1, f: gapCell }, { h: "P&L from that", n: 1, f: (r) => (isNum(r.price_effect) ? signed$(r.price_effect, 0) : DASH) }], tmk.rows || [])}`;
  })();
  const TT = [["fills", "Fills"], ["skipped", "Skipped orders"], ["handover", "Copies and handovers"], ["keepalive", "Keepalive log"], ["loop", "Loop log"], ["profit", "Profitability report"]];
  const tab = UI.testnetTab;
  const body = tab === "fills" ? tbl([{ h: "Time", f: (x) => when(x.t) }, { h: "Market", f: (x) => esc(x.coin) }, { h: "Side", f: (x) => `${x.side > 0 ? pill("buy", "long") : pill("sell", "short")}${x.reduce_only ? " " + pill("reduce") : ""}` },
      { h: "Filled", n: 1, f: (x) => qty(x.filled) }, { h: "Price", n: 1, f: (x) => px(x.avg_px) }, { h: "Slippage", n: 1, f: (x) => (isNum(x.slippage_bp) ? `${num(x.slippage_bp, 2)} bp` : DASH) }, { h: "Fee", n: 1, f: (x) => money(x.fee, 4) },
      { h: "Result", f: fillResult }], t.fills || [])
    : tab === "skipped" ? tbl([{ h: "Time", f: (x) => when(x.t) }, { h: "Market", f: (x) => esc(x.coin) }, { h: "Side", f: (x) => (x.side > 0 ? "buy" : "sell") }, { h: "USD", n: 1, f: (x) => money(x.usd) }, { h: "Why", f: (x) => `<span class="small">${esc(x.why || "")}</span>` }], t.skipped || [])
    : tab === "handover" ? tbl([{ h: "Runner", f: (x) => `<b>${esc(x.runner)}</b>` }, { h: "Status", f: (x) => statusPill(x.status) }, { h: "Last pass", f: (x) => when(x.ran) }, { h: "Handover", f: (x) => (x.handover ? `${esc(x.handover.from)} → ${esc(x.handover.to)} ${when(x.handover.t)}` : DASH) }, { h: "Refusal", f: (x) => (x.refused ? `<span class="down small">${esc(String(x.refused).slice(0, 120))}</span>` : DASH) }], t.copies || [])
    : tab === "keepalive" ? `<pre class="block">${hlLog((t.keepalive || []).slice().reverse().join("\n"))}</pre>`
    : tab === "loop" ? `<pre class="block">${hlLog((t.loop_log || []).slice().reverse().join("\n"))}</pre>`
    : t.profitability ? `<span class="small muted">${esc(t.profitability.file)}</span><pre class="block">${esc(JSON.stringify(t.profitability.data, null, 1))}</pre>` : '<div class="muted small">No profitability report yet.</div>';
  return `<div class="banner" data-testnet-archive="1"><b>Historical Testnet Archive (Read-Only)</b> · Testnet execution is retired under the Paper ($0) + Live Mainnet policy. Historical records below are read-only.</div>${refused}
    <section class="card full"><h2>Testnet historical archive ${moneyPill("testnet")} ${flagPills(s.flags)} <span class="aside">${src("Testnet archive files", tm.at, tm.cached)}</span></h2>
      <span class="soft">Real orders on Hyperliquid's practice exchange with demo money that cannot be withdrawn. It copies one paper runner, each real position sized at the runner's size times the gear. Markets the testnet cannot fill are carried on paper as shadow legs.</span>
      <span>Following <b>${esc(t.runner || "nothing")}</b> at <b>${num(t.gear, 1)}×</b>. ${t.configured ? "Identity file present (never read here)." : '<span class="down">state/testnet/run.ps1 is missing: the copy cannot start.</span>'} ${t.address ? `Account <span class="mono">${esc(t.address.slice(0, 8))}…${esc(t.address.slice(-4))}</span>.` : ""}</span></section>
    <section class="kpis">
      ${kpi("Account equity", eqv(L && isNum(L.equity) ? L.equity : s.equity, 2), L && isNum(Wt.total_pnl) ? `${signed$(Wt.total_pnl)} ${esc(periodLabel(L, "track"))}` : "reading the exchange…")}
      ${kpi("Drawdown", upct(s.drawdown, 2), s.baseline_from ? `from the peak since the reset, ${money(s.peak)}${isNum(s.stop_peak) && s.stop_peak > s.peak + 0.5 ? ` · the stop still counts from the all-time peak ${money(s.stop_peak)} (${upct(s.stop_drawdown, 2)})` : ""}` : `peak ${money(s.peak)}`)}
      ${kpi(tip("Model margin", "Portfolio-margin assumption, every leg, simulated ones included: not the exchange's margin"), upct(s.margin_use, 1), isNum(s.margin_trigger) ? `target 80%, the hourly watch cuts past ${upct(s.margin_trigger, 0)}` : "")}
      ${kpi("Return vs paper", pct(gap.testnet_return), `paper modelled ${pct(gap.paper_return_modelled)} · gap ${pct(gap.gap_to_paper)}`)}</section>
    <section class="kpis">
      ${kpi(fs.since ? "Fills since the reset" : "Fills (last 150)", `${fs.ok ?? "–"} <span class="of">ok</span>`, `${fs.failed ?? 0} failed · avg slip ${num(fs.avg_slip_bp, 2)} bp`)}
      ${kpi("Copy status", statusPill(st.status), `${esc(st.cycle || "")} ${when(st.ran)}`)}
      ${kpi("Real legs", num((st.real_legs || []).length, 0), "trade on the testnet")}${kpi("Shadow legs", num((st.shadow_legs || []).length, 0), "carried on paper")}</section>
    <div class="row"><section class="card wide"><h2>Account equity <span class="aside small muted">${L ? `${esc(periodLabel(L, "track"))} · read from Hyperliquid each minute` : "the copy's journal"}</span></h2>
        ${v.length > 1 ? lineChart(v, { fmt: (x) => (HIDE ? "$••••" : kusd(x)), label: "testnet account value" }) : lineChart(s.curve || [], { fmt: (x) => (HIDE ? "$••••" : kusd(x)), label: "testnet equity" })}
        <div class="toolbar"><button class="ghost small" data-ui="tnLive" data-v="1">Read the account from the exchange</button></div>${liveHtml}</section>
      <section class="card"><h2>Controls</h2>${ctrl}</section></div>
    <div class="row"><section class="card"><h2>Why testnet differs from paper <span class="aside small muted">${esc(gap.from || "")} to ${esc(gap.to || "")}, ${num(gap.hours, 1)} h</span></h2>${waterfall(gap.parts)}<span class="small muted">${esc(gap.funding_source || "")}</span></section>
      <section class="card"><h2>Legs</h2><span class="small muted">Real legs trade on the testnet. Shadow legs are markets the testnet cannot fill (no book, priced off the oracle, or not listed) and are carried on paper. A shadow leg returns to the account as soon as its book can take it.</span>
        ${line(`Real (${(st.real_legs || []).length})`, `<span class="small">${esc((st.real_legs || []).join(", ")) || "–"}</span>`)}${line(`Shadow (${(st.shadow_legs || []).length})`, `<span class="small">${esc((st.shadow_legs || []).join(", ")) || "–"}</span>`)}
        ${t.no_book && Object.keys(t.no_book).length ? `<h3 class="small">Sent to the shadow for a day</h3><pre class="block">${esc(JSON.stringify(t.no_book, null, 1))}</pre>` : ""}</section></div>
    <div class="row"><section class="card full"><h2>Every leg, and where it trades</h2>${legsT}</section></div>
    <div class="row"><section class="card full">${seg("testnetTab", tab, TT)}${body}</section></div>`;
}

/* ---- Strategies › Runners and one runner: the classic Runners and Runner pages, with each runner's HALT and FLATTEN */
UI.runnerTab = "positions";
function runnersHtml(R) {
  const name = (R.rest || [])[0];
  if (name) return runnerDetailHtml(name);
  const r = D("/api/runners"), o = D("/api/overview"), rm = M("/api/runners");
  if (!r) return `<div class="card">${failNote("/api/runners", null, "the runners")}</div>`;
  const tn = (o && o.testnet) || {};
  const series = (r.runners || []).filter((x) => !x.error && !x.testnet && x.curve && x.curve.length > 1).map((x, i) => ({ name: x.name, pts: x.curve, color: PALETTE[i % PALETTE.length] }));
  return `<div class="row"><section class="card full"><h2>Runners <span class="aside">${seg("showInactive", UI.showInactive ? "1" : "0", [["0", "Trading now"], ["1", "Show handed-over copies"]])}</span></h2>
      <span class="small soft">The stack runners trade paper books hourly from the same targets; one of them is copied to the Hyperliquid testnet account. The 5-minute watch checks their limits between passes. Tap a runner for its page, its HALT and its FLATTEN.</span>
      ${boardTable(r.runners, {}, tn)}${src("Runner files", rm.at, rm.cached)}</section></div>
    <div class="row"><section class="card full"><h2>Equity, paper runners</h2>${multiChart(series, { h: 280, fmt: (v) => kusd(v), label: "paper runner equity" })}</section></div>`;
}
function positionsBlock(pos, ex, testnet) {
  if (!pos || !pos.length) return '<div class="muted small">Flat: no positions.</div>';
  const mx = Math.max(0.01, ...pos.map((p) => Math.abs(p.weight || 0))), groups = {};
  pos.forEach((p) => { const g = p.venue; groups[g] = groups[g] || { n: 0, net: 0 }; groups[g].n++; groups[g].net += p.notional || 0; });
  const sum = ex ? `<section class="kpis">${[["Long", money(ex.long, 0)], ["Short", money(-ex.short, 0)], ["Net", susd(ex.net, 0)], ["Gross", `${money(ex.gross, 0)} <span class="of">${num(ex.gross_x, 2)}×</span>`]].map((x) => kpi(x[0], x[1])).join("")}</section>
    <div class="small muted">${Object.entries(groups).map(([g, v]) => `${esc(g)} (${v.n}): ${susd(v.net, 0)} net`).join(" · ")}</div>` : "";
  return sum + tbl([
    { h: "Market", f: (p) => `<a href="#/coin/${encodeURIComponent(String(p.coin).replace(/ spot$/, ""))}"><b>${esc(p.coin)}</b></a>${testnet ? " " + pill(p.leg, p.leg === "real" ? "ok" : "") : ""}` },
    { h: "Side", f: (p) => `<span class="${p.side === "long" ? "up" : "down"}">${esc(p.side)}</span>` }, { h: "Quantity", n: 1, f: (p) => qty(p.qty) }, { h: "Mark", n: 1, f: (p) => px(p.px) },
    { h: "Notional", n: 1, f: (p) => susd(p.notional, 0) }, { h: "Weight of equity", f: (p) => wbar(p.weight, mx) }], pos);
}
function cyclesTable(cycles) {
  return tbl([{ h: "Ran", f: (c) => when(c.ran) }, { h: "Cycle", f: (c) => `<span class="small mono">${esc(c.cycle || "")}</span>` }, { h: "Status", f: (c) => statusPill(c.status) }, { h: "Equity", n: 1, f: (c) => money(c.equity) },
    { h: "Orders", n: 1, f: (c) => `${c.fills_ok}/${c.orders}${c.failed ? ` <span class="down">${c.failed} failed</span>` : ""}` },
    { h: "Notes", f: (c) => `<span class="small">${esc([c.reason && c.reason !== "ok" ? c.reason : "", ...(c.notes || []), ...((c.blocked || []).length ? ["gate blocked " + c.blocked.join(", ")] : [])].filter(Boolean).join(" · ").slice(0, 300))}</span>` }], cycles || []);
}
function runnerDetailHtml(name, embedded) {
  if (!name) return `<div class="card muted">No paper book picked.</div>`;
  const r = D("/api/runner", { name }), rm = M("/api/runner", { name });
  if (!r) return `<div class="card">${failNote("/api/runner", { name }, "the runner " + name)}</div>`;
  const f = r.flags || {}, testnet = r.testnet, fast = r.fast || {}, ai = accountInfo(name), ex = r.exposure;
  const ctl = (title, text, btn) => `<div class="ctl"><div><b>${title}</b><div class="small soft">${text}</div></div><div class="toolbar">${btn}</div></div>`;
  const controls = (VIEWER ? '<div class="muted small">View-only link: no controls.</div>' : ctl("Halt", f.HALT ? "Halted: no orders are sent. Its own limit flattens still fire." : "Stop every order from this runner until resumed.", f.HALT ? act("runner.halt", { target: name, value: false }, "Resume", "halt on") : act("runner.halt", { target: name, value: true }, "Halt", "halt"))
    + ctl("Flatten", f.FLATTEN ? "Flatten in force: the runner closes everything and stays flat." : "Close every position within minutes and stay flat.", f.FLATTEN ? act("runner.flatten", { target: name, value: false }, "Lift flatten", "danger on") : act("runner.flatten", { target: name, value: true }, "Flatten", "danger")))
    + (r.has_testnet ? ctl("Testnet copy", "This runner's testnet account folder.", `<a href="#/strategies/runners/${encodeURIComponent(name + "/testnet")}">Open ›</a>`) : "")
    + (testnet ? ctl("Gear, force, restart", "Account-wide testnet settings.", '<a href="#/trade/testnet">Trade › Testnet account ›</a>') : "");
  const notes = [...(r.notes || []), ...(fast.reasons || [])];
  const t = Object.entries(r.extra_applied || {}).map(([coin, w]) => ({ coin, w })).sort((a, b) => Math.abs(b.w) - Math.abs(a.w)), mx = Math.max(0.01, ...t.map((x) => Math.abs(x.w)));
  const T = UI.runnerTab, tabs = [["positions", `Positions (${(r.positions || []).length})`], ["cycles", "Cycles"], ["tickets", "Order tickets"], ["targets", "Targets"], ["raw", "Funding stops, fade legs, last run"]];
  const body = T === "cycles" ? cyclesTable(r.cycles) : T === "tickets" ? `<pre class="block">${hlLog((r.tickets || []).slice().reverse().join("\n"))}</pre>`
    : T === "targets" ? `<span class="small muted">The overlay weights applied on the last pass (share of equity).</span>${tbl([{ h: "Market", f: (x) => esc(x.coin) }, { h: "Weight", f: (x) => wbar(x.w, mx) }], t, { empty: "No overlay targets on the last pass." })}`
    : T === "raw" ? `<div class="row"><div class="card"><h2>Last run</h2><pre class="block">${esc(JSON.stringify(r.last_run, null, 1))}</pre></div><div class="card"><h2>Funding stops</h2><pre class="block">${esc(JSON.stringify(r.funding_stop, null, 1))}</pre></div><div class="card"><h2>Fade legs</h2><pre class="block">${esc(JSON.stringify(r.fade_legs_detail, null, 1))}</pre><span class="small muted">Files: ${esc((r.files || []).join(", "))}</span></div></div>`
    : positionsBlock(r.positions, ex, testnet);
  return `<section class="card full"><h2>${embedded ? "Paper book " : ""}${esc(runnerLabel(name))} ${moneyPill(ai.money)} ${flagPills(f)} <span class="aside">${embedded ? "" : '<a href="#/strategies/runners">All runners ›</a>'}</span></h2>
      <span class="soft">${esc(ai.what)} Started with ${esc(ai.start)}.</span>
      <span class="small">${statusPill(r.status)} last cycle ${when(r.ran)} (${agoS(r.ran_age_s)})${r.trigger ? ", trigger: " + esc(r.trigger) : ""}. Last traded ${agoS(r.traded_age_s)}. 5-minute watch ${statusPill(fast.status)} ${agoS(fast.age_s)}.</span>${src("Runner journal", tms(r.ran) || (isNum(r.ran_age_s) ? Date.now() - r.ran_age_s * 1000 : rm.at), rm.cached)}</section>
    <section class="kpis">${kpi(testnet ? "Equity (account + shadow)" : "Equity", eqv(r.equity, 2), `${testnet ? (isNum(r.account_equity) ? `account ${eqv(r.account_equity, 2)} · ` : "account + simulated legs · ") : ""}peak ${eqv(r.peak, 2)}`)}${kpi("Today", susd(r.day_pnl, 2), pct(r.day_return))}${kpi("Since start", pct(r.return), `from ${money(r.start_equity)}${testnet && isNum(r.account_return) ? ` · account ${pct(r.account_return)}` : ""}`)}${kpi("Drawdown", upct(r.drawdown, 2), `worst ${upct(r.max_dd, 2)}`)}</section>
    <section class="kpis">${kpi(tip("Model margin", "Portfolio-margin assumption"), upct(r.margin_use, 1), `${isNum(r.margin_trigger) ? `target 80%, the hourly watch cuts past ${upct(r.margin_trigger, 0)}` : ""}${ex ? ` · gross ${num(ex.gross_x, 2)}× · net ${num(ex.net_x, 2)}×` : ""}`)}${kpi("Funding", susd(r.funding_paid, 2), testnet ? `shadow equity ${money(r.shadow_equity)}` : "paid (−) or received (+)")}</section>
    <div class="row"><section class="card wide"><h2>Equity <span class="aside small muted">${num(r.cycles_n, 0)} journal cycles</span></h2>${lineChart(r.curve, { fmt: (v) => (HIDE ? "$••••" : kusd(v)), label: "runner equity" })}</section>
      <section class="card"><h2>Controls</h2>${controls}${notes.length ? `<h2>Notes</h2><ul class="small">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}${(r.funding_stopped || []).length ? `<span class="small muted">Funding stop holds out: ${esc(r.funding_stopped.join(", "))}</span>` : ""}</section></div>
    <div class="row"><section class="card full">${seg("runnerTab", T, tabs)}${body}</section></div>`;
}

/* ---- Strategies › Forward tests: every experiment, recorder and scorer as the status check reads them */
UI.fwdGroup = "all";
function forwardHtml() {
  const h = D("/api/health"), hm = M("/api/health");
  if (!h) return `<div class="card">${failNote("/api/health", null, "the status check")}</div>`;
  const blocks = (h.blocks || []).filter((b) => b.group !== "runner"), g = UI.fwdGroup, show = blocks.filter((b) => g === "all" || b.group === g);
  return `<section class="card full"><h2>Forward tests <span class="aside">${act("health.refresh", {}, "Check again", "ghost small")}</span></h2>
      <span class="small soft">Every forward experiment, recorder and scorer as the status check reads them (${when(h.at)}). A figure is only judged at its registered look.</span>
      ${seg("fwdGroup", g, [["all", "All"], ["forward", "Experiments"], ["books", "Books"], ["tape", "Data and recorders"]])}${src("hl_status check", tms(h.at), hm.cached)}</section>
    ${(h.bad || []).length ? `<section class="card full"><h2 class="warn-t">Needs attention</h2>${h.bad.map(attentionItem).join("")}</section>` : ""}
    <div class="hblocks">${show.map((b) => `<section class="card"><h2>${esc(b.title)}</h2>${b.text ? `<p class="small soft">${esc(b.text)}</p>` : ""}${(b.detail || []).length ? `<ul class="small">${b.detail.slice(0, 40).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}</section>`).join("") || '<div class="card muted">The status check has not finished yet.</div>'}</div>`;
}

/* ---- Strategies › Paper scoring: forward paper books scored daily, and the estate's shadow rules */
UI.papersView = "table";
function papersHtml() {
  const p = D("/api/papers"), e = D("/api/estate"), pm = M("/api/papers");
  if (!p) return `<div class="card">${failNote("/api/papers", null, "the paper books")}</div>`;
  const books = p.books || [], group = (g) => books.filter((b) => b.group === g);
  const prog = (r) => `${gauge("", r.weeks || 0, r.verdict_weeks || 12, (v) => v, { barOnly: true })}<span class="small num">${num(r.weeks, 1)}/${r.verdict_weeks} wk</span>`;
  const cols = [{ h: "Book", f: (r) => `<b>${esc(r.name)}</b>` }, { h: "Verdict", f: (r) => verdictPill(r.verdict) }, { h: "Evidence", f: prog }, { h: "Return", n: 1, f: (r) => pct(r.total_return) },
    { h: "Annualised", n: 1, tip: "Hidden under four weeks of evidence: annualising that says nothing", f: (r) => ((r.weeks || 0) < 4 ? `<span class="faint">${isNum(r.ann_return) ? "n/m" : "–"}</span>` : pct(r.ann_return, 1)) },
    { h: "Max DD", n: 1, f: (r) => upct(r.max_dd, 2) }, { h: "Worst day", n: 1, f: (r) => pct(r.worst_day) }, { h: "Verdict due", f: (r) => esc(r.verdict_due || "") }, { h: "Curve", f: (r) => spark(r.curve) }];
  const multiples = (rows) => `<div class="multiples">${rows.map((r) => `<div class="card"><h2>${esc(r.name)} <span class="aside">${pct(r.total_return)}</span></h2>${lineChart((r.curve || []).map((x) => [x[0], x[1] - 1]), { h: 90, zero: true, sign: true, fmt: (v) => (v * 100).toFixed(1) + "%", label: r.name })}<span class="small muted">${verdictPill(r.verdict)} max DD ${upct(r.max_dd, 2)}</span></div>`).join("")}</div>`;
  const view = (rows) => (UI.papersView === "table" ? tbl(cols, rows, { click: (r) => `data-strategy="${esc(r.name)}"` }) : multiples(rows));
  const rules = e ? tbl([{ h: "Rule", f: (r) => `<b>${esc(r.name)}</b>${r.design ? `<div class="small muted">${esc(r.design)}</div>` : ""}` }, { h: "Cluster", n: 1, f: (r) => esc(r.cluster) }, { h: "Verdict", f: (r) => verdictPill(r.verdict) },
    { h: "Weeks", n: 1, f: (r) => num(r.weeks, 1) }, { h: "Closed", n: 1, f: (r) => esc(r.closed ?? "–") }, { h: "Open", n: 1, f: (r) => esc(r.open ?? "–") }, { h: "Net", n: 1, f: (r) => pct(r.total_net) },
    { h: "Mean / trade", n: 1, f: (r) => (isNum(r.mean_net_bp) ? num(r.mean_net_bp, 1) + " bp" : DASH) }, { h: "Sharpe", n: 1, f: (r) => num(r.sharpe, 2) }, { h: "Due", f: (r) => esc(r.verdict_due || "") }], e.rules || []) : failNote("/api/estate", null, "the estate rules");
  return `<section class="card full"><h2>Paper scoring <span class="aside">${seg("papersView", UI.papersView, [["table", "Table"], ["charts", "Charts"]])}</span></h2>
      <span class="small soft">Forward paper books scored daily net of modelled costs. A verdict is only read at its registered window; nothing is promoted before. Core books last scored ${agoS(p.ran_age_s)}, builder-market books ${agoS(p.xyz_ran_age_s)}.</span>
      ${(p.missing || []).length ? `<div class="warn-t small">Missing: ${esc(p.missing.join(", "))}</div>` : ""}${src("Paper scoring", pm.at, pm.cached)}</section>
    <div class="row"><section class="card full"><h2>Core Hyperliquid books (${group("core").length}) <span class="aside small muted">started ${esc(p.start || "")}</span></h2>${view(group("core"))}</section></div>
    <div class="row"><section class="card full"><h2>Builder-market books (${group("builder").length}) <span class="aside small muted">xyz cross-asset perps, weekend fades and gaps</span></h2>${view(group("builder"))}</section></div>
    <div class="row"><section class="card full"><h2>Estate shadow rules (${e ? (e.rules || []).length : "…"}) <span class="aside small muted">${e ? `last run ${agoS(e.ran_age_s)}, last bar ${esc(e.last_bar || "")}; verdict at 26 weeks` : ""}</span></h2>${rules}</section></div>`;
}

/* ---- Strategies › Stat arb */
function barClose(bar) { const t = new Date(String(bar).replace(" ", "T") + "Z"); if (isNaN(t)) return String(bar); t.setUTCHours(t.getUTCHours() + 4); return t.toISOString().slice(0, 16).replace("T", " "); }
function statarbHtml() {
  const s = D("/api/statarb"), sm = M("/api/statarb");
  if (!s) return `<div class="card">${failNote("/api/statarb", null, "the stat-arb books")}</div>`;
  const btRow = (b) => b.backtest ? `${pct(b.backtest.dev_total)} <span class="small muted">Sharpe ${num(b.backtest.dev_sharpe, 2)}, before costs ${num(b.backtest.before_cost_sharpe, 2)}${b.backtest.trades != null ? `, ${b.backtest.trades} trades` : ""}${b.backtest.window ? `, order book ${esc(b.backtest.window)}` : ""}</span>` : DASH;
  const btPill = (v) => !v ? "" : /PASS|promising/i.test(v) ? pill(/promising/i.test(v) ? "promising" : "passed", "ok") : /too few/i.test(v) ? pill("too few trades yet") : pill("failed", "bad");
  const zcell = (z) => (isNum(z) ? `<span class="zbar"><span class="mid"></span><i style="left:${50 + Math.max(-1, Math.min(1, z / 4)) * 50}%;background:${Math.abs(z) >= 2 ? "var(--acid)" : "var(--text)"}"></i></span> <span class="num small">${num(z, 2)}</span>` : DASH);
  const holdAll = (s.books || []).flatMap((b) => (b.holding || []).map((h) => ({ book: b.name, ...h })));
  return `<section class="card full"><h2>Statistical arbitrage <span class="aside">${act("job.run", { target: "statarb_now", _title: "Score the stat-arb books now", _desc: "Runs the forward scoring and refreshes today's spreads.", _level: "safe" }, "Score now", "ghost small")}</span></h2>
      <span class="small soft">Spread trades across Hyperliquid's builder markets: commodities, indices, an index against its biggest stocks, currencies, sector peers, and assets listed twice. Every book here runs forward on paper from ${esc(s.start || "2026-11-16")}, with no capital and no orders, and none is in a trading stack. The first four failed their backtests; the three order-book twin books passed their first 11-day read and now have to hold up forward. None can trade on the testnet, which lists no builder markets. Last scored ${agoS(s.ran_age_s)}.</span>
      ${s.missing ? '<div class="warn-t small">Not scored yet: the hourly tick scores these every 4 hours, or press Score now.</div>' : ""}${src("Stat-arb scoring", sm.at, sm.cached)}</section>
    <section class="card full"><h2>What the tests found</h2><div class="md small">
      <p>The 15 cross-asset spreads did not come back often enough: they lost even before costs (Sharpe −1.37), so these markets drifted further apart more than they reverted over five days. <b>Assets listed twice do converge</b>: before costs the gated twin trade made Sharpe <b class="up">1.80</b>, far above random. Taker fees and spread take all of it (−0.20 after costs). The next step is to trade those gaps with resting orders instead of paying the spread, measured on the recorded order book once it holds four weeks. Rules and full results: ${guardedLink("#/system/docs/docs%2FHL_EDGE.md", "docs/HL_EDGE.md") || "<code>docs/HL_EDGE.md</code>"} sections 72 to 75.</p>
      <p><b>Then the twins were rebuilt on the recorded order book</b>, at the real bid and ask every 5 minutes instead of a 4-hour cost estimate. Real costs are about 10 bp per leg, a fraction of what the backtest charged, and over 11 days every 1 % trade made money (8 of 8, +1.1 % on $10,000). The tighter version won 19 of 20 (+1.2 %), stayed positive 5 minutes late and at double cost, and beat random sides: <b class="up">promising</b>. Eleven days is too short for a verdict, so all three run forward on paper from the live recorder, verdict at 12 weeks. They trade builder markets, which the testnet does not list, so running them for real would mean mainnet: your decision once the forward record is in.</p>
      <p class="muted">Crypto pairs on Hyperliquid were tested before these and failed too: cointegrated pairs picked from the data (<code>pairs_arb</code>, cluster 245), every coin's leftover move after the market's (<code>pca_statarb</code>, cluster 76: Sharpe 1.21 before costs, 0.30 after), the same traded slowly (<code>statarb_slow</code>, cluster 87: 0.75, just short of a pass with its holdout still unopened) and on Hyperliquid's own top 50 (<code>hl_statarb</code>: −0.80). The pattern repeats: the effect is real before costs and too small to pay a taker.</p></div></section>
    <div class="multiples">${(s.books || []).map((b) => `<section class="card"><h2>${esc(b.name)} <span class="aside">${verdictPill(b.verdict || "COLLECTING")}</span></h2><span class="small soft">${esc(b.what)}</span>
      <span class="small"><span class="muted">${b.backtest && b.backtest.window ? "First read:" : "Backtest:"}</span> ${btRow(b)} ${b.backtest ? btPill(b.backtest.verdict) : ""}</span>
      <span class="small"><span class="muted">Forward on paper:</span> ${pct(b.total_return)} over ${b.days ?? 0} days, week ${b.weeks ?? 0} of ${b.verdict_weeks ?? 12}${(b.holding || []).length ? ` · holding ${b.holding.length}` : ""}</span>
      ${lineChart((b.curve || []).map((x) => [x[0], x[1] - 1]), { h: 80, zero: true, sign: true, fmt: (v) => (v * 100).toFixed(1) + "%", empty: "Forward record starts with the first full day.", label: b.name })}</section>`).join("")}</div>
    <section class="card full"><h2>The spreads right now <span class="aside small muted">z: standard deviations from the 30-day hedge line; beyond ±2 the plain book trades it</span></h2>
      ${s.bar ? `<span class="small muted">Prices from the 4-hour bar that closed ${esc(barClose(s.bar))} UTC. Builder market prices are downloaded once a day, so this table can be up to a day behind the live market; the forward record is replayed bar by bar, so a late download delays it but does not change it.</span>` : ""}
      ${tbl([{ h: "Spread", f: (r) => `<b>${esc(r.spread)}</b><div class="small muted">${esc((r.a || []).join(" + ").replace(/xyz:/g, ""))} vs ${esc((r.b || []).join(" + ").replace(/xyz:/g, ""))}</div>` }, { h: "Family", f: (r) => esc(r.family) }, { h: "z now", f: (r) => zcell(r.z) },
        { h: "Hedge", n: 1, f: (r) => num(r.beta, 2) }, { h: "Gap vs cost", n: 1, f: (r) => (isNum(r.resid_bp) ? `${num(r.resid_bp, 0)} bp / ${num(r.round_trip_bp, 0)} bp` : DASH) },
        { h: "7-day funding", n: 1, f: (r) => (isNum(r.carry_7d_bp) ? `<span class="${r.carry_7d_bp >= 0 ? "up" : "down"}">${num(r.carry_7d_bp, 1)} bp</span>` : DASH) },
        { h: "Signal", f: (r) => (r.signal === "none" ? '<span class="faint">none</span>' : `${esc(r.signal)} ${r.gated_would_enter ? pill("gate passes", "ok") : pill("gate says no")}`) }, { h: "Liquid", f: (r) => (r.liquid ? '<span class="up">yes</span>' : '<span class="faint">no</span>') }], s.now || [], { empty: "No spreads scored yet." })}</section>
    <section class="card full"><h2>What the paper books hold</h2>${tbl([{ h: "Book", f: (h) => esc(h.book) }, { h: "Spread", f: (h) => `<b>${esc(h.spread)}</b>` }, { h: "Position", f: (h) => esc(h.side) }, { h: "Since", f: (h) => when(h.since) },
      { h: "At entry", n: 1, f: (h) => (h.gap_at_entry != null ? `gap ${num(h.gap_at_entry, 2)} %` : `z ${num(h.z_at_entry, 2)}`) }, { h: "Hedge", n: 1, f: (h) => (h.beta != null ? num(h.beta, 2) : "1 : 1") }], holdAll, { empty: "Flat: no spread is open." })}</section>`;
}

/* ---- Strategies › Fund and crypto book: the two legacy books with every book.command control of the classic page */
UI.bookTab = "fund";
function fundHtml(R) {
  const pick = (R.rest || [])[0];
  if (pick === "fund" || pick === "crypto_book") UI.bookTab = pick;
  const which = UI.bookTab, b = D("/api/book", { name: which }), bm = M("/api/book", { name: which });
  const chips = seg("bookTab", which, [["fund", "Fund"], ["crypto_book", "Crypto book"]]);
  if (!b) return `<section class="card full">${chips}${failNote("/api/book", { name: which }, "the book")}</section>`;
  const c = b.control || {}, nm = which === "fund" ? "fund" : "crypto book", h = b.health || {}, ex = b.exposure || {};
  const ctl = (title, text, btn) => `<div class="ctl"><div><b>${title}</b><div class="small soft">${text}</div></div><div class="toolbar">${btn}</div></div>`;
  const strat = (b.strategies || []).map((s) => { const off = (c.disabled_strategies || []).includes(s);
    return ctl(esc(s), `${off ? "Out of the book" : "In the book"}${b.last_cycle && b.last_cycle.budgets && isNum(b.last_cycle.budgets[s]) ? ` · risk budget ${num(b.last_cycle.budgets[s], 2)}` : ""}`,
      off ? act("book.command", { target: which, value: { cmd: "enable_strategy", strategy: s } }, "Put back", "ghost small") : act("book.command", { target: which, value: { cmd: "disable_strategy", strategy: s } }, "Take out", "caution small")); }).join("");
  const ctrl = VIEWER ? '<div class="muted small">View-only link: no controls.</div>' : `<span class="small muted">Each control drops a command for the book's next hourly cycle.</span>
    ${(b.commands_pending || []).length ? `<div class="small warn-t">${b.commands_pending.length} command${b.commands_pending.length > 1 ? "s" : ""} waiting for the next cycle: ${esc(b.commands_pending.map((x) => x.cmd).join(", "))}</div>` : ""}
    ${ctl("Trading", c.paused ? "Paused: no trades until resumed." : "Trading each hourly cycle.", c.paused ? act("book.command", { target: which, value: { cmd: "resume" } }, "Resume", "halt on") : act("book.command", { target: which, value: { cmd: "pause" } }, "Pause", "halt"))}
    ${ctl("Size multiplier", `Now ${num(c.size_multiplier ?? 1, 2)}× on every target.`, `<input class="field" id="bk-size" type="number" min="0" max="2" step="0.05" value="${esc(UI.bkSize ?? c.size_multiplier ?? 1)}" style="width:90px" aria-label="Size multiplier"><button class="caution small" id="bk-size-set">Set</button>`)}
    ${ctl("Circuit breaker", `Level ${c.level ?? 0}${c.manual_level != null ? " (manual)" : c.auto_level ? " (automatic)" : ""}. Size L1 ×0.75, L2 ×0.5, L3 ×0.25, L4 no entries, L5 flat.`, `<select class="field" id="bk-lvl" aria-label="Circuit level">${[0, 1, 2, 3, 4, 5].map((l) => `<option ${l === (UI.bkLvl ?? c.level ?? 0) ? "selected" : ""}>${l}</option>`).join("")}</select><button class="caution small" id="bk-lvl-set">Set</button>${act("book.command", { target: which, value: { cmd: "circuit_reset" } }, "Reset", "ghost small")}`)}
    ${strat}
    ${ctl("Disable a market", (c.disabled_symbols || []).length ? "Disabled: " + c.disabled_symbols.map((x) => `${esc(x)} ${act("book.command", { target: which, value: { cmd: "enable_symbol", symbol: x } }, "enable", "ghost small")}`).join(" ") : "None disabled.", `<input class="field" id="bk-sym" placeholder="e.g. DOGE" style="width:110px" value="${esc(UI.bkSym || "")}" aria-label="Market to disable"><button class="caution small" id="bk-sym-set">Disable</button>`)}
    ${ctl("Flatten", "Close every position on the next cycle.", act("book.command", { target: which, value: { cmd: "flatten_all" } }, "Flatten", "danger"))}`;
  const recent = which === "fund" ? tbl([{ h: "Cycle", f: (x) => esc(x.cycle_id) }, { h: "Equity", n: 1, f: (x) => money(x.equity) }, { h: "Level", n: 1, f: (x) => esc(x.level) }, { h: "Gross", n: 1, f: (x) => num(x.gross, 3) }, { h: "Leverage", n: 1, f: (x) => num(x.leverage, 2) },
      { h: "Budgets", f: (x) => `<span class="small">${x.budgets ? Object.entries(x.budgets).map(([k, v]) => `${esc(k)} ${num(v, 2)}`).join(" · ") : ""}</span>` }, { h: "Risk", f: (x) => (x.approved ? pill("approved", "ok") : pill(x.reason || "held", "warn")) }], b.recent || [])
    : `<pre class="block">${esc(JSON.stringify((b.recent || []).slice(0, 12), null, 1))}</pre>`;
  return `<section class="card full"><h2>${which === "fund" ? "Fund" : "Crypto book"} ${moneyPill("paper")} ${c.paused ? pill("PAUSED", "warn") : ""} ${c.level ? pill(`CIRCUIT L${c.level}`, "warn") : ""} <span class="aside">${chips}</span></h2>
      <span class="soft">${esc(ACCOUNTS[which].what)} Started with ${ACCOUNTS[which].start}; nothing here is real money. ${which === "fund" ? "Compare it with the Crypto book: same strategies, built the plain way." : "Compare it with the Fund: the same strategies run through a CIO and a risk officer."}</span>${src("Book files", bm.at, bm.cached)}</section>
    <section class="kpis">${kpi("Equity", eqv(b.equity, 2), `peak ${eqv(b.peak, 2)}`)}${kpi("Today", susd(b.day_pnl, 2), pct(b.day_return))}${kpi("Since start", pct(b.return), `from ${money(b.start_equity)}`)}${kpi("Drawdown", upct(b.drawdown, 2), `worst ${upct(b.max_dd, 2)}`)}</section>
    <section class="kpis">${kpi("Gross", `${num(ex.gross_x, 2)}×`, `net ${num(ex.net_x, 2)}× · ${ex.n ?? "?"} markets`)}${kpi("Last cycle", statusPill(h.reason || (h.consecutive_errors ? "error" : "ok")), `${agoS(b.health_age_s)} · ${h.consecutive_errors || 0} errors in a row`)}</section>
    <div class="row"><section class="card wide"><h2>Equity</h2>${lineChart(b.curve, { fmt: (v) => (HIDE ? "$••••" : kusd(v)), label: nm + " equity" })}</section><section class="card"><h2>Controls</h2>${ctrl}</section></div>
    <div class="row"><section class="card wide"><h2>Positions</h2>${positionsBlock(b.positions, b.exposure, false)}</section>
      <section class="card"><h2>Command results</h2>${(b.commands_done || []).length ? b.commands_done.map((x) => line(`<b>${esc((x.command || {}).cmd || x.file)}</b><div class="small muted">${esc(x.result || x.error || "")}</div>`, x.ok ? pill("done", "ok") : pill("refused", "bad"))).join("") : '<div class="muted small">No commands run yet.</div>'}
        ${(h.warnings || []).length ? `<h2>Warnings</h2><ul class="small">${h.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : ""}</section></div>
    <div class="row"><section class="card full"><h2>Recent cycles</h2>${recent}</section></div>`;
}

/* ---- Strategies › Stacks and shares: the classic Strategies page (every strategy, stack by stack; dynamic control; the desk's signals) */
const TESTED = {
  passed: ["proven", "ok", "Passed every test before going in: made money on past data, held up on data it was never tuned on, still made money with trading costs doubled, and beat random versions of itself."],
  promising: ["promising", "info", "Looked good in a short first read (11 days of real order book). Needs a longer live record before it counts."],
  weak: ["small edge", "warn", "Real but small results. Kept at a small size inside a stack on purpose."],
  none: ["variant", "", "A bigger, smaller or regrouped version of proven strategies, scored side by side to choose between them."],
  failed: ["didn't pass", "bad", "Missed the bar in testing. Runs on paper, or at a small share where the owner chose it; the dynamic allocator cuts it if it loses."],
};
function testedPill(t) { const k = TESTED[t] || [t, ""]; return `<span class="pill ${k[1]}" title="${esc(k[2] || "")}">${esc(k[0])}</span>`; }
function fwdCell(f) {
  if (!f) return '<span class="muted small">no forward record yet</span>';
  const bits = [];
  if (isNum(f.return)) bits.push(pct(f.return));
  if (f.weeks != null) bits.push(`<span class="small muted">week ${esc(f.weeks)}</span>`);
  if (f.trades != null) bits.push(`<span class="small muted">${esc(f.trades)} trades</span>`);
  return `${bits.join(" ")} ${f.verdict ? verdictPill(f.verdict) : ""}`;
}
const LEAD_WHY = { core_turbo_30: "in the stack as the carry lever (1x to 3x), today 2x", core_turbo_20: "the same carry at 20 % volatility; core_turbo_30 is the one wired in", hl_core: "in the stack as binance_carry plus hype_carry", full_stack_max: "every sleeve at full size: run as the stack_max paper book" };
function guideBlock(g, open = false) {
  if (!g) return "";
  const steps = (g.how || []).map((x) => `<li>${esc(x)}</li>`).join("");
  return `<details class="guide"${open ? " open" : ""}><summary class="small">How it works</summary>${steps ? `<h3 class="small">What it does, step by step</h3><ol class="small">${steps}</ol>` : ""}
    ${g.edge || g.why ? `<h3 class="small">Why it should make money</h3><p class="small soft">${esc(g.edge || g.why)}</p>` : ""}${g.risk ? `<h3 class="small">When it loses</h3><p class="small soft">${esc(g.risk)}</p>` : ""}${g.where ? `<h3 class="small">Where it runs</h3><p class="small soft">${esc(g.where)}</p>` : ""}</details>`;
}
const paperCurve = (n) => { const b = ((D("/api/papers") || {}).books || []).find((x) => x.name === n); return b && b.curve; };
/* ---- Strategies › Alpha engines: the owner's Max-Profit Turn-On Ladder (apex/max_profit_turn_on_ladder.py, inside the owner-only
   live_launch_hub of /api/cockpit). Every max-profit engine in the one order it is switched on: zero collateral first (gas only), then
   each capital stage only once the stages before it make realized profit. Each row says what is unfinished and the next step. Owner
   only (the server drops live_launch_hub for every viewer); nothing on this card arms anything. */
const LADDER_STATUS = {
  ARMED: ["armed", "ok"], READY_TO_ARM_AFTER_SOAK: ["ready after the soak", "ok"], READY_TO_ARM: ["ready to arm", "ok"],
  TURNS_ON_WITH_CORE_PILOT: ["on with the core pilot", "info"], ADVISORY_ONLY: ["advisory, never signs", ""],
  NEEDS_LANE_B_PROMOTION: ["needs its Lane B live path", "warn"], LOCKED_UNTIL_EARNED: ["locked until earned", ""],
  INCUBATING: ["incubating on paper", "info"], NEEDS_PAPER_BOOK: ["needs a paper book", "warn"], NEEDS_VENUE_RAIL: ["needs a venue rail", "warn"],
};
const LADDER_STATE = {
  FIRST_TO_TURN_ON: ["turn on first", "ok"], GAS_ONLY_NEXT: ["gas only, next", "info"], LIVE: ["live", "ok"],
  LOCKED_UNTIL_EARLIER_STAGES_PROFIT: ["locked until the stages before it profit", ""],
};
function turnOnLadderHtml() {
  if (VIEWER || isLicensed()) return "";
  const ck = D("/api/cockpit"), gm = ck && ck.grand_main_stack, hub = gm && gm.live_launch_hub, L = hub && hub.max_profit_turn_on_ladder;
  if (!L || typeof L !== "object") return "";
  const head = `<h2>Max-profit turn-on order <span class="aside small muted">zero collateral first · each capital stage once the stages before it make profit</span></h2>`;
  if (!L.available) {
    return `<section class="card full" data-turn-on-ladder="1">${head}<span class="small soft">${esc(L.note || "Not built yet: the refresh's Stage 51 writes the verified launch manifest this order is read from.")}</span></section>`;
  }
  const S = L.summary || {}, BS = S.by_status || {}, words = (v) => String(v || "").replace(/_/g, " ").toLowerCase();
  const stPill = (k, map) => pill(...(map[k] || [words(k), ""]));
  const evidence = (r) => {
    const e = r.evidence || {}, bits = [];
    if (e.oos_sharpe) bits.push(`out-of-sample Sharpe <b>${esc(e.oos_sharpe)}</b>${e.oos_rank ? ` · rank ${esc(e.oos_rank)}` : ""}${e.in_current_basket ? " · in the basket" : ""}`);
    if (e.paper_net_pnl_usd) bits.push(`paper P&amp;L <b>$${esc(e.paper_net_pnl_usd)}</b>${e.paper_closed_trades ? ` · ${esc(e.paper_closed_trades)} closed` : ""}`);
    if (e.verdict) bits.push(esc(words(e.verdict)));
    return bits.length ? `<div class="small">${bits.join("<br>")}</div>` : DASH;
  };
  const todo = (r) => `${(r.unfinished || []).length ? `<ul class="small soft ladder-todo">${r.unfinished.map((u) => `<li>${esc(u)}</li>`).join("")}</ul>` : ""}<div class="small"><b>Next:</b> ${esc(r.next_step || "")}</div>`;
  const stage = (st) => `<details class="ladder-stage" data-ladder-stage="${esc(st.stage_id)}"${st.position <= 2 ? " open" : ""}>
      <summary><b>${esc(String(st.position))}. ${esc(st.title)}</b> ${stPill(st.state, LADDER_STATE)} <span class="small muted">${(st.rows || []).length} engines</span></summary>
      <div class="small soft" style="margin:6px 0">${esc(st.unlock_rule || "")}</div>
      ${tbl([
        { h: "#", n: 1, f: (r) => esc(String(r.order)) },
        { h: "Engine", f: (r) => `<b>${esc(r.name || r.id)}</b><div class="small muted">${esc(words(r.kind))} · ${esc(r.venue || "")}</div>` },
        { h: "Status", f: (r) => stPill(r.status, LADDER_STATUS) },
        { h: "Capital", f: (r) => (r.capital_usd ? `<b>$${esc(r.capital_usd)}</b>` : "") + `<div class="small muted">${esc(r.capital_note || "")}</div>` },
        { h: "Evidence", f: evidence },
        { h: "Unfinished, then next", f: todo },
      ], st.rows || [], { empty: "Nothing in this stage." })}
    </details>`;
  const counts = [["ready now", S.ready_now], ["need a Lane B live path", BS.NEEDS_LANE_B_PROMOTION], ["incubating on paper", BS.INCUBATING],
    ["need a venue rail", BS.NEEDS_VENUE_RAIL], ["locked capital steps", BS.LOCKED_UNTIL_EARNED]].filter(([, n]) => isNum(n) && n > 0)
    .map(([t, n]) => `${esc(String(n))} ${esc(t)}`).join(" · ");
  const um = (L.unmeasured_strategy_rows || []);
  const unmeasured = um.length ? `<details class="ladder-stage" data-ladder-unmeasured="1"><summary><b>Still unmeasured across the estate</b> <span class="small muted">${um.reduce((a, u) => a + (Number(u.rows) || 0), 0)} strategy rows in the performance ledger</span></summary>
      ${tbl([{ h: "Ledger verdict", f: (u) => `<b>${esc(u.plain)}</b>` }, { h: "Rows", n: 1, f: (u) => esc(u.rows) }, { h: "What finishing it takes", f: (u) => `<span class="small soft">${esc(u.to_finish)}</span>` }], um)}
    </details>` : "";
  const off = [S.failing_oos_strategies_not_placed ? `${esc(String(S.failing_oos_strategies_not_placed))} scored strategies fail the out-of-sample bar` : "",
    S.auto_blocked_bleeders_not_placed ? `${esc(String(S.auto_blocked_bleeders_not_placed))} auto-blocked bleeder` : ""].filter(Boolean).join(" and ");
  const rungs = Array.isArray(L.complete_trade_plan_rungs) ? L.complete_trade_plan_rungs : [];
  const wfPlan = L.profit_waterfall && typeof L.profit_waterfall === "object" ? L.profit_waterfall : null;
  const wfPriorities = wfPlan && Array.isArray(wfPlan.priorities) ? wfPlan.priorities : [];
  const tradePlanHtml = (rungs.length || wfPriorities.length) ? `<details class="ladder-stage" data-ladder-rungs="1">
      <summary><b>Complete Trade Plan (Rungs 0–4) &amp; Profit Waterfall</b> <span class="small muted">${esc(String(rungs.length))} rungs · 11/11 zero-cap fleet first · exact Decimal waterfall</span></summary>
      ${rungs.length ? tbl([
        { h: "Rung", f: (rg) => `<b>${esc(rg.rung_id)}</b><div class="small muted">${esc(rg.primary_region || "")}</div>` },
        { h: "Band", f: (rg) => `<span class="mono">$${esc(rg.collateral_min_usd || "0.00")}–$${esc(rg.collateral_max_usd || "0.00")}</span><div class="small muted">${esc(words(rg.collateral_kind))}</div>` },
        { h: "Active sleeves / bots", f: (rg) => `<span class="small">${esc((rg.bots_and_sleeves || []).join(", "))}</span>` },
        { h: "Entry gate &amp; risk cap", f: (rg) => `<div class="small soft">${esc(rg.entry_gate || "")}</div><div class="small muted">${esc(rg.risk_cap || "")}</div>` },
      ], rungs) : ""}
      ${wfPriorities.length ? `<div class="small" style="margin-top:8px"><b>Profit Waterfall (Priority 1–4 · ${esc(wfPlan.net_surplus_allocation_sum_pct || "100.00")}% net surplus)</b></div>` + tbl([
        { h: "P#", n: 1, f: (p) => esc(String(p.priority)) },
        { h: "Priority", f: (p) => `<b>${esc(p.label)}</b>` },
        { h: "Share", n: 1, f: (p) => (p.allocation_pct ? `<b>${esc(p.allocation_pct)}%</b>` : "2.00x floor") },
        { h: "Deterministic rule", f: (p) => `<span class="small soft">${esc(p.rule)}</span>` },
      ], wfPriorities) : ""}
    </details>` : "";
  return `<section class="card full" data-turn-on-ladder="1">${head}
    <div class="small"><b>Realized live profit so far: ${L.realized_live_profit_usd != null ? `$${esc(L.realized_live_profit_usd)}` : "read the live ledger"}</b> <span class="soft">${esc(L.realized_live_profit_note || "")}</span></div>
    <div class="small soft" style="margin:4px 0 8px">${esc(L.owner_rule || "")} ${counts ? `Now: ${counts}.` : ""}${off ? ` Off the ladder: ${off}.` : ""}</div>
    ${(L.stages || []).map(stage).join("")}${tradePlanHtml}${unmeasured}
    <div class="small muted" style="margin-top:6px">Read from the verified launch manifest, the out-of-sample cherry-pick and the performance ledger; ${(Object.values(L.sources || {}).filter((x) => x && x.verified).length)} of 3 seals verified.</div>
  </section>`;
}

function stacksHtml() {
  const ladder = turnOnLadderHtml();
  const w51 = wave51ReadinessHtml();
  const organizer = strategyOrganizerHtml();
  const cherryPick = cherryPickDashboardHtml();
  const perfLedger = unifiedPerfLedgerHtml();
  const pillarsMap = pillarsGapMapHtml();
  const s = D("/api/strategies"), sm = M("/api/strategies");
  if (!s) return `${ladder}${w51}${organizer}${cherryPick}${perfLedger}${pillarsMap}<div class="card">${failNote("/api/strategies", null, "the strategies")}</div>`;
  const R = s.rows || {}, Dy = s.dynamic || {}, rev = Object.fromEntries(Object.entries(Dy.alias || {}).map(([k, v]) => [v, k]));
  const switchCell = (n) => {
    const k = rev[n] || n;
    if (!(Dy.sleeves || []).includes(k)) return '<span class="small muted">core</span>';
    const o = (Dy.overrides || {})[k];
    return o ? `${pill(o, o === "in" ? "ok" : "warn")} ${act("dynamic.switch", { target: k, value: "none" }, "Clear", "ghost small")}` : `${act("dynamic.switch", { target: k, value: "in" }, "In", "ghost small")} ${act("dynamic.switch", { target: k, value: "out" }, "Out", "ghost small")}`;
  };
  const partRows = (names, shares) => tbl([
    { h: "Strategy", f: (n) => `<b>${esc(n)}</b><div class="small muted">${esc((R[n] || {}).kind || "")}</div>` },
    { h: "What it does", f: (n) => `<div class="small">${esc(((R[n] || {}).guide || {}).plain || (R[n] || {}).what || "")}</div>${(R[n] || {}).guide ? guideBlock(R[n].guide) : ""}` },
    { h: "Test result", f: (n) => testedPill((R[n] || {}).tested) }, { h: "Forward so far", f: (n) => fwdCell((R[n] || {}).forward) }, { h: "Curve", f: (n) => spark(paperCurve(n)) },
    ...(shares ? [{ h: "Share today", n: 1, f: (n) => (shares[n] ? `<b>${num(shares[n].share, 2)}</b><div class="small muted" title="${esc(shares[n].why || "")}">${esc((shares[n].why || "").slice(0, 60))}</div>` : DASH) }, { h: "Switch", f: (n) => switchCell(n) }] : []),
  ], names || []);
  const stacks = (s.stacks || []).map((st) => `<section class="card full"><h2>${esc(st.name)} ${st.testnet ? moneyPill("testnet") + " on the testnet account" : moneyPill("paper")} <span class="aside small muted">${st.fully_tested} of ${st.n} strategies proven${isNum(st.equity) ? ` · equity $${num(st.equity, 0)}` : ""}${isNum(st.return) ? ` · ${pct(st.return)} since ${esc(st.started || "start")}` : ""}${isNum(st.last_24h) ? ` · ${pct(st.last_24h)} last 24 h` : ""}</span></h2>
      <span class="small soft">${esc((st.guide || {}).plain || st.what || "")}</span>${st.guide ? guideBlock(st.guide, st.testnet) : ""}${partRows(st.parts, st.shares)}</section>`).join("");
  const top = Object.values(R).filter((r) => r.forward && isNum(r.forward.return) && r.where !== "retired").sort((a, b) => b.forward.return - a.forward.return).slice(0, 15);
  const K = s.desk || {}, cells = (K.cells || []).filter((c) => isNum(c.t)).slice(0, 10);
  const dyn = `<section class="card full"><h2>Dynamic control <span class="aside small muted">decision for ${esc(Dy.day || "today")}</span></h2>
      <div class="ctl"><div><b>Admission: ${Dy.mode === "confirm" ? "you confirm each new strategy" : "automatic on evidence"}</b><div class="small soft">Cuts are always automatic. In confirm mode a strategy that earns its place pops up on this PC (and your phone, if the alert link is set), is listed below and on Home, and joins when you switch it in.</div></div>
        <div class="toolbar">${Dy.mode === "confirm" ? act("dynamic.mode", { value: "auto" }, "Switch to auto", "ghost") : act("dynamic.mode", { value: "confirm" }, "Switch to confirm", "ghost")}</div></div>
      ${line("<b>Waiting for you</b>", `<span class="small soft">${(s.notices || []).filter((x) => x.kind !== "change").map((x) => esc(x.text)).join("<br>") || "Nothing yet. A strategy reaches this list after 28 days of forward record at Sharpe 1+ with a gain (sleeves), or 4 weeks with a gain and a tested-or-promising label (paper books)."}</span>`)}
      ${line("<b>Changed today</b>", `<span class="small soft">${(Dy.changes || []).map((c) => `${esc(c.sleeve)} ${num(c.from, 3)} → ${num(c.to, 3)}: ${esc(c.why)}`).join("<br>") || "No share changed today: every sleeve is still on its starting share until its record is long enough to count."}</span>`)}
      ${line("<b>ML allocator</b>", `<span class="small soft">${esc((Dy.ml || {}).status || "not run yet")}${(Dy.ml || {}).switch ? ` · ${esc(Dy.ml.switch)}` : ""}. In shadow until its own record earns it.</span>`)}</section>`;
  const activeTnRunner = s.testnet_runner || (D("/api/overview") || {}).active_testnet_runner || "stack_core";
  return `${ladder}${w51}${organizer}${cherryPick}${perfLedger}${pillarsMap}<div class="row">${grandMainHeroHtml()}</div>
    <div class="pro-only">
    <section class="card full"><h2>Every strategy, stack by stack <span class="aside">${src("Strategy records", sm.at, sm.cached)}</span></h2><span class="small soft">Every strategy and arbitrage in APEX, stack by stack, then everything scored on paper outside the stacks. Within each list: fully tested first, then by forward return. The testnet account copies <b>${esc(activeTnRunner)}</b>. One to three weeks of forward data says very little: verdicts come at 12 or 26 weeks.</span></section>
    <div class="row"><section class="card wide"><h2>How APEX works <span class="aside small muted">the words used on this page</span></h2>${(s.overview || []).map((r) => line(`<b>${esc(r[0])}</b>`, `<span class="small soft">${esc(r[1])}</span>`)).join("") || '<div class="muted small">No glossary in this read.</div>'}</section>
      <section class="card"><h2>What the labels mean</h2>${Object.keys(TESTED).map((k) => line(testedPill(k), `<span class="small soft">${esc(TESTED[k][2])}</span>`)).join("")}</section></div>
    <div class="row"><section class="card wide"><h2>Stacks side by side <span class="aside small muted">they started on different days: compare the last 24 h, not the totals</span></h2>${tbl([
      { h: "Stack", f: (st) => `<b>${esc(st.name)}</b> ${st.testnet ? moneyPill("testnet") : ""}` }, { h: "Started", f: (st) => esc(st.started || "–") }, { h: "Since start", n: 1, f: (st) => pct(st.return) },
      { h: "Last 24 h", n: 1, f: (st) => pct(st.last_24h) }, { h: "Proven strategies", n: 1, f: (st) => `${st.fully_tested} of ${st.n}` }, { h: "Curve", f: (st) => spark(paperCurve(st.name)) }], (s.stacks || []).filter((st) => !["fund", "crypto_book"].includes(st.name)))}</section>
      <section class="card"><h2>Best forward records so far <span class="aside small muted">a ranking to watch, not a verdict</span></h2>${tbl([{ h: "Strategy", f: (r) => `<b>${esc(r.name)}</b><div class="small muted">${esc(r.kind)}</div>` }, { h: "Forward", f: (r) => fwdCell(r.forward) },
        { h: "In the testnet stack", f: (r) => ((r.stacks || []).includes(activeTnRunner) ? `${pill("yes", "ok")}${r.note ? `<div class="small muted">${esc(r.note)}</div>` : ""}` : `<span class="small muted">${esc(LEAD_WHY[r.name] || (r.kind === "Combined" ? "a combined variant: its parts are in the stack at other sizes" : "paper only"))}</span>`) }], top, { click: (r) => `data-strategy="${esc(r.name)}"` })}</section></div>
    <div class="row">${dyn}</div>${stacks}
    <section class="card full"><h2>Research desk: the newest signals <span class="aside small muted">forward only, no orders · first formal look at 28 days</span></h2>
      <span class="small soft">Tradable books built from the order-flow, wallet, TWAP, learner and Kronos signals, and the raw signals ranked by their t statistic against the bar of ${esc(String((cells[0] || {}).bar || 3.9))}. A signal must clear the bar at its look and its book must hold up before it can join a stack.</span>
      ${tbl([{ h: "Desk book", f: (b) => `<b>${esc(b.name)}</b>` }, { h: "Scored days", n: 1, f: (b) => num(b.days, 0) }, { h: "Since", f: (b) => esc(b.first || "–") }, { h: "Return", n: 1, f: (b) => pct(b.return) }], K.books || [], { empty: "No desk books yet." })}
      <h2>Strongest signals</h2>${tbl([{ h: "Signal", f: (c) => `<b>${esc(c.signal)}</b><div class="small muted">${esc(c.scorer)} · ${esc(c.source)} · ${esc(c.universe)}</div>` }, { h: "Hold", n: 1, f: (c) => (c.hold_h ? `${c.hold_h} h` : "timing") }, { h: "Days", n: 1, f: (c) => num(c.days, 0) },
        { h: "Net bp a day", n: 1, f: (c) => (isNum(c.net_bp_day) ? num(c.net_bp_day, 0) : DASH) }, { h: "t", n: 1, f: (c) => `<b>${num(c.t, 2)}</b>${c.metric === "ic" ? '<div class="small muted">of the IC</div>' : ""}` },
        { h: "Against the bar", f: (c) => (isNum(c.bar) ? (c.t >= c.bar ? pill("above, look at 28 days", "ok") : pill("below")) : pill("timing only")) }], cells, { empty: "No signals scored yet." })}
      <span class="small muted">${K.orb ? `xyz opening range: ${K.orb.days} day scored, longs ${num(K.orb.long_bp, 0)} bp over ${K.orb.long_trades} trades, shorts ${num(K.orb.short_bp, 0)} bp over ${K.orb.short_trades}. ` : ""}${K.kronos ? `Kronos price model: on since ${esc(K.kronos.since)}, ${K.kronos.days} days of forecasts, scored in the forward desk as k4 and k24.` : ""}</span></section>
    <section class="card full"><h2>Scored on paper, in no stack <span class="aside small muted">${(s.forward_only || []).length} books: no orders, scored daily so their record builds before any of them is given money</span></h2>${partRows(s.forward_only)}</section>
    </div>
    <section class="card full" data-v23-1-retired-details="1"><details><summary><b>Retired: tested and dropped (${(s.retired || []).length})</b></summary>${partRows(s.retired)}</details></section>`;
}

/* ---- Strategies › Research and registry: the classic Research page (registry, cluster verdicts, studies, ledgers) plus the idea mill */
UI.regFilter = "all"; UI.regSearch = "";
function researchHtml() {
  const R = D("/api/research"), S = D("/api/strategies"), a2 = D("/api/apex2"), rm = M("/api/research");
  if (!R) return `<div class="card">${failNote("/api/research", null, "the research records")}</div>`;
  const c = R.counts || {}, desk = (S && S.desk) || {}, lo = R.ledger_online || {};
  const job = (((D("/api/controls") || {}).jobs) || []).find((j) => j.id === "research_queue");
  const f = UI.regFilter, q = UI.regSearch.toLowerCase();
  const rows = (R.registry || []).filter((p) => (f === "all" || p.status === f) && (!q || (p.name + " " + p.evidence + " " + p.kind).toLowerCase().includes(q)));
  const vp = (v) => pill(v, { passes: "ok", fails: "bad", running: "warn", void: "" }[v] || "");
  return `<section class="kpis">
    ${kpi("Registered", num((c.shadow || 0) + (c.funded || 0) + (c.no_venue || 0), 0), "in the registry, not retired", src("Registry", rm.at, rm.cached))}
    ${kpi("Retired", num(c.retired || 0, 0), "tested and dropped", src("Registry", rm.at, rm.cached))}
    ${kpi("Forward ledger", `${num(R.ledger && R.ledger.entries, 0)} <span class="of">entries</span>`, R.ledger ? `last ${when(R.ledger.last)} · ${esc(R.ledger.kind || "")}` : "not found")}
    ${kpi("Trial count", a2 ? num(a2.trials, 0) : DASH, "every test ever run counts", a2 ? src("Registry trial count", M("/api/apex2").at) : "")}</section>
    <section class="kpis">${kpi("Online verification", statusPill(lo.verdict), esc(lo.file || "never run"))}${Object.entries(c).map(([k, v]) => kpi(esc(k.replace("_", " ")), num(v, 0), "")).join("")}</section>
    <div class="row"><section class="card full"><h2>Track record pack <span class="aside">${act("job.run", { target: "track_record", _title: "Build the track record pack", _desc: "One printable page for outside investors, every figure from the ledger's own verifier. Read-only, no network.", _level: "safe" }, "Build track record pack", "ghost small")}
      ${VIEWER ? "" : ' <a class="button ghost small" href="/track_record.html" target="_blank" rel="noopener">Open track record pack</a>'}</span></h2><span class="small soft">Capital follows evidence: every part of the estate with its status and the evidence behind it, the cluster verdicts from the estate ledger, and the hash-chained forward ledger.</span></section></div>
    <div class="row"><section class="card full"><h2>Registry (${rows.length} of ${(R.registry || []).length})</h2>
      <div class="toolbar">${seg("regFilter", f, [["all", "all"], ...Object.keys(c).map((k) => [k, k.replace("_", " ")])])}<input class="field" id="reg-q" placeholder="Search" value="${esc(UI.regSearch)}" aria-label="Search the registry"></div>
      ${tbl([{ h: "Part", f: (p) => `<b>${esc(p.name)}</b><div class="small muted mono">${esc(p.source)}</div>` }, { h: "Kind", f: (p) => esc(p.kind) },
        { h: "Status", f: (p) => pill(p.status, { funded: "ok", shadow: "warn", retired: "", infrastructure: "", no_venue: "warn" }[p.status] || "") }, { h: "Evidence", f: (p) => `<div class="small">${esc(p.evidence)}</div>` }], rows)}</section></div>
    <div class="row"><section class="card full"><h2>Studies from the research queue <span class="aside">${job ? jobButton(job) : ""}</span></h2>
      <span class="small muted">reports/research · rules fixed before each ran (docs/HL_EDGE.md). A study that passes opens its locked period once; one that passes that gets a paper book, and the self-adjusting stack admits it only on its own forward record.</span>
      ${(R.studies || []).length ? R.studies.map((x) => `<details${x.verdict === "passes" ? " open" : ""}><summary>${vp(x.verdict)} <b>${esc(x.study)}</b> <span class="small muted">${x.section ? "section " + esc(x.section) + " · " : ""}${when(x.ran)}${x.note ? " · " + esc(x.note) : ""}</span></summary><pre class="block">${esc((x.lines || []).join("\n"))}</pre></details>`).join("") : '<div class="muted small">No research runs on record.</div>'}</section></div>
    <div class="row"><section class="card full"><h2>Cluster verdicts ${guardedLink("#/system/docs/docs%2FESTATE_LEDGER.md", "docs/ESTATE_LEDGER.md ›", 'class="aside"')}</h2>${tbl([{ h: "Cluster", n: 1, f: (x) => esc(x.clusters) }, { h: "Test", f: (x) => esc(x.title) },
      { h: "", f: (x) => pill(x.tag, { pass: "ok", fail: "bad" }[x.tag] || "") }, { h: "Verdict", f: (x) => `<span class="small">${esc(x.verdict)}</span>` }], R.clusters || [], { empty: "No clusters recorded." })}
      ${R.ledger ? src(`Tamper-evident ledger: ${R.ledger.entries ?? "?"} entries, last`, tms(R.ledger.last)) : ""}</section></div>
    ${lo.tail ? `<div class="row"><section class="card full"><h2>Online ledger check, last lines</h2><pre class="block">${esc(lo.tail.join("\n"))}</pre></section></div>` : ""}
    <div class="row"><section class="card full"><h2>Signals being scored against their bar</h2>${tbl([
      { h: "Scorer", f: (x) => esc(x.scorer) }, { h: "Signal", f: (x) => `<b>${esc(x.signal)}</b>` }, { h: "Days", n: 1, f: (x) => num(x.days, 0) },
      { h: "t", n: 1, tip: "How many standard errors the result is from zero; the bar is the level it must clear", f: (x) => num(x.t, 2) }, { h: "Bar", n: 1, f: (x) => num(x.bar, 2) }], (desk.cells || []).slice(0, 12), { empty: "No signal cells in this read." })}</section></div>
    <div class="row">${ideaRunsHtml()}</div>`;
}

/* ---- Treasury › Go live: the classic Go live page, every control with its own flow. The address, the API wallet's address and the cap
   are saved with mainnet.config; arming needs the phrase the server names (ARM MAINNET $<cap>) typed in the confirmation box; Disarm,
   HALT and FLATTEN are one click away. The exchange stops' switch is not a control on the classic page either: it is shown, read-only. */
UI.mn = {};
// Wave 61: the Wave 60 live stack at a glance (war_room_viz.js renderLiveStackStatus). Read-only: each card reads its own GET /api/live/*
// feed (Wave 61 B8) on this page's refresh (every 20 s, backing off after failures, see errCooldown), plus the existing read feeds
// (/api/kill_status, /api/mainnet, the overview's intel_summary) for the partial fallbacks. A failed, cached or missing read is handed
// over as such and renders NO FEED, never green. Never read in the licensed edition. Go live is owner-only, so a view-only link never
// reads them; the renderer is still told VIEWER and then never shows owner_detail (which the PC drops for viewers anyway).
const LIVE_STACK_FEEDS = [["mt5_bridge", "/api/live/mt5_bridge"], ["stage5_7", "/api/live/stage5_7"], ["fleet_reconcile", "/api/live/fleet_reconcile"],
  ["ws_health", "/api/live/ws_health"], ["carry_fade", "/api/live/carry_runner"], ["relay_fanout", "/api/live/relay_fanout"], ["rust_kernels", "/api/live/kernels"]];
function liveStackNeeds() { return UI.edition === "terminal" || wireIsTerminal() ? [] : LIVE_STACK_FEEDS.map(([, ep]) => [ep]); }
// The browser's own wording for a read that never reached the PC ("Failed to fetch" in Chrome, "Load failed" in Safari,
// "NetworkError ..." in Firefox) is classified here, where the read happens, so the renderer only ever sees "network error: ...".
function liveStackErr(msg) { return /failed to fetch|load failed|networkerror/i.test(msg) ? "network error: " + msg : msg; }
function liveStackFeeds() {
  const out = {}, now = Date.now();
  for (const [id, ep] of LIVE_STACK_FEEDS) {
    const m = M(ep);
    if (m.err && (!m.at || (m.errAt || 0) >= m.at)) out[id] = { err: liveStackErr(String(m.err)) }; // the newest read failed: no old answer is shown
    else if (m.body !== undefined && !m.cached && m.at) out[id] = { body: m.body, read_age_s: Math.max(0, (now - m.at) / 1000) };
  }
  return out;
}
function liveStackHtml() {
  if (!(window.ApexWarRoom && typeof window.ApexWarRoom.renderLiveStackStatus === "function")) return "";
  const o = D("/api/overview"), km = M("/api/kill_status");
  const ks = D("/api/kill_status") !== undefined ? D("/api/kill_status") : (km.err ? null : undefined);
  try {
    return window.ApexWarRoom.renderLiveStackStatus({ kill_status: ks, mainnet: D("/api/mainnet") || null, intel_summary: (o && o.intel_summary) || null,
      live_feeds: liveStackFeeds() }, { theme: UI.themeId, edition: UI.edition, viewer: VIEWER });
  } catch (e) { return ""; }
}

// Wave 62 A17: Risk › Liquidation and rate desks (desk_feeds_viz.js renderDesksPanel). Read-only: it reads the five GET /api/desk/<feed> status
// feeds (#543) for owner and view-only links alike (the server drops owner_detail for a viewer) and nothing else; none of them is in the
// APEX TERMINAL licence, so that edition asks for none. A feed that is missing, refused, stale or UNKNOWN never renders green.
const DESK_FEED_PATHS = ["/api/desk/o4_alert", "/api/desk/o2_liq_map_engine", "/api/desk/o1_liquidation_shadow", "/api/desk/o3_oracle_lag", "/api/desk/r1_rate_map"];
function deskFeedNeeds() { return wireEdition() === WIRE_TERMINAL ? [] : DESK_FEED_PATHS.map((p) => [p]); }
function desksHtml() {
  const X = window.ApexDeskFeeds;
  if (!(X && typeof X.renderDesksPanel === "function")) return `<section class="card full"><h2>Liquidation &amp; rate desks</h2><div class="small muted">The desk panel script did not load.</div></section>`;
  const sources = {};
  for (const p of DESK_FEED_PATHS) { const m = M(p); sources[p.split("/").pop()] = m.body !== undefined || m.err ? { body: m.body, at: m.at, err: m.err, errAt: m.errAt } : undefined; }
  try { return X.renderDesksPanel(sources, { viewer: VIEWER, edition: UI.edition, now: Date.now() }); }
  catch (e) { return `<section class="card full"><h2>Liquidation &amp; rate desks</h2><div class="err">The desk panel could not be drawn.</div></section>`; }
}

function goliveHtml() {
  const m = D("/api/mainnet"), mm = M("/api/mainnet");
  if (!m) return `<div class="card">${failNote("/api/mainnet", null, "the mainnet pilot")}</div>`;
  const c = m.config || {}, rd = m.readiness || {}, d = m.dry_run || {}, al = m.allocation || {}, items = rd.items || [], green = items.filter((i) => i.ok).length;
  const state = m.armed ? pill("ARMED: real money", "bad") : pill("disarmed");
  const props = al.proposals || [], sleeves = Object.entries(al.sleeves || {}), ST = stopsFor("live");
  const val = (k, v) => esc(UI.mn[k] ?? v ?? "");
  const ctl = (title, text, btn) => `<div class="ctl"><div><b>${title}</b><div class="small soft">${text}</div></div><div class="toolbar">${btn}</div></div>`;
  const check = items.length ? `<p class="small"><b>${readySum(items)}</b></p>` + tbl([{ h: "", f: (i) => `<span class="dot ${i.ok ? "ok" : "bad"}"></span>` }, { h: "Check", f: (i) => `<b>${esc(i.label)}</b>` }, { h: "Who", f: readyWho }, { h: "Detail", f: readyDetail }], items)
    : '<div class="muted small">Not checked yet: press Check readiness.</div>';
  const armBtn = m.armed ? act("mainnet.disarm", {}, "Disarm", "ghost") : act("mainnet.arm", { _phrase: m.arm_phrase, _cap: c.cap_usd }, "Arm", "danger", (!items.length || (rd.ready === false && items.some((i) => !i.ok && i.key !== "armed"))) ? "disabled" : "");
  const S = D("/api/strategies"), C = S && (S.stacks || []).find((x) => x.name === "stack_combo");
  let runs = "";
  if (C) {
    const Rw = S.rows || {}, sh = C.shares || {}, fam = { Carry: [], Event: [], Trend: [], ML: [], Macro: [], Other: [] };
    (C.parts || []).forEach((n) => { const r = Rw[n] || {}, k = fam[r.kind] ? r.kind : "Other"; fam[k].push({ n, r, s: sh[n] }); });
    const famName = { Carry: "Carry: paid funding to hold hedged positions", Event: "Events: token unlocks and weekend moves", Trend: "Trend: following price", ML: "Machine learning", Macro: "Macro: indices, bonds, gold, currencies", Other: "Other" };
    runs = `<section class="card full"><h2>What real money will run <span class="aside">${pill("stack_combo", "warn")}</span></h2>
      <span class="small soft">The same book the testnet account runs now: <b>${C.n} strategies, ${C.fully_tested} proven</b>, combined into one book and netted coin by coin. Half of each share is fixed, half is set daily from each strategy's live record, so losers are cut and winners grow slowly. Real money holds the <b>smaller</b> of your approved share and today's share, so the allocator can lower real exposure but never raise it. Shares below are today's.</span>
      <div class="multiples">${Object.entries(fam).filter(([, v]) => v.length).map(([k, v]) => `<div class="card"><h2>${famName[k]}</h2>${v.sort((a, b) => ((b.s || {}).share || 0) - ((a.s || {}).share || 0)).map((x) => line(`<b>${esc(x.n)}</b> ${testedPill(x.r.tested)}<div class="small muted">${esc((x.r.guide || {}).plain || x.r.what || "")}</div>${x.r.guide ? guideBlock(x.r.guide) : ""}`,
        x.s ? (x.s.share === 0 ? '<span class="muted">held at 0</span>' : ["core_turbo_30", "binance_carry", "unlock_hl"].includes(x.n) ? num(x.s.share, 2) + "x" : num(x.s.share, 2)) : DASH)).join("")}</div>`).join("")}</div>
      <span class="small muted">Builder markets (stocks, indices, commodities) trade for real only on mainnet; on the testnet those legs run as paper.</span></section>`;
  } else runs = `<section class="card full">${failNote("/api/strategies", null, "what real money will run")}</section>`;
  const L = D("/api/mainnet/liquidity");
  const liq = !L ? failNote("/api/mainnet/liquidity", null, "mainnet's order books") : !L.ok ? `<div class="muted small">${esc(L.error || "Not read yet.")}</div>` : `<section class="kpis">
      ${kpi("Orders that fit the book", `${L.fillable} of ${L.read}`, `the first pass at the cap, ${money(L.total_usd, 0)} in all`)}${kpi("Typical cover", isNum(L.median_cover) ? Math.round(L.median_cover).toLocaleString("en-US") + "x" : DASH, "book within 0.5% ÷ order size, median")}
      ${kpi("Typical spread", isNum(L.median_spread_bp) ? L.median_spread_bp.toFixed(1) + " bp" : DASH, `widest ${isNum(L.worst_spread_bp) ? L.worst_spread_bp.toFixed(0) + " bp" : "–"}`)}${kpi("Not readable", num((L.unread || []).length, 0), esc((L.unread || []).slice(0, 4).join(", ") || "every market read"))}</section>
      ${L.tiers && !L.tiers.error && L.tiers.read ? `<span class="small muted">Position size limits: ${L.tiers.limited ? `the lowest the exchange sets at top leverage in these markets is <b>${money(L.tiers.lowest_usd, 0)}</b> (${esc(L.tiers.lowest_coin)})` : "none of these markets has one"}; the largest position here is ${money(L.tiers.largest_position_usd, 0)}. ${(L.tiers.over || []).length ? `<b class="down">Over the limit: ${esc(L.tiers.over.join(", "))}</b>` : "Nothing is near a limit."}</span>` : ""}
      <h2>Thinnest markets for this book</h2>${tbl([{ h: "Market", f: (r) => `<b>${esc(r.coin)}</b> <span class="small muted">${esc(r.side)}</span>` }, { h: "Order size", n: 1, f: (r) => money(r.usd, 0) }, { h: "Book within 0.5%", n: 1, f: (r) => money(r.depth_usd, 0) },
        { h: "Cover", n: 1, f: (r) => `<b class="${r.cover >= 5 ? "up" : r.cover >= 1 ? "" : "down"}">${r.cover >= 10 ? Math.round(r.cover).toLocaleString("en-US") : num(r.cover, 1)}x</b>` }, { h: "Spread", n: 1, f: (r) => (isNum(r.spread_bp) ? r.spread_bp.toFixed(1) + " bp" : DASH) }], L.thinnest || [])}`;
  const shutoffs = [[`${usd(m.hard_cap)} hard cap`, `The book sizes on the lower of the account's equity and your capital cap (${usd(c.cap_usd)}, code ceiling ${usd(m.hard_cap)}). Above ${usd(m.hard_cap)} needs a code change.`, true],
    ["10% drawdown stop", "Closes everything if the account falls 10% from its peak. Checked every 5 minutes.", true], ["3% daily-loss stop", "Closes everything on a 3% losing day. Checked every 5 minutes.", true],
    ["Leverage and size caps", "At most 2x gross leverage, 5% of equity in one coin, 4x turnover a day; orders that would push margin use past 80% are refused. This 80% is the real margin Hyperliquid holds on the account, with no HYPE hedge: not the testnet desk's model margin (a portfolio-margin assumption), which has an 80% target of its own.", true],
    ["Price-band check", "An order whose price is too far from the mid is refused instead of sent.", true], ["Signer lock", "The trading key can only place or cancel orders, only on mainnet, only while armed. It can never withdraw.", true],
    ["Arming", "Nothing trades until every readiness check is green and you type the arming phrase. Disarm, HALT and FLATTEN are one click, also from your phone.", true],
    ["A fault mid-flight", "If Hyperliquid does not answer, or the testnet twin misses its hour, the real account holds: stops keep running, nothing new is traded, and your phone is told after 15 minutes. If something real changes (the API wallet is removed, the account mode changes) it disarms and alerts you at once.", true],
    ["Money above the cap", "The stops watch the capped amount only, so arming is refused while the account holds more than the cap. Keep only what you want traded in this account.", true],
    ["Offline protection", "If this PC is off or offline, the stops above cannot run. Stop orders resting on Hyperliquid itself would close positions anyway. Proposed: needs your approval before it is built.", false]];
  const scaling = [["1 · First week", "$5,000 at half the testnet shares", "Day one. Each day, live fees and slippage are compared with the testnet's (Risk)."], ["2 · Full pilot", "$5,000 at full shares", "After 7 days: no stop hit, live costs no more than 1.5 times the testnet's, every order accounted for."],
    ["3 · Double", "$10,000", "After 8 weeks at full shares: net positive after fees and funding, worst drawdown under 6%, no stop hit."], ["4 · Scale", "$25,000", "After the 12-week verdicts on the carry book and the main strategies: they pass, and step 3 held for 4 more weeks."],
    ["Step back", "one step down", "Any stop hit, or two weeks below zero: shares drop a step until the record recovers."]];
  const byKey = Object.fromEntries(items.map((i) => [i.key, i]));
  const okOf = (k) => !!(byKey[k] && byKey[k].ok);
  const steps = [
    { n: 1, done: okOf("dry_run"), title: "Refresh dry run", detail: okOf("dry_run") ? "Fresh simulated first pass verified (0 orders signed)." : "Press Dry run above to verify the first pass with zero keys or orders." },
    { n: 2, done: okOf("address") && okOf("agent"), title: "Connect new HL account", detail: (okOf("address") && okOf("agent")) ? "Mainnet 0x and trade-only API wallet saved." : "Paste your Hyperliquid mainnet 0x and named trade-only API wallet 0x below (fund within your cap; >= $500 clears HL's $10 min), then press Save." },
    { n: 3, done: !!m.launcher && okOf("launcher"), title: "Place local key launcher", detail: (m.launcher && okOf("launcher")) ? "state/mainnet/run.ps1 in place (key stays off the app)." : "Copy scripts/mainnet_run.ps1.template to state/mainnet/run.ps1 and paste the named trade-only API wallet key there." },
    { n: 4, done: okOf("limits") && okOf("approved") && okOf("clock") && okOf("testnet"), title: "Safety rails & shares", detail: `${okOf("limits") ? `${usd(c.cap_usd)} cap (ceiling ${usd(m.hard_cap)}) + 10% DD / 3% day stops locked` : "Verify capital cap"} · ${okOf("approved") ? "shares approved" : "approve shares below"}.` },
    { n: 5, done: !!m.armed, title: m.armed ? "Mainnet armed" : "Arm when ready", detail: m.armed ? `Armed since ${when(m.armed.at)} at ${usd(m.armed.cap_usd)}.` : `Locked until all checks are green, then type ${m.arm_phrase || "ARM MAINNET"}.` },
  ];
  const checked = items.length > 0;
  const firstOpen = steps.find((st) => !st.done);
  const remainingOwner = items.filter((i) => !i.ok && i.key !== "armed").length;
  const wizardPill = m.armed
    ? pill("LIVE ARMED", "bad")
    : (!checked
      ? pill("NOT CHECKED YET", "warn")
      : pill(remainingOwner === 0 ? "READY TO ARM" : `${green} of ${items.length} green · ${remainingOwner} step${remainingOwner === 1 ? "" : "s"} left`, remainingOwner === 0 ? "ok" : "warn"));
  const wizardHtml = `<section class="card full" data-gl-wizard="1"><h2>New Account Launch Checklist <span class="aside">${wizardPill}</span></h2>
    <div class="gl-wizard">${steps.map((st) => {
      const cls = st.done ? "done" : (firstOpen && firstOpen.n === st.n ? "next" : "");
      return `<div class="gl-step ${cls}"><div class="gl-step-num"><span>Step ${st.n}</span><span>${st.done ? "DONE" : (cls === "next" ? "NEXT" : "WAIT")}</span></div><b>${esc(st.title)}</b><span class="small soft">${esc(st.detail)}</span></div>`;
    }).join("")}</div></section>`;
  return `<section class="card full"><h2>Go live: the real-money account ${state} <span class="aside">${act("job.run", { target: "mainnet_check", _title: "Check mainnet readiness", _desc: "Reads the mainnet account publicly, no key.", _level: "safe" }, "Check readiness", "ghost small")} ${act("job.run", { target: "mainnet_dry_run", _title: "Mainnet dry run", _desc: "What the first pass would send at the cap, on a paper copy. Nothing is signed.", _level: "safe" }, "Dry run", "ghost small")}</span></h2>
      <span class="soft">The real-money account on Hyperliquid mainnet. It runs the combined stack (half fixed best stack, half dynamic) at the shares <b>you</b> approve, sized on at most <b>${usd(c.cap_usd)}</b>, and flattens itself at a <b>${isNum(c.max_dd) ? (c.max_dd * 100).toFixed(0) : "?"} % drawdown</b> or a <b>${isNum(c.max_day) ? (c.max_day * 100).toFixed(0) : "?"} % day</b>. Cuts happen on their own; increases wait for your approval. It signs with an API wallet, which can trade and can never withdraw.</span>${src("Mainnet config and readiness", mm.at, mm.cached)}</section>
    <div class="row">${wizardHtml}</div>
    <div class="row"><section class="card wide"><h2>Readiness <span class="aside small muted">${items.length ? `${green} of ${items.length} green · checked ${when(rd.ran)}` : ""}</span></h2>${check}
        ${ctl(m.armed ? "Armed" : "Arm", m.armed ? `since ${when(m.armed.at)} at ${usd(m.armed.cap_usd)}` : `Type <code>${esc(m.arm_phrase)}</code> once every other check is green.`, armBtn)}
        ${ctl("Emergency", "Halt stops all orders. Flatten closes everything with real orders and holds it flat." + mnGlobalHaltNote(m), `${mnHaltAct(m)} ${act("mainnet.flatten", { value: !m.flatten }, m.flatten ? "Lift flatten" : "Flatten", m.flatten ? "ghost" : "danger")}`)}</section>
      <section class="card"><h2>Account</h2>
        <label class="fld"><b>Mainnet account address</b><span class="small soft">Your Hyperliquid account (public).</span><input class="field" id="mn-addr" value="${val("address", c.address)}" placeholder="0x…" ${VIEWER ? "readonly" : ""} autocomplete="off"></label>
        <label class="fld"><b>API wallet address</b><span class="small soft">Create it on app.hyperliquid.xyz → API, approve it, and put its key only in the launcher.</span><input class="field" id="mn-agent" value="${val("agent_address", c.agent_address)}" placeholder="0x…" ${VIEWER ? "readonly" : ""} autocomplete="off"></label>
        <label class="fld"><b>Capital cap</b><span class="small soft">At most ${usd(m.hard_cap)}. Changing it disarms.</span><input class="field" id="mn-cap" type="number" min="100" max="${esc(m.hard_cap)}" step="100" value="${val("cap_usd", c.cap_usd)}" ${VIEWER ? "readonly" : ""}></label>
        ${VIEWER ? "" : '<div class="toolbar"><button class="ghost" id="mn-save">Save</button></div>'}
        <span class="small muted">Key launcher: ${m.launcher ? pill("in place", "ok") : pill("missing", "warn")} <code>state/mainnet/run.ps1</code>. Copy <code>scripts/mainnet_run.ps1.template</code> to <code>state/mainnet/run.ps1</code>, paste the named API wallet's key where it says, and start it with <b>APEX Mainnet.bat</b>. The key never goes into this app.</span>
        <h2>Exchange stops</h2>${ST ? `${line("Stop on every leg", `${ST.on ? pill("on", "ok") : pill("off")} ${isNum(ST.pct) ? `<span class="small muted">${upct(ST.pct, 0)} from price</span>` : ""}`)}<span class="small muted">Read only, as on the classic page: the switch is ${esc(ST.switch || "exch_stops in state/mainnet/config.json")}, set outside this app. Risk shows every resting stop.</span>` : failNote("/api/apex2", null, "the exchange stop record")}</section></div>
    <div class="row"><section class="card full"><h2>What would trade <span class="aside small muted">${d.ran ? `dry run ${when(d.ran)} · ${d.orders} orders · gross ${num(d.gross, 2)}× · ${d.preview ? "preview: nothing approved yet, so this is what approving every share would send" : d.ok ? "passed" : "did not pass"}` : "No dry run yet."}</span></h2>
      ${(d.legs || []).length ? tbl([{ h: "Market", f: (r) => `<b>${esc(r.coin)}</b>` }, { h: "Side", f: (r) => (r.side > 0 ? pill("buy", "long") : pill("sell", "short")) }, { h: "USD", n: 1, f: (r) => money(Math.abs(r.usd), 2) }], d.legs.slice(0, 40)) : '<div class="muted small">Run the dry run to see the first pass.</div>'}
      ${(d.builder_traded || []).length ? `<span class="small muted">Commodities and indices in the pilot: <b>${esc(d.builder_traded.map((x) => x.replace("xyz:", "")).join(", "))}</b>. These are builder markets: they trade only when the mainnet account is a <b>unified account</b> (one USDC balance for everything). On any other account mode the loop skips them and the rest trades as shown.</span>` : ""}
      ${(d.builder_skipped || []).length ? `<span class="small muted">Left out for now: ${esc(d.builder_skipped.map((x) => x.replace("xyz:", "")).join(", "))}. These take isolated margin only, at up to 50× on the exchange's side, and how a unified account reports that margin has to be measured on the live account first.</span>` : ""}
      ${(d.notes || []).length ? `<span class="small muted">${esc(d.notes.join(" · "))}</span>` : ""}</section></div>
    <div class="row"><section class="card full"><h2>Shares: testnet now and what real money may hold <span class="aside small muted">Carry lever ${num((al.carry || {}).mult, 2)}× on the testnet, ${num(al.mainnet_carry, 2)}× approved for mainnet</span></h2>
      <span class="small muted">Shares move by confidence: a sleeve's live Sharpe counts in proportion to its days against 90 days of its tested prior, so a week of luck barely moves it. ML allocator (shadow): ${esc((al.ml || {}).status || "not run yet")}${(al.ml || {}).switch ? ` · ${esc(al.ml.switch)}` : ""}${(al.ml || {}).applied ? ' · <b class="up">applied</b>' : " · not applied until its own record earns it"}.</span>
      ${m.allocation_error ? `<div class="err">${esc(m.allocation_error)}</div>` : ""}
      ${props.length ? ctl(`${props.length} increase${props.length > 1 ? "s" : ""} waiting for you`, "The testnet allocation holds more than real money is allowed. Approve one at a time below, or all at once.", act("mainnet.approve", { target: "all" }, "Approve all", "danger")) : ""}
      ${tbl([{ h: "Sleeve", f: (r) => `<b>${esc(r[0])}</b><div class="small muted">${esc(r[1].why || "")}</div>` }, { h: "Testnet share", n: 1, f: (r) => num(r[1].share, 2) }, { h: "Mainnet share", n: 1, f: (r) => num(r[1].mainnet, 2) },
        { h: "Share", f: (r) => `${gauge("", r[1].mainnet, Math.max(r[1].share || 0, r[1].mainnet || 0, 0.01), (v) => v, { barOnly: true })}` },
        { h: "Forward", n: 1, f: (r) => (r[1].days ? `${r[1].days} d · Sharpe ${num(r[1].sharpe, 2)}` : DASH) }, { h: "", f: (r) => (r[1].share > r[1].mainnet + 1e-9 ? act("mainnet.approve", { target: r[0] }, "Approve", "ghost small") : "") }], sleeves)}</section></div>
    <div class="row"><section class="card full"><h2>Live book</h2>${((m.book || {}).journal || []).length ? tbl([{ h: "Pass", f: (j) => when(j.ran) }, { h: "Status", f: (j) => statusPill(j.status) }, { h: "Orders", n: 1, f: (j) => num((j.orders || []).length, 0) }, { h: "Failed", n: 1, f: (j) => num(j.failed || 0, 0) }, { h: "Equity", n: 1, f: (j) => eqv(j.equity, 2) }], m.book.journal.slice().reverse()) : '<div class="muted small">No live pass yet.</div>'}</section></div>
    <div class="row">${runs}</div>
    <div class="row"><section class="card wide"><h2>Hard shut-offs <span class="aside small muted">built in, tested, not changeable from the app</span></h2>${shutoffs.map((r) => line(`<b>${r[0]}</b><div class="small soft">${r[1]}</div>`, pill(r[2] ? "in place" : "proposed", r[2] ? "ok" : "warn"))).join("")}</section>
      <section class="card"><h2>Security checklist <span class="aside small muted">your accounts: do these once</span></h2><ul class="small soft">
        <li>Two-factor sign-in on the wallet or email that owns the Hyperliquid account.</li><li>Two-factor sign-in on your Tailscale account (it controls who reaches this app).</li>
        <li>Trade with an API wallet only: it cannot withdraw. Never put the main wallet's key on this PC.</li><li>A Windows password on this PC, and BitLocker on its drive: the launcher file holds the trading key.</li>
        <li>Keep the ntfy topic and team links private; remove a link the moment someone leaves.</li><li>Set Windows to never sleep while plugged in, and keep the PC on a UPS if power is unreliable.</li></ul></section></div>
    <div class="row"><section class="card full"><h2>Mainnet liquidity <span class="aside small muted">the dry run's orders against Hyperliquid mainnet's own order books · no key used</span></h2>${liq}</section></div>
    <div class="row"><section class="card full"><h2>Scaling plan <span class="aside">${pill("draft for your decision", "warn")}</span></h2><span class="small muted">How real money would grow, step by step, only when the record earns it. Nothing here happens on its own: each step is your approval on this page.</span>
      ${tbl([{ h: "Step", f: (r) => `<b>${r[0]}</b>` }, { h: "Capital", f: (r) => r[1] }, { h: "Move up when", f: (r) => `<span class="small">${r[2]}</span>` }], scaling)}</section></div>`;
}

/* ---- Treasury › Portfolio: the classic Portfolio page (accounts watched, and the builder: a what-if lab that trades nothing) */
UI.pf = { picks: null, method: "erc", capital: 5000, cap: 0.4, showVariants: false };
const pfMean = (a) => a.reduce((x, y) => x + y, 0) / a.length;
const pfStd = (a) => { const m = pfMean(a); return Math.sqrt(a.reduce((x, y) => x + (y - m) ** 2, 0) / Math.max(1, a.length - 1)); };
function pfCorr(a, b) { const ma = pfMean(a), mb = pfMean(b); let n = 0, da = 0, db = 0; for (let i = 0; i < a.length; i++) { n += (a[i] - ma) * (b[i] - mb); da += (a[i] - ma) ** 2; db += (b[i] - mb) ** 2; } return da && db ? n / Math.sqrt(da * db) : 0; }
function pfAlign(PF, names) {        // a day counts when at least 60 % of the picks have a record; a pick with no record that day counts as flat
  const R = PF.returns, has = (n, i) => R.series[n] && R.series[n][i] !== null && R.series[n][i] !== undefined;
  const need = Math.max(1, Math.ceil(names.length * 0.6)), idx = R.dates.map((_, i) => i).filter((i) => names.filter((n) => has(n, i)).length >= need);
  const full = idx.filter((i) => names.every((n) => has(n, i))).length;
  return { dates: idx.map((i) => R.dates[i]), full, cols: Object.fromEntries(names.map((n) => [n, idx.map((i) => (has(n, i) ? R.series[n][i] : 0))])) };
}
function pfStats(r) {
  if (r.length < 2) return { days: r.length };
  let eq = 1, pk = 1, dd = 0; for (const x of r) { eq *= 1 + x; pk = Math.max(pk, eq); dd = Math.max(dd, 1 - eq / pk); }
  const m = pfMean(r), sd = pfStd(r);
  return { days: r.length, total: eq - 1, ann: m * 365, vol: sd * Math.sqrt(365), sharpe: sd ? (m / sd) * Math.sqrt(365) : null, maxdd: dd, up: r.filter((x) => x > 0).length / r.length };
}
function pfModel(names, cols) {      // short records lie: correlations pulled towards their average and returns towards zero, harder the fewer days
  const T = cols[names[0]].length, n = names.length, sd = names.map((k) => pfStd(cols[k]) || 1e-6);
  const C = names.map((a) => names.map((b) => (a === b ? 1 : pfCorr(cols[a], cols[b]))));
  let avg = 0, c = 0; for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) { avg += C[i][j]; c++; } avg = c ? avg / c : 0;
  const delta = Math.min(0.9, Math.max(0.3, 1 - T / 60));
  const S = names.map((_, i) => names.map((_, j) => (i === j ? sd[i] ** 2 : ((1 - delta) * C[i][j] + delta * avg) * sd[i] * sd[j])));
  return { S, mu: names.map((k) => pfMean(cols[k]) * (T / (T + 90))), sd, delta, avgCorr: avg, T };
}
const mvx = (S, w) => S.map((row) => row.reduce((x, s, j) => x + s * w[j], 0));
const dotx = (a, b) => a.reduce((x, v, i) => x + v * b[i], 0);
function project(w, cap) {
  let v = w.map((x) => Math.max(0, x)); if (v.every((x) => x === 0)) v = w.map(() => 1);
  for (let k = 0; k < 50; k++) { const s = v.reduce((a, b) => a + b, 0); v = v.map((x) => x / s); const over = v.filter((x) => x > cap + 1e-12).length; if (!over) break;
    const free = v.map((x) => x < cap - 1e-12), excess = v.reduce((a, x) => a + Math.max(0, x - cap), 0), fs = v.reduce((a, x, i) => a + (free[i] ? x : 0), 0);
    v = v.map((x, i) => (x > cap ? cap : free[i] && fs > 0 ? x + (excess * x) / fs : x)); }
  const s = v.reduce((a, b) => a + b, 0); return v.map((x) => x / s);
}
function pfWeights(names, cols, method, cap) {
  const n = names.length, md = pfModel(names, cols), { S, mu, sd } = md;
  cap = n * cap < 1 ? 1 / n : cap;
  let w = names.map(() => 1 / n);
  if (method === "eq") return { w: project(w, cap), md };
  if (method === "iv") return { w: project(sd.map((s) => 1 / s), cap), md };
  if (method === "erc") { w = project(sd.map((s) => 1 / s), cap); for (let k = 0; k < 300; k++) { const Sw = mvx(S, w), vp = dotx(w, Sw); w = project(w.map((x, i) => x * Math.sqrt((vp / n) / Math.max(1e-18, x * Sw[i]))), cap); } return { w, md }; }
  if (method === "minvar") { const scale = 1 / Math.max(...S.map((r, i) => r[i])); for (let k = 0; k < 600; k++) { const g = mvx(S, w); w = project(w.map((x, i) => x - 0.5 * scale * g[i]), cap); } return { w, md }; }
  if (method === "sharpe") {
    if (mu.every((m) => m <= 0)) return { w: project(sd.map((s) => 1 / s), cap), md, note: "no pick has a positive shrunk return: risk-balanced instead" };
    for (let k = 0; k < 800; k++) { const Sw = mvx(S, w), vp = dotx(w, Sw), sp = Math.sqrt(vp), r = dotx(w, mu);
      const g = mu.map((m, i) => m / sp - (r * Sw[i]) / (vp * sp)); const step = 0.02 * sp / (Math.max(...g.map(Math.abs)) || 1); w = project(w.map((x, i) => x + step * g[i]), cap); }
    return { w, md };
  }
  return { w: project(w, cap), md };
}
function pfSuggest(PF) {
  const R = PF.returns, M0 = R.meta || {};
  const base = Object.keys(R.series).filter((n) => !(M0[n] || {}).variant && R.series[n].filter((v) => v !== null).length >= 5);
  const sh = (n) => { const r = R.series[n].filter((v) => v !== null); const s = pfStd(r); return s ? (pfMean(r) / s) * (r.length / (r.length + 30)) : -9; };
  const picks = [];
  for (const n of base.sort((a, b) => sh(b) - sh(a))) { if (picks.length >= 6) break; if (sh(n) <= 0) break; const al = pfAlign(PF, [...picks, n]); if (al.dates.length < 4) continue; if (picks.every((p) => Math.abs(pfCorr(al.cols[p], al.cols[n])) < 0.7)) picks.push(n); }
  return picks;
}
function pfLivePreset(PF) { const L = PF.live_stack || {}, R = PF.returns.series, out = {}; Object.entries(L).forEach(([k, v]) => { if (R[k] && v > 0) out[k] = v; }); return out; }
function rng(seed) { return () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; }; }
function pfMonteCarlo(r, days = 365, paths = 1000) {      // the record replayed in random order, many times: a range, not a forecast
  const rand = rng(12345), finals = [], dds = [], band = Array.from({ length: Math.floor(days / 7) + 1 }, () => []);
  for (let p = 0; p < paths; p++) { let eq = 1, pk = 1, dd = 0; band[0].push(0);
    for (let d = 1; d <= days; d++) { eq *= 1 + r[Math.floor(rand() * r.length)]; pk = Math.max(pk, eq); dd = Math.max(dd, 1 - eq / pk); if (d % 7 === 0) band[d / 7].push(eq - 1); }
    finals.push(eq - 1); dds.push(dd); }
  const q = (a, x) => { const s = [...a].sort((u, v) => u - v); return s[Math.min(s.length - 1, Math.floor(x * s.length))]; };
  return { p5: q(finals, 0.05), p50: q(finals, 0.5), p95: q(finals, 0.95), dd50: q(dds, 0.5), dd95: q(dds, 0.95), stop: dds.filter((x) => x >= 0.1).length / paths, loss: finals.filter((x) => x < 0).length / paths,
    fan: band.map((b, i) => ({ t: i * 7, p5: q(b, 0.05), p50: q(b, 0.5), p95: q(b, 0.95) })) };
}
function heatmap(names, cols) {
  // Drawn at its own pixel size (capped by the card), so the labels stay 12 px instead of growing with a small matrix; the same scale as the
  // position maps, correlation −1 to +1 (2026-11-21).
  const n = names.length, cell = Math.max(30, Math.min(56, Math.floor(440 / Math.max(1, n)))), cut = (a, k) => (a.length > k ? a.slice(0, k - 1) + "…" : a);
  const lab = Math.min(150, 16 + 7 * Math.max(...names.map((a) => cut(a, 18).length))), ext = 6.6 * Math.max(...names.map((a) => cut(a, 16).length));   // a column label, rotated 40°
  const W = Math.ceil(lab + n * cell + ext * 0.77 + 4), H = Math.ceil(n * cell + 18 + ext * 0.64);
  let g = "";
  names.forEach((a, i) => names.forEach((b, j) => { const c = i === j ? 1 : pfCorr(cols[a], cols[b]), f = heatFill(c);
    g += `<rect x="${lab + j * cell + 1.5}" y="${i * cell + 1.5}" width="${cell - 3}" height="${cell - 3}" rx="6" fill="${f.bg}" class="hm-c${i === j ? " hm-d" : ""}"><title>${esc(a)} × ${esc(b)}: ${c.toFixed(2)}</title></rect>`
      + `<text x="${lab + j * cell + cell / 2}" y="${i * cell + cell / 2 + 4}" text-anchor="middle" class="hm-v ${f.dark ? "dk" : "lt"}">${c < 0 ? "−" : ""}${Math.abs(c).toFixed(cell >= 40 ? 2 : 1)}</text>`; }));
  names.forEach((a, i) => { g += `<text x="${lab - 10}" y="${i * cell + cell / 2 + 4}" text-anchor="end" class="hm-l">${esc(cut(a, 18))}</text>`; });
  names.forEach((a, j) => { g += `<text transform="translate(${lab + j * cell + cell / 2 - 4},${n * cell + 12}) rotate(40)" class="hm-l">${esc(cut(a, 16))}</text>`; });
  return `<svg class="heatmap" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="Correlation between the picked strategies">${g}</svg>${heatLegend("−1", "+1")}`;
}
function scatter(points, mix) {           // risk against return: up and to the left is better
  const all = [...points, mix].filter((p) => isNum(p.x) && isNum(p.y)); if (all.length < 2) return "";
  const W = 640, H = 300, L = 54, B = 34, xs = all.map((p) => p.x), ys = all.map((p) => p.y);
  const x0 = 0, x1 = Math.max(...xs) * 1.12 || 1, y0 = Math.min(0, ...ys) * 1.15, y1 = Math.max(0, ...ys) * 1.15 || 1;
  const X = (v) => L + ((v - x0) / (x1 - x0)) * (W - L - 16), Y = (v) => 12 + (1 - (v - y0) / (y1 - y0)) * (H - B - 12);
  let g = `<line x1="${L}" x2="${W - 16}" y1="${Y(0)}" y2="${Y(0)}" class="sc-zero"/>`;
  for (const t of niceTicks(y0, y1, 4)) g += `<text x="${L - 6}" y="${Y(t) + 4}" text-anchor="end" class="sc-t">${(t * 100).toFixed(0)}%</text>`;
  for (const t of niceTicks(x0, x1, 4)) g += `<text x="${X(t)}" y="${H - 12}" text-anchor="middle" class="sc-t">${(t * 100).toFixed(0)}%</text>`;
  points.forEach((p) => { if (isNum(p.x) && isNum(p.y)) g += `<circle cx="${X(p.x)}" cy="${Y(p.y)}" r="${4 + 10 * (p.w || 0)}" class="sc-dot"><title>${esc(p.name)}: ${(p.y * 100).toFixed(1)}% a year at ${(p.x * 100).toFixed(1)}% volatility, ${Math.round((p.w || 0) * 100)}% of the mix</title></circle><text x="${X(p.x) + 8}" y="${Y(p.y) - 6}" class="sc-l">${esc(p.name.length > 16 ? p.name.slice(0, 15) + "…" : p.name)}</text>`; });
  if (isNum(mix.x) && isNum(mix.y)) g += `<circle cx="${X(mix.x)}" cy="${Y(mix.y)}" r="9" class="sc-mix"><title>Your mix</title></circle><text x="${X(mix.x) + 12}" y="${Y(mix.y) + 4}" class="sc-ml">Your mix</text>`;
  return `<svg class="scatter" viewBox="0 0 ${W} ${H}" role="img" aria-label="Risk against return for each pick and the mix">${g}<text x="${W - 16}" y="${H - 1}" text-anchor="end" class="sc-ax">volatility a year →</text><text x="4" y="10" class="sc-ax">return a year ↑</text></svg>`;
}
const PF_METHODS = [["erc", "Risk-balanced", "Each pick adds the same share of the mix's risk, allowing for how they move together."], ["minvar", "Lowest risk", "The calmest mix the picks allow."],
  ["sharpe", "Best risk-adjusted", "Most return per unit of risk, on returns shrunk towards zero because the records are short."], ["eq", "Equal", "The same money in each."], ["iv", "Calmer gets more", "Money in inverse proportion to each pick's swings."]];
let PF_LAST = null;                   // the last mix drawn: what Save plan saves
function portfolioHtml() {
  const PF = D("/api/portfolio"), pm = M("/api/portfolio");
  if (!PF) return `<div class="card">${failNote("/api/portfolio", null, "the portfolio")}</div>`;
  const S = UI.pf, R = PF.returns || { dates: [], series: {}, meta: {} }, M0 = R.meta || {};
  if (!R.series) R.series = {};
  if (!R.dates) R.dates = [];
  if (!S.picks) { const lp = pfLivePreset({ ...PF, returns: R }); S.picks = Object.keys(lp).length >= 2 ? Object.keys(lp) : pfSuggest({ ...PF, returns: R }); S.preset = Object.keys(lp).length >= 2 ? "live" : "suggest"; }
  S.picks = S.picks.filter((n) => R.series[n]);
  const P2 = { ...PF, returns: R }, acc0 = PF.accounts || [], vsum = (v) => acc0.filter((a) => a.venue === v && isNum(a.equity)).reduce((x, a) => x + a.equity, 0);
  const cards = acc0.map((a) => `<section class="card"><h2>${esc(a.name)} <span class="aside">${a.venue === "mainnet" ? pill("REAL MONEY", "bad") : pill("TESTNET", "info")} ${pill(a.status, a.status === "live" || a.status === "armed" ? "ok" : "")}</span></h2>
      <span class="small muted">runs ${esc(a.stack || "no stack")}${a.cap_usd ? ` · cap ${money(a.cap_usd, 0)}` : ""}${a.address_short ? ` · ${esc(a.address_short)}` : ""}</span>
      ${a.ok ? `<span class="big">${eqv(a.equity, 2)}</span>${line(`P&L ${esc(trackLabel(a.since).replace(/^S/, "s"))}`, signed$(a.net))}${line("Win rate", isNum(a.win_rate) ? Math.round(a.win_rate * 100) + "% of " + a.closed : DASH)}${line("Open", `${a.open === null ? DASH : num(a.open || 0, 0)} · ${signed$(a.upnl)}`)}${a.history && a.history.length > 1 ? spark(a.history.filter((p) => p[1] > 1)) : ""}`
        : `<span class="small muted">${esc(a.error || (a.address_short ? "not readable yet" : "no address yet: enter it on Treasury › Go live"))}</span>`}
      <span class="small muted">${esc(a.note || "")}</span>${!a.fixed ? act("portfolio", { value: "remove_account", target: a.id }, "Remove", "ghost small") : ""}</section>`).join("");
  const addForm = VIEWER ? "" : `<section class="card full"><details><summary>Add an account to watch</summary><div class="toolbar">
      <input class="field" id="pa-name" placeholder="Name, e.g. Carry account" maxlength="40"><select class="field" id="pa-venue"><option value="mainnet">Mainnet (real money)</option><option value="testnet">Testnet</option></select>
      <input class="field" id="pa-addr" placeholder="0x… account address" autocomplete="off"><select class="field" id="pa-stack">${(PF.stacks || []).map((s) => `<option>${esc(s)}</option>`).join("")}</select>
      <input class="field" id="pa-cap" type="number" min="0" step="100" placeholder="Capital cap, $"><button id="pa-save">Add</button></div>
      <span class="small muted">Added accounts are watched: read from the exchange, no orders. Running a stack on another account is a separate step you approve, like the mainnet pilot.</span></details></section>`;
  const names = S.picks, al = names.length ? pfAlign(P2, names) : { dates: [], cols: {} }, enough = al.dates.length >= 3 && names.length >= 1;
  const res = enough ? pfWeights(names, al.cols, S.method, S.cap) : { w: [], md: {} }, w = res.w, md = res.md;
  const port = enough ? al.dates.map((_, i) => names.reduce((x, n, k) => x + w[k] * al.cols[n][i], 0)) : [];
  const ps = pfStats(port), singles = enough ? names.map((n) => pfStats(al.cols[n])) : [];
  const divRatio = enough && ps.vol ? names.reduce((x, n, k) => x + w[k] * (singles[k].vol || 0), 0) / ps.vol : null;
  const rc = enough && names.length > 1 ? (() => { const Sw = mvx(md.S, w), vp = dotx(w, Sw); return w.map((x, i) => (vp ? (x * Sw[i]) / vp : 0)); })() : names.map(() => 1);
  const mc = enough && port.length >= 10 ? pfMonteCarlo(port) : null;
  PF_LAST = enough ? { names, w, ps, mc } : null;
  const all = Object.keys(R.series).sort((a, b) => ((M0[a] || {}).variant - (M0[b] || {}).variant) || a.localeCompare(b));
  const chip = (n) => `<button class="${names.includes(n) ? "on" : ""}" data-pick="${esc(n)}" title="${esc((M0[n] || {}).what || "")}">${esc(n)}</button>`;
  const mInfo = PF_METHODS.find((m) => m[0] === S.method) || PF_METHODS[0], short = ps.days < 30;
  const picker = `<div class="card"><span class="small muted">Start from</span><div class="toolbar"><button class="ghost small ${S.preset === "live" ? "on" : ""}" data-preset="live">The live stack</button><button class="ghost small ${S.preset === "suggest" ? "on" : ""}" data-preset="suggest">Suggest a mix</button><button class="ghost small" data-preset="clear">Clear</button></div>
      <span class="small muted">Strategies · tap to add or remove</span><div class="chips">${all.filter((n) => !(M0[n] || {}).variant).map(chip).join("")}</div>
      <button class="ghost small" data-variants>${S.showVariants ? "Hide" : "Show"} sizing variants (${all.filter((n) => (M0[n] || {}).variant).length})</button>${S.showVariants ? `<div class="chips">${all.filter((n) => (M0[n] || {}).variant).map(chip).join("")}</div>` : ""}
      <label class="fld"><span class="small muted">Most in any one strategy: <b id="pf-capv">${Math.round(S.cap * 100)}%</b></span><input id="pf-cap" type="range" min="10" max="100" step="5" value="${Math.round(S.cap * 100)}"></label>
      <label class="fld"><span class="small muted">Capital</span><input class="field" id="pf-capital" type="number" min="100" step="100" value="${S.capital}"></label></div>`;
  let results;
  if (!names.length) results = '<div class="muted small">Pick strategies, or start from the live stack.</div>';
  else if (!enough) results = `<div class="muted small">These picks share only ${al.dates.length} days of record: pick strategies with longer histories.</div>`;
  else {
    let eq = 1; const mix = al.dates.map((d, i) => [Date.parse(d + "T00:00:00Z"), (eq *= 1 + port[i]) - 1]);
    const ser = [{ name: "Your mix", pts: mix, color: "#d6fb3e" }]; names.slice(0, 6).forEach((n, k) => { let e = 1; ser.push({ name: n, pts: al.dates.map((d, i) => [Date.parse(d + "T00:00:00Z"), (e *= 1 + al.cols[n][i]) - 1]), color: PALETTE[(k + 1) % PALETTE.length] }); });
    const now = Date.now();
    results = `${res.note ? `<div class="banner warn">${esc(res.note)}</div>` : ""}
      <section class="kpis">${kpi("Return so far", pct(ps.total), al.full < ps.days ? `${ps.days} days, ${al.full} with every pick` : `${ps.days} shared days`)}${kpi("Volatility", pct(ps.vol, 1, false), "a year")}${kpi("Worst drawdown", pct(-ps.maxdd), "so far")}${kpi("Diversification", isNum(divRatio) ? divRatio.toFixed(2) + "x" : DASH, `average correlation ${(md.avgCorr ?? 0).toFixed(2)}`)}</section>
      <section class="kpis">${kpi("Yearly pace", `<span class="${short ? "faint" : ""}">${pct(ps.ann, 1, !short)}</span>`, short ? "too few days to trust" : "if these days repeated")}${kpi("Sharpe", `<span class="${short ? "faint" : ""}">${isNum(ps.sharpe) ? ps.sharpe.toFixed(2) : DASH}</span>`, short ? `needs 30+ days; ${ps.days} so far` : "return per unit of risk")}</section>
      <h2>Allocation of ${money(S.capital, 0)}</h2><span class="small muted">${esc(mInfo[2])} The thin bar is each pick's share of the mix's risk.</span>
      ${names.map((n, k) => ({ n, w: w[k], rc: rc[k], s: singles[k] })).sort((a, b) => b.w - a.w).map((x) => line(`<b>${esc(x.n)}</b><div class="bar"><i style="width:${(x.w * 100).toFixed(1)}%"></i></div><div class="bar"><i style="width:${(Math.max(0, x.rc) * 100).toFixed(1)}%;background:var(--info)"></i></div><span class="small muted">${pct(x.s.total)} so far · vol ${pct(x.s.vol, 0, false)} · ${Math.round(Math.max(0, x.rc) * 100)}% of the risk</span>`, `${money(S.capital * x.w, 0)} <span class="small muted">${(x.w * 100).toFixed(1)}%</span>`)).join("")}
      <h2>Risk against return</h2>${scatter(names.map((n, k) => ({ name: n, x: singles[k].vol, y: singles[k].ann, w: w[k] })), { x: ps.vol, y: ps.ann })}
      <h2>Growth: the mix against its parts</h2>${multiChart(ser, { h: 220, fmt: (v) => (v * 100).toFixed(2) + "%", label: "mix growth" })}
      <h2>A year of these days, replayed 1,000 times</h2>${!mc ? `<div class="muted small">Needs at least 10 days of record; these picks have ${ps.days}. With fewer days the replay can only repeat a handful of good or bad days and would mislead.</div>` : `<span class="small muted">The ${ps.days} days of record drawn in random order for a year, a thousand times. It shows the spread a mix like this produces, not a forecast.</span>
        <section class="kpis">${kpi("Middle outcome", pct(mc.p50, 1), "half did better")}${kpi("Bad year (1 in 20)", pct(mc.p5, 1))}${kpi("Good year (1 in 20)", pct(mc.p95, 1))}${kpi("Typical worst drawdown", pct(-mc.dd50, 1), `1 in 20: ${pct(-mc.dd95, 1)}`)}</section>
        <section class="kpis">${kpi("Hit the 10% stop", `<span class="${mc.stop > 0.2 ? "down" : ""}">${Math.round(mc.stop * 100)}%</span>`, "of the replays")}${kpi("Year ended down", Math.round(mc.loss * 100) + "%", "of the replays")}</section>
        ${multiChart([{ name: "Good year (95th)", pts: mc.fan.map((x) => [now + x.t * 864e5, x.p95]), color: "#7aa7ff" }, { name: "Middle", pts: mc.fan.map((x) => [now + x.t * 864e5, x.p50]), color: "#d6fb3e" }, { name: "Bad year (5th)", pts: mc.fan.map((x) => [now + x.t * 864e5, x.p5]), color: "#ff6b6b" }], { h: 220, fmt: (v) => (v * 100).toFixed(1) + "%", label: "replay fan" })}`}
      ${names.length > 1 ? `<h2>How the picks move together</h2><span class="small muted">Green moves together, red moves opposite. Low or opposite pairs make the mix steadier than any one of them.</span>${heatmap(names, al.cols)}` : ""}
      ${VIEWER ? "" : `<div class="toolbar"><input class="field" id="pf-name" placeholder="Plan name" maxlength="50"><button id="pf-save">Save plan</button></div>`}`;
  }
  const plans = (PF.plans || []).slice().reverse().map((p) => line(`<b>${esc(p.name)}</b><div class="small muted">${money(p.capital, 0)} · ${Object.keys(p.weights || {}).length} strategies · ${esc((PF_METHODS.find((m) => m[0] === p.method) || [0, p.method])[1])} · ${esc(String(p.created).slice(0, 10))}</div><div class="small">${Object.entries(p.weights || {}).sort((a, b) => b[1] - a[1]).slice(0, 5).map(([n, x]) => `${esc(n)} ${(x * 100).toFixed(0)}%`).join(" · ")}</div>`,
    `<button class="ghost small" data-load="${esc(p.id)}">Load</button> ${act("portfolio", { value: "remove_plan", target: p.id }, "Delete", "ghost small")}`)).join("");
  return `<section class="card full"><h2>Portfolio <span class="aside">${src("Portfolio accounts and daily records", pm.at, pm.cached)}</span></h2><span class="small soft">Your accounts, and a lab for combining strategies. Nothing on this page trades.
      <b>Accounts</b>: every account APEX runs or watches, with its live results; the testnet account runs <b>${esc(PF.live_stack_name || "stack_combo")}</b> now, and the mainnet pilot will run the same stack once you connect and arm it (Treasury › Go live). <b>Builder</b>: a what-if lab from each strategy's own daily record. It changes nothing that is running.</span></section>
    <section class="kpis">${kpi("Real money", eqv(vsum("mainnet"), 2), "kept apart: testnet is demo money")}${kpi("Testnet", eqv(vsum("testnet"), 2), "demo money")}</section>
    <div class="multiples">${cards || '<div class="card muted">No account yet.</div>'}</div>${addForm}
    <section class="card full"><h2>Portfolio builder <span class="aside">${seg("pfMethod", S.method, PF_METHODS.map((m) => [m[0], m[1]]))}</span></h2>
      <span class="small muted">${R.dates.length} days of record so far (${esc(R.dates[0] || "")} to ${esc(R.dates[R.dates.length - 1] || "")}). Short records flatter some strategies and punish others, so the builder pulls correlations towards their average and returns towards zero, and the weight of a strategy's own numbers grows as its record does.</span>
      <div class="row">${picker}<div class="card wide">${results}</div></div></section>
    ${plans ? `<section class="card full"><h2>Saved plans <span class="aside small muted">drafts: a plan runs only after it is registered and you approve it</span></h2>${plans}</section>` : ""}`;
}

/* ---- Risk: the classic desk's Risk tab, beside the limits already here (exposure, the largest positions, liquidity, execution costs) */
function deskRiskHtml() {
  if (UI.money === "paper") return "";
  const X = deskCtx();
  if (!X.a) return "";
  const { a: A, dk, real, R0, posUnknown, PT } = X, Xe = A.execution || {}, SL = X.mine ? dk.slippage || {} : {}, lev = R0.leverage;
  const levTone = !isNum(lev) || !real ? "" : lev < 1.5 ? "up" : lev < 2 ? "" : "down";
  const L = UI.money === "testnet" ? D("/api/liquidity") : null;
  const liq = real ? '<div class="muted small">Not read for the mainnet account: this check reads the testnet\'s order books. Mainnet\'s books are on Treasury › Go live, under Mainnet liquidity.</div>'
    : !L ? failNote("/api/liquidity", null, "the order books") : !L.ok ? `<div class="muted small">${esc(L.error || "Order books unreadable right now.")}</div>` : (() => {
      const thin = (L.rows || []).filter((r) => isNum(r.exit_share) && r.exit_share < 1), n = UI.desk.more.liq ? (L.rows || []).length : 12;
      return `<section class="kpis">${kpi("Closable in one order", isNum(L.covered) ? Math.round(L.covered * 100) + "%" : DASH, "of position value, at these books")}${kpi("Thin markets", num(thin.length, 0), "positions larger than their book")}
        ${kpi("Typical spread", isNum(L.median_spread_bp) ? L.median_spread_bp.toFixed(0) + " bp" : DASH, "median across positions")}${kpi("Would fit at", [1, 2, 3, 4, 5].map((g) => `${g}x ${isNum((L.fits || {})[g]) ? Math.round(L.fits[g] * 100) + "%" : "–"}`).join(" · "), "share closable in one order, by size multiplier")}</section>
        ${tbl([{ h: "Position", f: (r) => `<b>${esc(r.coin)}</b> ${sidePill(r.side)}` }, { h: "Size", n: 1, f: (r) => money(r.value, 0) }, { h: "Spread", n: 1, f: (r) => (isNum(r.spread_bp) ? r.spread_bp.toFixed(0) + " bp" : DASH) },
          { h: "Book to close", n: 1, f: (r) => (isNum(r.exit_usd) ? money(r.exit_usd, 0) : `<span class="faint">${esc(r.error || "–")}</span>`) },
          { h: "Closable now", n: 1, f: (r) => (isNum(r.exit_share) ? `<b class="${r.exit_share >= 1 ? "up" : r.exit_share >= 0.5 ? "" : "down"}">${Math.round(r.exit_share * 100)}%</b>` : DASH) }], (L.rows || []).slice(0, n))}
        ${(L.rows || []).length > n ? `<button class="ghost small" data-more="liq">Show all ${L.rows.length}</button>` : ""}`; })();
  const s = src(X.A0.src, X.A0.at, X.A0.cached);
  return `<div class="row"><section class="card wide"><h2>Exposure <span class="aside small muted">${num(R0.positions, 0)} perp positions</span></h2>
      <section class="kpis">${kpi("Leverage", `<span class="${levTone}">${isNum(lev) ? lev.toFixed(2) + "x" : DASH}</span>`, `gross ÷ equity · ${!real && R0.gear ? `running at ${num(R0.gear, 0)}x the stack's base size (your setting); real money is capped at 2x` : "the cap is 2x"}`)}
        ${kpi("Gross", money(R0.gross, 0))}${kpi("Net", signed$(R0.net, 0), `long ${money(R0.longs, 0)} · short ${money(R0.shorts, 0)}`)}${kpi("Margin used", money(R0.margin_used, 0), isNum(R0.margin_used) && R0.equity ? `${(R0.margin_used / R0.equity * 100).toFixed(1)}% of equity${isNum(R0.available) ? ` · ${money(R0.available, 0)} available` : ""}` : "")}</section>
      <h2>Largest positions</h2>${(R0.top || []).map((p) => line(`<b>${esc(p.coin)}</b> ${sidePill(p.side)}<div class="bar"><i style="width:${((p.share || 0) * 100).toFixed(1)}%"></i></div>`, `${money(p.value, 0)} <span class="small muted">${isNum(p.share) ? Math.round(p.share * 100) + "%" : ""}</span>`)).join("") || `<div class="muted small">${posUnknown ? "Not known: the open positions could not be read just now." : X.mine ? "No open positions." : "The desk is reading the other account just now."}</div>`}
      <span class="small muted">The real-money cap is 5% of equity in one coin.</span>${s}</section>
    <section class="card"><h2>Execution costs <span class="aside small muted">${esc(PT)}</span></h2>${line("Fees", isNum(Xe.fee_bp) ? Xe.fee_bp.toFixed(2) + " bp of traded value" : DASH)}${line("Slippage vs mid", isNum(SL.mean_bp) ? `${SL.mean_bp.toFixed(2)} bp <span class="small muted">average of ${SL.n} orders</span>` : real ? "measured on mainnet from its first week" : "not recorded yet")}
      ${line("Took liquidity", isNum(Xe.taker_share) ? Math.round(Xe.taker_share * 100) + "% of fills paid the taker fee" : DASH)}${line("Traded", `${money(Xe.notional, 0)} <span class="small muted">${num(Xe.fills || 0, 0)} fills · avg ${money(Xe.avg_fill_usd, 0)}</span>`)}
      <span class="small muted">When real money starts, its first week is compared with these numbers: if real costs run well above them, shares stay small until they come down.</span></section></div>
    <div class="row"><section class="card full"><h2>Liquidity <span class="aside small muted">each position against its market's order book, within 0.9% of the price</span></h2>${liq}</section></div>`;
}

/* ---- System › Status, the classic Services page's panels that the status tab did not have yet */
const TASK_CODES = { "0": ["ok", "ok"], "267009": ["running now", "warn"], "267011": ["not run yet", ""], "267014": ["stopped by user", "warn"],
  "-2147020576": ["skipped: already running", ""], "-2147216609": ["skipped: an instance is running", ""], "2147946720": ["skipped: already running", ""], "1": ["exit 1", "warn"] };
function taskResult(x) {
  if (x.last_result == null) return DASH;
  const k = TASK_CODES[String(x.last_result).trim()];
  return k ? `<span class="pill ${k[1]}" title="code ${esc(x.last_result)}">${k[0]}</span>` : `<span class="pill warn" title="Windows task result code">code ${esc(x.last_result)}</span>`;
}
const REMOTE = typeof location === "undefined" || !["127.0.0.1", "localhost"].includes(location.hostname);
function servicesMore(s, sm) {
  const t = s.ticks || {}, fund = t.fund || {}, cb = t.crypto_book || {}, fw = t.fast_watch || {}, m = s.machine || {};
  const cbErr = cb.last_error ? `<br>${cb.errors ? "last error" : "earlier error, since recovered"} ${when(cb.last_error_at)}: ${esc(/getaddrinfo|URLError|timed out|ConnectionError/i.test(cb.last_error) ? "the internet connection dropped for a moment (" + cb.last_error.slice(0, 60) + ")" : cb.last_error)}` : "";
  const stop = VIEWER || REMOTE ? "" : `<div class="row"><section class="card full"><h2>Stop the Control Center</h2><span class="small soft">Stops this app's server. The runners, loops and scheduled tasks are not touched. Start it again with APEX Control Center.bat. Only on this PC: stopping it from a phone would cut the phone off.</span><div class="toolbar"><button class="ghost" id="btn-stop">Stop app</button></div></section></div>`;
  return `<div class="row"><section class="card wide"><h2>Session loops, in detail</h2>${tbl([{ h: "Loop", f: (l) => `<b>${esc(l.label)}</b><div class="small muted mono">${esc(l.name)}</div>` },
      { h: "State", f: (l) => (l.running === true ? pill("running", "ok") : l.running === false ? pill("stopped", "bad") : pill("unknown")) }, { h: "PID", n: 1, f: (l) => esc(l.pid ?? "–") },
      { h: "Since", f: (l) => (l.proc ? when(new Date(l.proc.started * 1000).toISOString()) : DASH) }, { h: "Memory", n: 1, f: (l) => (l.proc ? l.proc.rss_mb + " MB" : DASH) }], s.loops || [])}
      <span class="small muted">A loop holds state/locks/&lt;name&gt;.lock while it lives. A stopped loop is restarted by the scheduled keepalive within 15 minutes; the "Run keepalive now" job can start a missing loop sooner.</span></section>
    <section class="card"><h2>Hourly ticks</h2>
      ${line(`<b>Fund tick</b><div class="small muted">last ok ${when(fund.last_ok)} (${agoS(fund.age_s)}) · ${fund.errors || 0} errors in a row${fund.running ? " · running now" : ""}</div>`, statusPill(fund.reason))}
      ${line(`<b>Crypto book tick</b><div class="small muted">last ok ${when(cb.last_ok)} (${agoS(cb.age_s)}) · ${cb.errors || 0} errors in a row${cbErr}</div>`, statusPill(cb.errors ? "error" : "ok"))}
      ${line(`<b>5-minute watch</b><div class="small muted">${when(fw.ran)} · every ${esc(fw.every_min ?? "?")} min · ${Object.entries(fw.runners || {}).map(([k, v]) => `${esc(k)} ${esc(v.status)}`).join(", ")}</div>`, statusPill(fw.status))}
      ${(cb.warnings || []).map((w) => `<div class="small muted">Crypto book note: ${esc(w)}</div>`).join("")}
      <details><summary class="small">Raw tick log</summary><pre class="block">${hlLog((fund.log || []).slice(-25).reverse().join("\n"))}</pre></details></section></div>
    <div class="row"><section class="card wide"><h2>Scheduled tasks</h2>${tbl([{ h: "Task", f: (x) => `<b>${esc(x.name)}</b>` }, { h: "Status", f: (x) => (x.status === "not installed" && /outcome/i.test(x.name) ? `<span class="pill" title="Keepalive runs this loop instead">via keepalive</span>` : statusPill(x.status)) },
      { h: "Last run", f: (x) => esc(x.last_run || "–") }, { h: "Last result", f: taskResult }, { h: "Next run", f: (x) => esc(x.next_run || "–") }], s.tasks || [])}</section>
    <section class="card"><h2>Market tape and machine</h2>${tbl([{ h: "Feed", f: (x) => esc(x[0]) }, { h: "Newest file", f: (x) => `<span class="mono small">${esc(x[1].file || "none today")}</span>` }, { h: "Last write", n: 1, f: (x) => `<span class="dot ${!isNum(x[1].age_s) ? "" : x[1].age_s <= 120 ? "ok" : x[1].age_s <= 600 ? "warn" : "bad"}"></span> ${agoS(x[1].age_s)}` }], Object.entries(s.tape || {}))}
      ${[["Disk free", isNum(m.disk_free_gb) ? m.disk_free_gb + " GB" : null], ["Memory", isNum(m.mem_used_pct) ? m.mem_used_pct + "% used" : null], ["Commit free", isNum(m.commit_free_gb) ? m.commit_free_gb + " GB" : null], ["CPU", isNum(m.cpu_pct) ? m.cpu_pct + "%" : null], ["Python", m.python]].filter((x) => x[1]).map((x) => line(x[0], `<span class="num">${esc(x[1])}</span>`)).join("")}</section></div>
    <div class="row"><section class="card full"><h2>Child errors</h2>${(s.child_errors || []).length ? tbl([{ h: "File", f: (x) => `<a href="#/system/logs/${encodeURIComponent("logs/child_errors/" + x.name)}">${esc(x.name)}</a>` }, { h: "When", n: 1, f: (x) => agoS(x.age_s) }, { h: "Size", n: 1, f: (x) => num(x.size / 1024, 1) + " KB" }], s.child_errors) : '<div class="muted small">No crashed tick steps on file.</div>'}
      ${s.ops_audit ? `<h2>Latest ops audit · ${esc(s.ops_audit.file)}</h2>${tbl([{ h: "Service", f: (x) => esc(x[0]) }, { h: "Status", f: (x) => statusPill(x[1].status) }, { h: "Instances", n: 1, f: (x) => num((x[1].instances || []).length, 0) }], Object.entries((s.ops_audit.data || {}).services || {}))}` : ""}${src("Services", sm.at, sm.cached)}</section></div>${stop}`;
}

/* ---- System › Phones and alerts: the classic Phones page. Owner only: it carries the links and the alert topic. */
async function copyText(text, what) {
  try { await navigator.clipboard.writeText(text); toast(`${what} copied`, "Paste it into a message to that phone."); }
  catch (e) { window.prompt(`Copy the ${what.toLowerCase()}:`, text); }
}
function phonesHtml() {
  if (VIEWER) return `<div class="card"><h2>Phones</h2><div class="muted">You are on a view-only link: every page, no controls. Ask the owner for anything that needs changing.</div></div>`;
  const P = D("/api/phone");
  if (!P) return `<div class="card">${failNote("/api/phone", null, "the phone settings")}</div>`;
  const T = P.tailscale || {}, AL = P.alerts || {};
  const step = (n, title, ok, body) => `<section class="card full ${ok ? "done" : ""}"><h2><span class="step-n">${ok ? "✓" : n}</span> ${title}</h2>${body}</section>`;
  const linkCard = (who, url, qr, extra = "") => url ? `<div class="link-card">${qr ? `<div class="qr" aria-label="QR code for ${esc(who)}'s link">${qr}</div>` : ""}<div><b>${esc(who)}</b><div class="small muted mono">${esc(url.replace(/\?t=.*/, "?t=…"))}</div>
      <div class="toolbar"><button class="ghost small" data-copy="${esc(url)}" data-copy-what="${esc(who)}'s link">Copy link</button>${extra}</div>${qr ? '<div class="small muted">Scan with the phone camera, or copy and send it.</div>' : ""}</div></div>` : "";
  const s1 = !T.installed ? `<p>Tailscale is not on this PC yet. It makes a private network between this PC and the phones you choose: nothing is opened to the internet.</p><ol class="small"><li>Download and install Tailscale for Windows from <a href="https://tailscale.com/download/windows" target="_blank" rel="noopener noreferrer">tailscale.com/download</a>.</li><li>Open it from the tray and sign in (Google, Microsoft or Apple account).</li><li>Come back here: this step turns green.</li></ol>`
    : T.state !== "Running" ? `<p>Tailscale is installed but not signed in (${esc(T.state || "stopped")}). Open it from the tray and log in.</p>`
    : `<p>Signed in as <b>${esc(T.user || "you")}</b>. This PC is <span class="mono">${esc(T.dns || "")}</span> on your private network.</p>`;
  const s2 = P.on ? `<p>On. Phones in your Tailscale network reach the app at <span class="mono">https://${esc(P.host || T.dns || "")}/</span>.</p>${P.check ? `<p class="small">${P.check.ok ? pill("reachable", "ok") + " This PC reached the app through that address, the same way a phone will." : `${pill("not reachable yet", "warn")} ${esc(P.check.why)}. A new address can take a minute to get its certificate; reload this page.`}</p>` : ""}${act("phone", { value: "off" }, "Turn off phone access", "ghost")}`
    : `<p>Off. Turning it on serves the app at this PC's private Tailscale address. It stays off the open internet.</p>${P.needs ? `<div class="banner warn"><b>Tailscale needs your OK once.</b> Open <a href="${esc(P.needs)}" target="_blank" rel="noopener noreferrer">this Tailscale page</a>, sign in if asked and click <b>Enable</b> (it allows Serve and HTTPS certificates for your private network). Then press Turn on phone access again.</div>` : ""}${T.state === "Running" ? act("phone", { value: "on" }, "Turn on phone access") : '<span class="small muted">Finish step 1 first.</span>'}`;
  const rotBtn = !REMOTE ? act("phone", { value: "rotate_owner" }, "Replace my link", "danger small") : "";
  const s3 = P.owner ? `<p class="small">Full control, the same as this PC. Keep it on your own phone only.</p>${linkCard("Your phone", P.owner.url, P.owner.qr, rotBtn)}` : `<p class="small muted">Appears when phone access is on.</p>${rotBtn ? `<div class="toolbar">${rotBtn}</div>` : ""}`;
  const team = (P.viewers || []).map((v) => linkCard(v.name, v.url, v.qr, act("phone", { value: "remove", target: v.id }, "Remove", "ghost small")) || `<div class="link-card"><div><b>${esc(v.name)}</b><div class="small muted">Link ready; it shows here when phone access is on.</div>${act("phone", { value: "remove", target: v.id }, "Remove", "ghost small")}</div></div>`).join("");
  const s4 = `<p class="small">Each person gets their own link: every page, no controls. Remove one and it stops working at once.</p>
    <div class="toolbar"><input class="field" id="ph-name" placeholder="Name, e.g. Dan" maxlength="40" autocomplete="off" aria-label="Team member's name"><button id="ph-add">Make view-only link</button></div>${team || '<p class="small muted">No team links yet.</p>'}`;
  const alerts = `<section class="card full ${AL.url ? "done" : ""}"><h2><span class="step-n">${AL.url ? "✓" : "!"}</span> Phone alerts</h2>
    ${AL.url ? `<p class="small">Alerts go to every phone subscribed to your private topic: risk stops, failed orders, strategies ready, admitted or cut, and the morning summary.</p>
      <div class="link-card">${AL.qr ? `<div class="qr">${AL.qr}</div>` : ""}<div><b>Topic: <span class="mono">${esc(AL.topic || "")}</span></b>
        <ol class="small"><li>Install the free <b>ntfy</b> app (App Store / Google Play).</li><li>Tap <b>+</b>, type the topic above exactly (or scan the code), Subscribe.</li><li>Press <b>Send test</b> below.</li></ol>
        <div class="toolbar">${act("alerts", { value: "test" }, "Send test")} <button class="ghost small" data-copy="${esc(AL.topic || "")}" data-copy-what="Topic">Copy topic</button></div>
        <div class="small muted">Keep the topic private: anyone with it can read the alerts. Give it to your team so they get them too.</div></div></div>
      <div class="ctl"><div><b>Morning summary</b><div class="small soft">Every day at 08:00 Bali${AL.last_daily ? ` · last sent ${esc(AL.last_daily)}` : ""}.</div></div><div class="toolbar">${AL.daily ? act("alerts", { value: "daily_off" }, "Turn off", "ghost") : act("alerts", { value: "daily_on" }, "Turn on", "ghost")}</div></div>`
      : `<p>Phone alerts are not set up, so warnings only reach this PC's screen. With real money you want them on your phone.</p>${act("alerts", { value: "setup" }, "Set up phone alerts")}`}
    <div class="ctl"><div><b>Offline watchdog</b><div class="small soft">This PC cannot tell you it has switched off. A free check at <b>healthchecks.io</b> can: make a check (period 1 hour, grace 1 hour), point its alerts at your phone, paste its ping address here.${AL.heartbeat_url ? " " + pill("on", "ok") : ""}</div></div>
      <div class="toolbar"><input class="field" id="hb-url" placeholder="https://hc-ping.com/…" value="${esc(AL.heartbeat_url || "")}" autocomplete="off" aria-label="Watchdog ping address"><button class="ghost" id="hb-save">Save</button></div></div></section>`;
  return `<section class="card full"><h2>Phones and alerts</h2><span class="small soft">Open APEX on your phone and your team's phones, and get alerts there. Set up once. The app never goes on the open internet.</span></section>` + alerts
    + step(1, "Tailscale on this PC", T.installed && T.state === "Running", s1) + step(2, "Phone access", P.on, s2) + step(3, "Your phone", !!P.owner, s3) + step(4, "Team phones, view only", (P.viewers || []).length > 0, s4)
    + `<section class="card full"><h2>On each phone</h2><ol class="small"><li>Install the <b>Tailscale</b> app and sign in. Your own phone: your account. A team member: invite them from the Tailscale admin page (Users, Invite), or share this PC with them (Machines, this PC, Share).</li><li>Open the link you sent them. The first time, it signs that phone in to APEX.</li><li>Add it to the home screen. iPhone: Safari, Share, <b>Add to Home Screen</b>. Android: Chrome, menu, <b>Add to Home screen</b> or <b>Install app</b>.</li></ol><p class="small muted">${P.qr ? "" : "QR codes appear once the segno package is installed (System › Jobs, Install QR support). Links can be copied meanwhile."}</p></section>`;
}

/* ---- System › Docs: the classic reader, grouped, with the documents' own markdown and their links */
function docsHtml() {
  const l = D("/api/docs");
  if (l && !UI.docName) UI.docName = ((l.docs || []).find((d) => d.name === "docs/SYSTEM.md") || (l.docs || [])[0] || {}).name || null;
  const d = UI.docName ? D("/api/doc", { name: UI.docName }) : null;
  currentDoc = UI.docName || "";
  const groups = { other: [], docs: [], reports: [] };
  ((l && l.docs) || []).forEach((x) => (x.name.startsWith("docs/") ? groups.docs : x.name.startsWith("reports/") ? groups.reports : groups.other).push(x));
  const list = (title, rows) => (rows.length ? `<h2 class="small muted">${title}</h2>` + rows.map((x) => `<a href="#/system/docs/${encodeURIComponent(x.name)}" class="${UI.docName === x.name ? "on" : ""}"><span class="mono">${esc(x.name.replace(/^(docs|reports)\//, ""))}</span><span class="small muted">${num((x.size || 0) / 1024, 0)} KB</span></a>`).join("") : "");
  return `<div class="row"><section class="card"><h2>How APEX works</h2>${l ? `<div class="list">${list("Project", groups.other)}${list("Docs", groups.docs)}${list("Reports", groups.reports)}</div>` : failNote("/api/docs", null, "the documents")}</section>
    <section class="card wide"><h2>${esc(UI.docName || "Document")}</h2>${!UI.docName ? '<div class="muted small">Pick a document.</div>' : d ? `${src(d.name + ", changed", tms(d.mtime))}<div class="md">${md(d.text)}</div>` : failNote("/api/doc", { name: UI.docName }, "this document")}</section></div>`;
}

/* ---- System › Guide: how to read and use this app (the classic Guide page, in this page's words), and every section's help */
// The licensed edition's guide: its own pages, its two labels and its scope. Nothing is read from /api/guide or /api/mainnet, and no
// internal page, account, cap or control is named.
function licensedGuideHtml() {
  const rows = (list) => list.map(([a, b]) => line(`<b>${a}</b>`, `<span class="small soft">${b}</span>`)).join("");
  const L = EDITION_HELP.licensed;
  return `<section class="card full" data-licensed-guide="1"><h2>How to read APEX TERMINAL</h2><span class="small soft">${esc(L.answers)} The "?" at the top explains the page you are on.</span></section>
    <div class="row"><section class="card"><h2>Every page of the licensed terminal</h2>${rows(LICENSED_GUIDE_PAGES.map(([href, t, d]) => [`<a href="${esc(href)}">${esc(t)} ›</a>`, esc(d)]))}</section>
      <section class="card"><h2>Two labels, nothing else</h2>${rows([["LIVE PUBLIC MARKET", "Read from public venues: mids, 24 h movers, funding, the order book, USD borrow and lend rates. Each shows its source and time."],
        ["COMMERCIAL MODEL", "Calculated on this device from the inputs you set: execution schedules, cost and savings estimates, fee compression. A model, never an order."],
        ["Standby", "The live market feed has not answered yet. Nothing is estimated in its place."]])}</section></div>
    <div class="row"><section class="card full"><h2>Every page's help</h2>${["licensed", "terminal", "markets", "research"].map((k) => {
      const h = k === "licensed" ? L : L.routes[k];
      return `<details><summary><b>${esc({ licensed: "Terminal hub", terminal: "Pro charts and depth", markets: "Markets and rates", research: "Market intelligence" }[k])}</b> <span class="small muted">${esc(h.answers.slice(0, 90))}…</span></summary><p class="small soft">${esc(h.answers)}</p>${(h.panels || []).map((x) => line(`<b>${esc(x[0])}</b>`, `<span class="small soft">${esc(x[1])}</span>`)).join("")}</details>`;
    }).join("")}</section></div>`;
}
function guideHtml() {
  if (UI.edition === "terminal") return licensedGuideHtml();
  const g = D("/api/guide");
  const rows = (list) => list.map(([a, b]) => line(`<b>${a}</b>`, `<span class="small soft">${b}</span>`)).join("");
  const acct = Object.entries(ACCOUNTS).map(([, a]) => [`${esc(a.short)} ${moneyPill(a.money)}`, `${esc(a.what)} <span class="muted">Started with ${esc(a.start)}.</span>`]);
  acct.splice(2, 0, [`Testnet account ${moneyPill("testnet")}`, esc(accountInfo("stack_max/testnet").what.replace("stack_max", "the runner named on Trade › Testnet account")) + ' <span class="muted">Demo funds.</span>']);
  const where = OLD_NAMES.filter(([, k], i, a) => a.findIndex((x) => x[1] === k) === i).map(([n, k]) => [esc(n), `<a href="${OLD_PAGES[k][0]}">${esc(OLD_PAGES[k][1])} ›</a>`]);
  const sec = g ? (g.order || []).map((id) => { const h = g.sections[id]; return `<details><summary><b>${esc(h.title)}</b> <span class="small muted">${esc(h.answers.slice(0, 90))}…</span></summary><p class="small soft">${esc(h.answers)}</p>${(h.panels || []).map((p) => line(`<b>${esc(p[0])}</b>`, `<span class="small soft">${esc(p[1])}</span>`)).join("")}<h3 class="small warn-t">When something is red</h3>${(h.red || []).map((p) => line(`<b>${esc(p[0])}</b>`, `<span class="small soft">${esc(p[1])}</span>`)).join("")}</details>`; }).join("") : failNote("/api/guide", null, "the help text");
  const _mnHelp = D("/api/mainnet"), _mnCfg = (_mnHelp && _mnHelp.config) || {};
  const _mnCapDesc = isNum(_mnCfg.cap_usd) ? `${usd(_mnCfg.cap_usd)}${isNum(_mnHelp && _mnHelp.hard_cap) ? ` (code ceiling ${usd(_mnHelp.hard_cap)})` : ""}` : "your configured Go-live capital cap (code ceiling up to $250,000)";
  return `<section class="card full"><h2>How to read this app</h2><span class="small soft">Everything on these pages comes from files the trading system writes. The controls write the same switch files the system already obeys. This page explains the money, the accounts, the numbers and every control; the "?" at the top explains the page you are on.</span></section>
    <div class="row"><section class="card"><h2>Is any of this real money?</h2>${rows([[moneyPill("paper") + " Paper", "Simulated money. Orders are filled in software at real Hyperliquid prices, and real funding rates are charged, so the result shows what the strategy would have done. The Fund and the Crypto book each started with $100,000 of simulated money; each stack runner started with $10,000."],
      [moneyPill("testnet") + " Testnet", "Hyperliquid's practice exchange. Orders are real and fill against other testnet traders, so slippage and fees are real, but the funds are demo money that cannot be withdrawn. This is the step before real money."],
      [pill("Live", "bad") + " Real money", `None until you arm it. The mainnet copy (Treasury › Go live) runs on your own Hyperliquid account at the shares you approve, sized on at most ${_mnCapDesc}, flattening at a 10 % drawdown or a 3 % day. It signs with an API wallet that cannot withdraw.`]])}</section>
      <section class="card"><h2>Where every classic page is now</h2>${rows(where)}<span class="small muted">Ctrl+K and type an old page's name to jump there. An old classic link (#/golive, #/desk…) opened here goes to its new place.</span></section></div>
    <div class="row"><section class="card full"><h2>The accounts</h2>${rows(acct)}<span class="small muted">The Fund and the Crypto book run the same three strategies on the same coins. The Crypto book is the plain version; the Fund puts a CIO and a risk officer around it. The stack runners are a separate family: they trade the Hyperliquid books in docs/HL_EDGE.md, and one of them is copied to the testnet account.</span></section></div>
    <div class="row"><section class="card"><h2>How a trade happens</h2><ol class="small soft"><li><b>Targets.</b> Each hour the scorers turn market data into target positions for every book.</li><li><b>Runner.</b> Each runner compares its targets with what it holds and decides what to change.</li><li><b>Risk review.</b> Limits on size, data age, drawdown and day loss can shrink or stop the orders.</li><li><b>Order gate.</b> A last check per order: count, size against equity, and reductions first.</li><li><b>Fill.</b> Paper accounts fill in software; the testnet account sends real orders to the practice exchange.</li><li><b>Watch.</b> Every five minutes the limit watch re-checks drawdown, day loss, margin and funding, and acts between the hourly passes.</li></ol></section>
      <section class="card"><h2>Reading the numbers</h2>${rows([["Equity", "What the account is worth now: cash plus positions at current prices."], ["Today", "Change since 00:00 UTC (08:00 in Bali)."], ["Since start", "Change since the account's first recorded value."], ["Drawdown", "How far the account is below its highest value. Worst is the deepest it has been."], ["Margin use", "Share of the account tied up as exchange margin. Above 80% is amber, above 100% is red."], ["Funding", "Perpetual futures pay or charge funding every hour. Negative means the account paid."], ["Gross / Net", "Gross is all positions added up regardless of side; net is longs minus shorts."], ["Real / shadow legs", "On the testnet account, real legs trade on the exchange; shadow legs are markets the testnet cannot fill, carried on paper."], ["Verdict", "COLLECTING means still gathering forward evidence. A book is judged only at its registered date, as CANDIDATE or FAILED."], ["Hedge gap", "How far the HYPE spot and short are from matching. Near zero is right."]])}</section></div>
    <div class="row"><section class="card full"><h2>The controls</h2>${rows([["Halt / Resume", "Halt stops every order from that runner, including its normal exits, until you resume it. Its own safety limits still close positions. On every runner's page (Strategies › Runners) and at the top of every page for the money chosen."],
      ["Flatten / Lift flatten", "Closes every position within about five minutes and keeps the runner flat until you lift it. On a testnet row this sends real testnet orders. You type the name to confirm."],
      ["Gear, Glide, Force, Restart, Reset, Lower leverage, Switch runner, Clear refusal", "The testnet account's own controls, on Trade › Testnet account. Switch runner and Clear refusal ask you to type a phrase."],
      ["Pause, Size multiplier, Circuit breaker, Take out / Put back, Disable a market, Flatten", "The Fund's and the Crypto book's controls, on Strategies › Fund and crypto book. Each drops a command for the book's next hourly cycle."],
      ["Switch to auto / confirm, In / Out", "The dynamic stack's admission and each sleeve's switch, on Strategies › Stacks and shares. Each asks you to type a phrase."],
      ["Save, Arm, Disarm, Halt, Flatten, Approve", "The real-money account, on Treasury › Go live. Arming needs every check green and the arming phrase typed."],
      ["Jobs", "Run the system's own tools from System › Jobs: status check, reports, the ledger check, the tests, keepalive."],
      ["Every control", "Shows exactly what it will do before it does it, and is written to the Control log, refused attempts included."]])}</section></div>
    <div class="row"><section class="card full"><h2>Colours and the line under the title</h2>${rows([['<span class="up">Green</span>', "Money made, or a service running and fresh."], ['<span class="down">Red</span>', "Money lost, or a service stopped."],
      ['<span class="warn-t">Amber</span>', "Something to look at: the status check's attention list, high margin, a stale feed, a HALT you set."],
      ["The line under the title", "The status check's verdict and the loops that stopped (tap Show), the time of the check, and the clock in UTC and on this device. The classic page's top bar showed the same."]])}</section></div>
    <div class="row"><section class="card full"><h2>Every section's help</h2>${sec}</section></div>`;
}

const logQ = () => ({ name: UI.logName, n: UI.logN, grep: UI.logGrep });

/* ------------------------------------------------------------------------------------------ the command bar (Ctrl+K / : / /) */
function focusIntelTarget(sel) {
  if (!sel || typeof document === "undefined") return false;
  const target = $(sel, view) || $(sel);
  if (!target) return false;
  if (typeof target.scrollIntoView === "function") {
    try { target.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (_) {}
  }
  if (typeof target.focus === "function") {
    try { target.focus({ preventScroll: true }); } catch (_) {}
  }
  if (target.classList) {
    target.classList.add("iw-focus-pulse");
    setTimeout(() => { try { target.classList.remove("iw-focus-pulse"); } catch (_) {} }, 1600);
  }
  return true;
}
function cmdItems() {
  const out = [];
  // First-class Bloomberg-style workstation mnemonics (searchable by code OR description)
  out.push({ mnemonic: "OEV", label: "OEV & Multi-Oracle Radar (RedStone / Pyth)", hint: "OEV", go: "#/risk/limits", focusSel: '[data-intel-card="oev"]' });
  out.push({ mnemonic: "SOR", label: "Multi-Venue SOR & 5-Algo Execution Planner", hint: "SOR", go: "#/risk/limits", focusSel: '[data-intel-card="sor"]' });
  out.push({ mnemonic: "LIQ SQUEEZE", label: "Perp Liquidation Heatmap & Squeeze Radar", hint: "LIQ · SQUEEZE", go: "#/risk/limits", focusSel: '[data-intel-card="liq_squeeze"]' });
  out.push({ mnemonic: "SQL LAKE", label: "Zero-Trust DuckDB SQL Research Lake", hint: "SQL · LAKE", go: "#/risk/limits", focusSel: '[data-intel-card="sql_lake"]' });
  out.push({ mnemonic: "PRED POLY", label: "Prediction-Market Dutch-Book Arb & Event Hedges", hint: "PRED · POLY", go: "#/risk/limits", focusSel: '[data-intel-card="predictions"]' });
  out.push({ mnemonic: "PRIME NAV", label: "Fund-Admin HWM NAV & 6-Venue Prime Recon", hint: "PRIME · NAV", go: "#/risk/limits", focusSel: '[data-intel-card="prime_admin"]' });
  out.push({ mnemonic: "ALPHA ORTHO", label: "Alpha Gram-Schmidt Orthogonalizer & DEFCON Allocator", hint: "ALPHA · ORTHO", go: "#/risk/limits", focusSel: '[data-intel-card="alpha_combiner"]' });
  out.push({ mnemonic: "VOL GEX", label: "Vol Surface, Dealer GEX & Zero-Gamma Flip", hint: "VOL · GEX", go: "#/risk/limits", focusSel: '[data-intel-card="vol"]' });
  out.push({ mnemonic: "TCA", label: "Execution TCA, 30s Markout & L2 Slippage", hint: "TCA", go: "#/risk/limits", focusSel: '[data-intel-card="tca"]' });
  out.push({ mnemonic: "FLOW DEPEG", label: "On-Chain Flow, Stablecoin Depeg & Bank-Run Radar", hint: "FLOW · DEPEG", go: "#/risk/limits", focusSel: '[data-intel-card="onchain"]' });
  out.push({ mnemonic: "VAR STRESS", label: "Portfolio VaR/CVaR & 7-Crisis Stress Suite", hint: "VAR · STRESS", go: "#/risk/limits", focusSel: '[data-intel-card="risk"]' });
  out.push({ mnemonic: "CROSS", label: "Portfolio Multi-Exec & Internal Crossing Router", hint: "CROSS", go: "#/risk/limits", focusSel: '[data-intel-card="multi_exec"]' });
  // Wave 9–11 Institutional Verticals (10 new Bloomberg mnemonics)
  out.push({ mnemonic: "REGIME TURB", label: "Causal Regime, Absorption Ratio & Turbulence Detector", hint: "REGIME · TURB", go: "#/risk/limits", focusSel: '[data-intel-card="regime"]' });
  out.push({ mnemonic: "COMP ABUSE", label: "Compliance Mandate & Market-Abuse Surveillance", hint: "COMP · ABUSE", go: "#/risk/limits", focusSel: '[data-intel-card="compliance"]' });
  out.push({ mnemonic: "YIELD TREAS", label: "Treasury Yield & T+0 Liquidity Ladder Optimizer", hint: "YIELD · TREAS", go: "#/risk/limits", focusSel: '[data-intel-card="treasury"]' });
  out.push({ mnemonic: "CARRY BASIS", label: "Cross-Venue Funding & Calendar Basis Carry Optimizer", hint: "CARRY · BASIS", go: "#/risk/limits", focusSel: '[data-intel-card="funding_basis"]' });
  out.push({ mnemonic: "MM QUOTE", label: "Market-Making Quoting Ladder & Flow Toxicity Radar", hint: "MM · QUOTE", go: "#/risk/limits", focusSel: '[data-intel-card="mm_quoting"]' });
  out.push({ mnemonic: "MARGIN ADL", label: "Margin-Tier Calibrator, Cascade Stress & Collateral Haircuts", hint: "MARGIN · ADL", go: "#/risk/limits", focusSel: '[data-intel-card="margin_tier"]' });
  out.push({ mnemonic: "HEDGE FACTOR", label: "Multi-Factor Risk Neutralizer & Hedge Basket", hint: "HEDGE · FACTOR", go: "#/risk/limits", focusSel: '[data-intel-card="factor_hedge"]' });
  out.push({ mnemonic: "SLA FAILOVER", label: "Venue SLA Health & Auto-Failover Circuit Router", hint: "SLA · FAILOVER", go: "#/risk/limits", focusSel: '[data-intel-card="venue_sla"]' });
  out.push({ mnemonic: "CREDIT EVAC", label: "Counterparty Credit Ratings, ECL & Evacuation Radar", hint: "CREDIT · EVAC", go: "#/risk/limits", focusSel: '[data-intel-card="counterparty_credit"]' });
  out.push({ mnemonic: "OPT PIN", label: "Options Greeks Book, Pin-Risk Scan & Dry-Run Hedger", hint: "OPT · PIN", go: "#/risk/limits", focusSel: '[data-intel-card="options_hedger"]' });
  // Wave 12–16 Zero-Capital Extraction War-Room Mnemonics
  out.push({ mnemonic: "ZEROCAP", label: "Zero-Capital Extraction War-Room (Dual-Track + 8-Chain Matrix)", hint: "ZEROCAP · $0 CAP", go: "#/risk/limits", focusSel: '[data-zero-cap-warroom="1"]' });
  out.push({ mnemonic: "MEV", label: "HyperEVM Zero-Capital MEV Kit v2.5 & Dual-Track Launch", hint: "MEV · TRACK 1", go: "#/risk/limits", focusSel: '[data-zc-dual-track="1"]' });
  out.push({ mnemonic: "MULTICHAIN", label: "Global Multi-Chain Expansion Venue Matrix (8 Chains · $0 Cap)", hint: "MULTICHAIN · 8 CHAINS", go: "#/risk/limits", focusSel: '[data-zc-venue-matrix="1"]' });
  out.push({ mnemonic: "FELIX", label: "Felix CDP & Zombie Troves Direct-EOA Liquidation Sleeve", hint: "FELIX · CDP", go: "#/risk/limits", focusSel: '[data-zc-sleeve="felix"]' });
  out.push({ mnemonic: "SUI", label: "Sui Zero-Contract PTB Engine (DeepBook V3 + LSTs + Bucket V2)", hint: "SUI · 0-CONTRACT", go: "#/risk/limits", focusSel: '[data-zc-sleeve="sui"]' });
  // Wave 23-E 10-Desk Master Strategy Board & Live R1 USD Rate Map Mnemonics
  out.push({ mnemonic: "DESKS", label: "10-Desk Master Strategy Command Board (Section 9 Matrix)", hint: "DESKS · 10 DESKS", go: "#/risk/limits", focusSel: '[data-master-desks-board="1"]' });
  out.push({ mnemonic: "RATES", label: "Live R1 USD Rate Map (Cheapest Money vs Most Expensive Money)", hint: "RATES · R1–R3", go: "#/risk/limits", focusSel: '[data-md-rate-map="1"]' });
  out.push({ mnemonic: "BOX", label: "SPX & Deribit European Box Spread Ladder & Stress Gate", hint: "BOX · EURO BOX", go: "#/risk/limits", focusSel: '[data-md-rate-table="1"]' });
  out.push({ mnemonic: "MEME", label: "Meme Desk (M1–M10) & 12-Check Meme Shield Shadow Board", hint: "MEME · M1–M10", go: "#/risk/limits", focusSel: '[data-md-desk="meme"]' });
  out.push({ mnemonic: "WEATHER", label: "Prediction & Weather Desk (I2 NOAA/ECMWF Ensemble Pricer)", hint: "WEATHER · I2", go: "#/risk/limits", focusSel: '[data-md-desk="prediction_weather"]' });
  out.push({ mnemonic: "GROUND", label: "Ground-Truth Desk (G1–G3 AI Thermal & On-Chain Camera)", hint: "GROUND · G1–G3", go: "#/risk/limits", focusSel: '[data-md-desk="ground_truth"]' });
  out.push({ mnemonic: "SESSIONS", label: "Session Desk (S1–S3 HL xyz Overnight & Maker-Only hour_season)", hint: "SESSIONS · S1–S3", go: "#/risk/limits", focusSel: '[data-md-desk="session"]' });
  // Wave 27 Solana speed-stack & LaserStream relay telemetry
  out.push({ mnemonic: "SOLMEV", label: "Solana Speed-Stack & LaserStream Relay (latency, RSS guard, replay and Drift invariants)", hint: "SOLMEV · SOLANA", go: "#/risk/limits", focusSel: '[data-solana-speed-stack="1"]' });
  out.push({ mnemonic: "LASERSTREAM", label: "LaserStream Relay Latency p50/p99, Quote Cache & 30-Min Benchmark Gate", hint: "LASERSTREAM · RELAY", go: "#/risk/limits", focusSel: '[data-sol-kpis="1"]' });
  out.push({ mnemonic: "RUSTPATH", label: "Rust Hot-Path Engines (Meme Shield, Jito EV, HL ALO, Solana AMM)", hint: "RUSTPATH · ENGINES", go: "#/risk/limits", focusSel: '[data-sol-engines="1"]' });
  // Wave 27–61 v26.10.1 Liquid-Glass Atelier, Wave 60 Live Stack Status, Stage 1 Live MEV Fleet, Paper + Live Mainnet Only, 7 Live Rails, Data Lake, 86/86 Forward Books, F01–F08 Frontiers, R1–R3 Rate Map, 11/11 Fleet, Turn-On Ladder & Profit Waterfall
  out.push({ mnemonic: "LIQDESKS", label: "Liquidation & Rate Desks (O4 Manipulation Radar, O2 Liq Map, O1 Shadow Log, O3 Oracle Lag, R1 Rate Map, R2 Paper Book)", hint: "LIQDESKS · RISK", go: "#/risk/desks", focusSel: '[data-desk-feeds="1"]' });
  out.push({ mnemonic: "LIVESTACK", label: "Wave 60 Live Stack Status (MT5 Bridge, Stage 5–7 Executors, Reconciler, WSS, Carry Runner, Relay Fanout, Rust Kernels)", hint: "LIVESTACK · GO LIVE", go: "#/treasury/golive", focusSel: '[data-live-stack="1"]' });
  out.push({ mnemonic: "STAGE1", label: "Stage 1 Zero-Collateral MEV & Liquidation Live Fleet Command (14 Sleeves · 3 Contracts)", hint: "STAGE1 · MEV FLEET", go: "#/risk/warroom", focusSel: '[data-war-room="stage1-live-fleet"]' });
  out.push({ mnemonic: "FRONTIERS", label: "F01–F08 Causal Frontiers & Real-Lake Certification Truth Table", hint: "FRONTIERS · F01–F08", go: "#/risk/limits", focusSel: '[data-v23-frontiers-truth="1"]' });
  out.push({ mnemonic: "LIVERAILS", label: "7-Venue Live-Rail Readiness Matrix (74/74 Active -> 7 Disarmed Rails · 31 Retired Locked)", hint: "LIVERAILS · 7 RAILS", go: "#/strategies/stacks", focusSel: '[data-v23-1-live-rail-matrix="1"]' });
  out.push({ mnemonic: "LAKE20", label: "20/20 Data Lake 100% Utilization Suite (Wave 50-5 · 9 Causal Pillar Books)", hint: "LAKE20 · 20/20", go: "#/home/neural", focusSel: '[data-v23-1-lake-20="1"]' });
  out.push({ mnemonic: "FWDBOOKS", label: "86/86 Active Forward Books Universal Ledger (0 Missing · Anomaly-Guarded)", hint: "FWDBOOKS · 86/86", go: "#/strategies/stacks", focusSel: '[data-v23-1-fwd-books="1"]' });
  out.push({ mnemonic: "RATEMAP", label: "Live R1–R3 USD Rate Map & European Box Financing Benchmark", hint: "RATEMAP · R1–R3", go: "#/risk/limits", focusSel: '[data-md-rate-map="1"]' });
  if (!VIEWER && !isLicensed()) out.push({ mnemonic: "LADDER", label: "Max-Profit Turn-On Ladder (Rungs 0–4, 11/11 Zero-Cap First, Owner-Only)", hint: "LADDER · RUNGS 0–4", go: "#/strategies/stacks", focusSel: '[data-turn-on-ladder="1"]' });
  out.push({ mnemonic: "WATERFALL", label: "Unified 8-Component Profit Waterfall & Multi-Chain Gas-Floor Watchdog", hint: "WATERFALL · GAS FLOORS", go: "#/risk/warroom", focusSel: '[data-v23-profit-gas-card="1"]' });
  out.push({ mnemonic: "VENUES14", label: "Universal 14-Venue Global Execution Connector + Drift/MT5 Hard Guards (Tier 1–3)", hint: "VENUES14 · 14 ACTIVE", go: "#/home/neural", focusSel: '[data-v21-16-multi-venue-connector="1"]' });
  out.push({ mnemonic: "PREACCT", label: "Dual-Meter Pre-Account Engineering Readiness vs Real Account Connection", hint: "PREACCT · 100% ENG", go: "#/home/neural", focusSel: '[data-v21-16-pre-account-banner="1"]' });
  out.push({ mnemonic: "ZEROCAP", label: "Zero-Collateral-First 3-Stage Go-Live Command (Stage 1 Atomic -> Stage 2 -> Stage 3 + Anti-Sabotage)", hint: "ZEROCAP · STAGE 1 FIRST", go: "#/home/neural", focusSel: '[data-v21-15-zero-cap-rollout="1"]' });
  out.push({ mnemonic: "CHERRYPICK", label: "Causal OOS Cherry-Picked Max-Profit Meta-Portfolio (P1–P6, Dual SVG Charts, +602bp Overlay & Top 25)", hint: "CHERRYPICK · OOS SVG", go: "#/home/neural", focusSel: '[data-v21-15-cherry-pick-chart="1"]' });
  out.push({ mnemonic: "PERFLOG", label: "Unified All-Strategies Performance Ledger (Old, New, Retired, Paper & Meta + 10 Verticals)", hint: "PERFLOG · LEDGER", go: "#/strategies/stacks", focusSel: '[data-v21-15-perf-ledger="1"]' });
  out.push({ mnemonic: "RESURRECT", label: "23-Strategy Retired & Archived Resurrection Before-vs-After Lab", hint: "RESURRECT · 23 RETIRED", go: "#/strategies/arsenal", focusSel: '[data-v21-15-resurrection-lab="1"]' });
  out.push({ mnemonic: "PILLARS", label: "16-Pillar Estate, 20-Domain Data Lake & F01–F08 Legal Profit Frontiers", hint: "PILLARS · 16 / 8", go: "#/home/neural", focusSel: '[data-v21-15-pillars-gap="1"]' });
  out.push({ mnemonic: "ORGANIZER", label: "Universal Strategy Organizer (10 Desks · 15 Venues · 9-Upgrade Coverage)", hint: "ORGANIZER · REGISTRY", go: "#/strategies/stacks", focusSel: '[data-v21-14-strategy-organizer="1"]' });
  out.push({ mnemonic: "COUPLINGS", label: "All 15 Cross-Desk Couplings (§8/§14), Vetoes & carry_sameday Phase-A Gate", hint: "COUPLINGS · 15 RULES", go: "#/home/neural", focusSel: '[data-lt-couplings="1"]' });
  out.push({ mnemonic: "FLEET11", label: "11/11 Zero-Cap Bot Fleet, 18/18 Sealed MEV Lock & Rust N-API µs Telemetry", hint: "FLEET11 · 11/11 BOTS", go: "#/risk/limits", focusSel: '[data-v23-fleet-rust-panel="1"], [data-lt-fleet="1"]' });
  out.push({ mnemonic: "KIMCHI", label: "Live Venue Recorders (Upbit KRW Kimchi, HL USDT0/USDC Peg, 2026-12-09 Countdown)", hint: "KIMCHI · VENUES", go: "#/home/neural", focusSel: '[data-lt-venues="1"]' });
  out.push({ mnemonic: "NEURAL", label: "Neural Command: 5 Cross-Domain Meshes, Master Fund A/B & Unified Radar", hint: "NEURAL · 5 MESHES", go: "#/home/neural", focusSel: '[data-lt-neural="1"]' });
  out.push({ mnemonic: "ESTATE", label: "Full AST Estate Catalog & Live Paper Books Explorer", hint: "ESTATE · CATALOG", go: "#/home/neural", focusSel: '[data-lt-estate="1"]' });
  out.push({ mnemonic: "SECRETS", label: "Wave 31 Secrets of the Secret Cockpit (BOCPD, Center Book, VPIN, BAM/OFA, Alpha-Genesis, +602bp Collateral)", hint: "SECRETS · WAVE 31", go: "#/home/neural", focusSel: '[data-lt-secrets="1"]' });
  out.push({ mnemonic: "PODS", label: "Wave 32-A Autonomous STANDALONE vs STACKED_FEDERATED Pod Composer (6 Presets)", hint: "PODS · WAVE 32-A", go: "#/home/neural", focusSel: '[data-lt-pods="1"]' });
  out.push({ mnemonic: "EXCHANGES", label: "Wave 32-B 15-Venue Global Matrix, 12 Legal Loopholes & 3-Phase Co-Location Blueprint", hint: "EXCHANGES · 15 VENUES", go: "#/home/neural", focusSel: '[data-lt-exchanges="1"]' });
  out.push({ mnemonic: "FUND HIP3 ARB", label: "Multi-Venue Funding & HIP-3 Spreads", hint: "FUND · HIP3 · ARB", go: "#/risk/limits", focusSel: '[data-telemetry-spine-tile="1"]' });
  out.push({ mnemonic: "LIC AUDIT", label: "Institutional Licensing & Audit Suite (LP · DDQ)", hint: "LIC · AUDIT", go: "#/treasury/licensing" });
  out.push({ mnemonic: "WAR", label: "Executive War Room DEFCON Bunker (10-Gate)", hint: "WAR", go: "#/risk/warroom" });
  out.push({ mnemonic: "SIM", label: "Simulation & Strategy Studio (Stress Lab + SOR)", hint: "SIM", go: "#/strategies/studio" });
  out.push({ mnemonic: "VENUES", label: "Multi-Venue Constellation & 4-Layer Connectivity Hub", hint: "VENUES", go: "#/treasury/venues" });
  out.push({ mnemonic: "DATA", label: "Ops Sentinel & DuckDB Data Lake Status", hint: "DATA", go: "#/system/status" });
  if (!VIEWER) out.push({ mnemonic: "ADMIN", label: "SUPER-ADMIN CONSOLE (Licensees, Users, MRR/ARR & Audit Chain)", hint: "ADMIN · g a", go: "#/admin" });
  // Saved Bloomberg Desk Layout Switcher Mnemonics (7 presets)
  out.push({ phrase: "layout all", label: "Desk Layout → Full 23-Vertical Institutional Terminal", hint: "LAYOUT ALL", deskLayout: "ALL", go: "#/risk/limits" });
  out.push({ phrase: "layout trading", label: "Desk Layout → Trading & Execution Desk (6 panes)", hint: "LAYOUT TRADING", deskLayout: "TRADING", go: "#/risk/limits" });
  out.push({ phrase: "layout risk", label: "Desk Layout → Risk & Survival War Room (6 panes)", hint: "LAYOUT RISK", deskLayout: "RISK_WAR", go: "#/risk/limits" });
  out.push({ phrase: "layout arb", label: "Desk Layout → Arb, OEV & Event Radar (6 panes)", hint: "LAYOUT ARB", deskLayout: "ARB_OEV", go: "#/risk/limits" });
  out.push({ phrase: "layout quant", label: "Desk Layout → Quant SQL Lake & Fund-Admin Boardroom (6 panes)", hint: "LAYOUT QUANT", deskLayout: "QUANT_ADMIN", go: "#/risk/limits" });
  out.push({ phrase: "layout options", label: "Desk Layout → Options Greeks, Vol Surface, MM & Carry Desk (6 panes)", hint: "LAYOUT OPTIONS", deskLayout: "OPTIONS_MM", go: "#/risk/limits" });
  out.push({ phrase: "layout treasury", label: "Desk Layout → Treasury Yield, Credit, Margin & Compliance Desk (6 panes)", hint: "LAYOUT TREASURY", deskLayout: "TREASURY_CREDIT", go: "#/risk/limits" });
  // Instant Theme Switch Mnemonics
  out.push({ mnemonic: "AMBER", label: "Switch Theme → Bloomberg Amber", hint: "AMBER · THEME", theme: "bloomberg-amber" });
  out.push({ mnemonic: "EMBER", label: "Switch Theme → APEX Ember (Default)", hint: "EMBER · THEME", theme: "apex-ember" });
  out.push({ mnemonic: "OBSIDIAN", label: "Switch Theme → Obsidian Acid", hint: "OBSIDIAN · THEME", theme: "obsidian-acid" });
  // Wave 39-C editions and the 3-bucket alert triage (after the card mnemonics: on a tie "PRIME" still lands on PRIME NAV first)
  out.push({ mnemonic: "PRIME", label: "Switch to APEX PRIME · Full Internal OS", hint: "PRIME · EDITION 01", edition: "prime" });
  if (!VIEWER) out.push({ mnemonic: "INTAFACED", label: "Switch to APEX INTAFACED · In-House MM Desk", hint: "INTAFACED · EDITION 02", edition: "intafaced" });
  out.push({ mnemonic: "TERMINAL", label: "Switch to APEX TERMINAL · Licensed Bloomberg-Better Edition", hint: "TERMINAL · EDITION 03", edition: "terminal" });
  out.push({ mnemonic: "ALERTS", label: "Open 3-Bucket Alert Triage Drawer (Actionable Live · Stale Feeds · Simulated)", hint: "ALERTS · TRIAGE", alerts: true });
  out.push({ mnemonic: "ALGOS", label: "Open Licensed 6-Algo Execution Workbench (TWAP · VWAP · IS · POV · Iceberg · SOR)", hint: "ALGOS · LICENSED", edition: "terminal", go: "#/licensed/algos" });
  for (const s of SECTIONS) {
    if (VIEWER && s.ownerOnly) continue;
    // A view-only link's section entry opens its first page that link may see (System opens the Guide, not Status).
    const tabs = tabsOf(s), seen = VIEWER ? tabs.filter(([k]) => !(VIEWER_HIDDEN_TABS[s.id] || []).includes(k)) : tabs;
    const first = seen.length ? seen[0][0] : null;
    out.push({ label: s.label, hint: `${s.q} · g ${keyOfSection(s.id)}`, go: VIEWER && first && tabs.length && first !== tabs[0][0] ? `#/${s.id}/${first}` : `#/${s.id}` });
    for (const [k, t] of tabs) if (k !== tabs[0][0]) out.push({ label: `${s.label} › ${t}`, hint: "page", go: `#/${s.id}/${k}` });
  }
  // Additional institutional commands
  if (!VIEWER) out.push({ label: "NEW ACCOUNT SETUP & GO-LIVE WIZARD (Mainnet Launch Checklist)", hint: "SETUP · GOLIVE · ARM · g y", go: "#/treasury/golive" });
  out.push({ label: "WAVE 20 UNCAPPED SUPER-STACK & 110-ENGINE ARSENAL", hint: "GRAND · W20 · uncapped · diamonds · 110 engines · g s", go: "#/strategies/arsenal" });
  out.push({ label: "LIVE PREDICTIONS, FORWARD DESK & EQUITY CURVES", hint: "PRED · 9 live feeds · 12x12 corr", go: "#/strategies/predictions" });
  out.push({ label: "SVI OPTIONS VOL SURFACE & TAIL-CRASH INSURANCE", hint: "OPT · 30D/90D SVI · $0 principal", go: "#/markets/options" });
  out.push({ label: "PRO TERMINAL (Chart + Watchlist + Arb)", hint: "TERM · g p", go: "#/terminal" });
  out.push({ label: "VISUAL INTELLIGENCE COCKPIT (Constellation + Regime DNA)", hint: "COCKPIT · 5s brief", go: "#/home/cockpit" });
  out.push({ label: "CROSS-VENUE ARB MATRIX", hint: "ARB · funding spreads", go: "#/markets/arb" });
  if (!VIEWER) out.push({ label: "INTAFACED MARKET-MAKER DESK", hint: "MM · house liquidity", go: "#/treasury/desk" });
  // "Where is…?": every page of the classic Control Center by the name its menu gave it, and its place here
  for (const [name, key] of OLD_NAMES) if (!(VIEWER && key === "phones")) out.push({ label: `Where is ${name}?`, hint: `classic page → ${OLD_PAGES[key][1]}`, go: OLD_PAGES[key][0] });
  for (const r of runnerRows()) if (!r.error) out.push({ label: `Runner ${runnerLabel(r.name)}`, hint: "Strategies › Runners", go: `#/strategies/runners/${encodeURIComponent(r.name)}` });
  if (UI.edition === "terminal") for (const c of TERM_DEFAULT_COINS) out.push({ label: `${c} · Pro chart`, hint: "SYMBOL · licensed chart", go: "#/terminal", termCoin: c });
  out.push({ label: "Help for this page", hint: "?", help: true });
  out.push({ label: "Keyboard shortcuts", hint: UI.edition === "terminal" ? ": / Ctrl+K · ? · Esc" : ": / Ctrl+K · g h t m s r y x · ? · Esc", keys: true });
  for (const [k, t] of Object.entries(MONEY)) if (k !== "testnet") out.push({ label: `Show ${t} money`, hint: "switch", money: k });
  for (const b of paperBooks()) out.push({ label: `Paper book ${b}`, hint: "switch", money: "paper", paper: b });
  const coins = new Set(["BTC", "ETH", "SOL", "HYPE"]), A = acc(), dk = D("/api/desk"), tm = D("/api/testnet/markets"), ov = D("/api/overview");
  for (const p of (A.ok && A.open) || []) coins.add(String(p.coin).replace(/ spot$/, ""));
  for (const p of (dk && dk.open) || []) coins.add(String(p.coin).replace(/ spot$/, ""));
  for (const r of (tm && tm.rows) || []) coins.add(r.coin);
  const sp = ov && ov.telemetry_spine;
  if (sp) {
    for (const h of (sp.hip3_highlights || [])) if (h && h.coin) coins.add(h.coin);
    for (const f of (sp.funding_highlights || [])) if (f && f.coin) coins.add(f.coin);
    if (sp.top_hip3 && sp.top_hip3.coin) coins.add(sp.top_hip3.coin);
  }
  const iw = ov && ov.intel_workbench;
  const oev = iw && iw.oev;
  if (oev && Array.isArray(oev.highlights)) {
    for (const h of oev.highlights) if (h && h.asset) coins.add(h.asset);
  }
  const lq = iw && iw.liq_squeeze;
  if (lq && Array.isArray(lq.highlights)) {
    for (const h of lq.highlights) if (h && h.coin) coins.add(h.coin);
  }
  const ac = iw && iw.alpha_combiner;
  if (ac && Array.isArray(ac.top_weights)) {
    for (const w of ac.top_weights) if (w && w.asset) coins.add(w.asset);
  }
  const fb = iw && iw.funding_basis;
  if (fb && Array.isArray(fb.top_opps)) {
    for (const o of fb.top_opps) if (o && o.symbol) coins.add(o.symbol);
  }
  const mm = iw && iw.mm_quoting;
  if (mm && Array.isArray(mm.markets)) {
    for (const m of mm.markets) if (m && m.symbol) coins.add(m.symbol);
  }
  const oh = iw && iw.options_hedger;
  if (oh && Array.isArray(oh.underlyings)) {
    for (const u of oh.underlyings) if (u && u.underlying) coins.add(u.underlying);
  }
  for (const c of [...coins].sort()) out.push({ label: c, hint: "SYMBOL", go: `#/coin/${encodeURIComponent(c)}` });
  const S = D("/api/strategies");
  for (const n of Object.keys((S && S.rows) || {}).sort()) out.push({ label: n, hint: "strategy", go: "#/strategies/pipeline", strategy: n });
  for (const j of ((D("/api/controls") || {}).jobs) || []) out.push({ label: j.title, hint: "job", go: "#/system/jobs", job: j });
  return editionCmdItems(out);
}
// The licensed edition's command bar lists its own pages and the edition switches only: no strategy, job, desk layout, money or internal page.
// A view-only link's command bar lists only what that link may open (Wave 40-E: no Status, Jobs, Logs, Docs, Control log or MM desk entries
// that would only bounce back to Home).
function editionCmdItems(items) {
  const S = fosStudio();
  const edAllowed = (x) => !EDITION_LOCKED_TERMINAL || !x.edition || x.edition === "terminal";
  if (UI.edition === "terminal") {
    return items.filter((x) => edAllowed(x) && (x.edition || x.alerts || x.theme || x.help || x.keys
      || (x.go && !x.strategy && !x.job && !x.deskLayout && !x.money && !x.focusSel && isRouteAllowedNow(x.go))));
  }
  if (VIEWER) return items.filter((x) => edAllowed(x) && !x.job && (!x.go || x.edition || (S ? S.isRouteAllowed(UI.edition, x.go, { viewer: true }) : isRouteAllowedNow(x.go))));
  return items.filter(edAllowed);
}
let CMD = { items: [], sel: 0 };
function cmdOpen() {
  // The licensed edition reads no control, strategy or internal guide list to fill its command bar.
  if (UI.edition !== "terminal") { ensure("/api/controls"); ensure("/api/strategies"); ensure("/api/guide"); }
  const dlg = $("#cmdk");
  if (!dlg.open) dlg.showModal();
  const inp = $("#cmdk-input");
  inp.placeholder = UI.edition === "terminal" ? CMDK_PLACEHOLDER_TERMINAL : CMDK_PLACEHOLDER_INTERNAL;
  inp.value = "";
  cmdFilter();
  inp.focus();
}
function cmdFilter() {
  const q = $("#cmdk-input").value.trim().replace(/^[:/]+/, "").trim().toLowerCase();
  const all = cmdItems();
  if (!q) {
    CMD.items = all.slice(0, 60);
  } else {
    const tokens = q.split(/\s+/).filter(Boolean);
    const scored = [];
    for (let i = 0; i < all.length; i++) {
      const x = all[i];
      const lbl = x.label.toLowerCase();
      const hnt = x.hint.toLowerCase();
      const mn = x.mnemonic ? x.mnemonic.toLowerCase() : "";
      const phr = x.phrase ? x.phrase.toLowerCase() : "";
      const hay = phr + " " + mn + " " + lbl + " " + hnt + " " + String(x.go || "").toLowerCase();
      if (!tokens.every((tk) => hay.includes(tk))) continue;
      const mnCodes = mn ? mn.split(/\s+/) : [];
      let score;
      if ((phr && phr === q) || mnCodes.includes(q)) score = -2;
      else if ((phr && phr.startsWith(q)) || mnCodes.some((c) => c.startsWith(q))) score = -1;
      else if (lbl === q) score = 0;
      else if (lbl.startsWith(q)) score = 1;
      else if (lbl.includes(q)) score = 2;
      else if (hnt.includes(q)) score = 3;
      else score = 4;
      scored.push([score, i, x]);
    }
    scored.sort((a, b) => (a[0] - b[0]) || (a[1] - b[1]));
    CMD.items = scored.slice(0, 60).map((s) => s[2]);
  }
  CMD.sel = Math.min(CMD.sel, Math.max(0, CMD.items.length - 1));
  $("#cmdk-list").innerHTML = CMD.items.map((x, i) => `<li role="option" data-i="${i}" class="${i === CMD.sel ? "sel" : ""}" aria-selected="${i === CMD.sel}"><span>${esc(x.label)}</span><span class="k">${esc(x.hint)}</span></li>`).join("") || '<li class="muted">Nothing matches.</li>';
}
function cmdRun(x) {
  $("#cmdk").close();
  if (!x) return;
  if (x.edition) { setEdition(x.edition, x.go); return; }
  if (x.alerts) { openAlerts("live"); return; }
  if (x.theme) { applyTheme(x.theme); render(); toast("Theme switched", x.label); return; }
  if (x.deskLayout) {
    setDeskLayout(x.deskLayout);
    const targetHash = x.go || "#/risk/limits";
    if (location.hash === targetHash) render();
    else location.hash = targetHash;
    toast("Desk layout switched", x.label);
    return;
  }
  if (x.help) { openHelp(); return; }
  if (x.keys) { openDrawer("keys", "Keyboard shortcuts"); return; }
  if (x.money) { setMoney(x.money); if (x.paper) { UI.paper = x.paper; store.set("paper", x.paper); } scheduleRender(); return; }
  if (x.termCoin) { UI.termCoin = x.termCoin; store.set("termCoin", x.termCoin); if (location.hash === x.go) { render(); return; } }
  const cardMatch = x.focusSel && String(x.focusSel).match(/^\[data-intel-card="([a-z0-9_]+)"\]$/);
  let layoutExpanded = cardMatch ? ensureCardVisibleInLayout(cardMatch[1]) : false;
  if (x.focusSel && /^\[data-(?:zero-cap-|zc-)/.test(String(x.focusSel)) && UI.zcTab && UI.zcTab !== "all") {
    UI.zcTab = "all";
    layoutExpanded = true;
  }
  if (x.focusSel && /^\[data-(?:master-desks-|md-)/.test(String(x.focusSel)) && UI.mdTab && UI.mdTab !== "all") {
    UI.mdTab = "all";
    layoutExpanded = true;
  }
  if (x.focusSel && /^\[data-(?:live-tracking-|lt-)/.test(String(x.focusSel)) && UI.ltTab && UI.ltTab !== "all") {
    UI.ltTab = "all";
    layoutExpanded = true;
  }
  if (x.focusSel) UI.pendingFocusSel = x.focusSel;
  const navChanging = Boolean(x.go && location.hash !== x.go);
  if (x.strategy && navChanging) UI.pendingDrawer = { kind: "strategy", name: x.strategy };
  if (x.go) {
    if (location.hash === x.go && x.focusSel) {
      UI.pendingFocusSel = null;
      if (layoutExpanded) render();
      focusIntelTarget(x.focusSel);
    } else if (navChanging) {
      location.hash = x.go;
    }
  }
  if (x.strategy && !navChanging) openDrawer("strategy", x.strategy);
  if (x.job && !VIEWER && UI.edition !== "terminal" && x.job.available && !x.job.running) control("job.run", { target: x.job.id, _title: x.job.title, _desc: x.job.desc, _level: x.job.level });
}

/* ------------------------------------------------------------------------------------------ drawer */
function openDrawer(kind, name) { UI.drawer = { kind, name }; renderDrawer(); }
function closeDrawer() { UI.drawer = null; renderDrawer(); }
// The "?" help: plain-English text served by /api/guide (apex/app/guide.py), one section for each page. The coin page uses Trade's.
const helpSection = () => { const r = route().sec; return r === "coin" ? "trade" : r; };
function openHelp() {
  if (UI.edition !== "terminal") ensure("/api/guide");     // the licensed edition's help is its own text: nothing internal is read
  const id = helpSection(), s = SECTIONS.find((x) => x.id === id);
  openDrawer("help", `Help: ${UI.edition === "terminal" ? EDITION_PAGE_LABEL.licensed : s ? s.label : EDITION_PAGE_LABEL[id] || "this page"}`);
  $("#drawer-close").focus();
}
// Shortcuts that open internal sections (g then a letter) are not listed in the licensed edition: they would only bounce to its hub.
const LICENSED_KEYS = [["?", "Open help for this page"], ["Esc", "Close help, a drawer or a dialog"], ["Ctrl+K", "Search the licensed pages and coins"], [": or /", "Open the command bar"], ["Space", "Pause or resume the live price tape"]];
function keysHtml(g) {
  const lic = UI.edition === "terminal";
  const keys = lic ? LICENSED_KEYS : (g && g.keys) || [["g then h", "Home"], ["g then t", "Trade"], ["g then m", "Markets"], ["g then s", "Strategies"], ["g then r", "Risk"], ["g then y", "Treasury"], ["g then x", "System"], ["?", "Open help for this page"], ["Esc", "Close help, a drawer or a dialog"], ["Ctrl+K", "Search and jump"]];
  return `<div class="help"><h3>Keyboard shortcuts</h3>${keys.map((k) => line(`<span class="kbd">${esc(k[0])}</span>`, esc(k[1]))).join("")}<p class="small muted">Shortcuts work when you are not typing in a box.${lic ? "" : " After g, press the second key within two seconds."}</p></div>`;
}
// The licensed edition's "?" help: the licensed text for the page's own route, never /api/guide.
function licensedHelpHtml() {
  const R = route(), L = EDITION_HELP.licensed, rt = L.routes || {};
  const h = R.sec === "terminal" || R.sec === "coin" ? rt.terminal : R.sec === "markets" ? rt.markets : R.sec === "strategies" ? rt.research : R.sec === "system" ? rt.system : L;
  return `<div class="help" data-licensed-help="1"><h3>What this page answers</h3><p>${esc(h.answers)}</p>
    <h3>What each panel means</h3><dl>${(h.panels || []).map((x) => `<dt>${esc(x[0])}</dt><dd>${esc(x[1])}</dd>`).join("")}</dl>
    <h3>When something is red</h3><dl class="red">${(h.red || []).map((x) => `<dt>${esc(x[0])}</dt><dd>${esc(x[1])}</dd>`).join("")}</dl>
    <p class="small muted">Shortcuts: press ? for this help, Ctrl+K to search, Esc to close.</p></div>`;
}
function helpHtml() {
  if (UI.edition === "terminal") return licensedHelpHtml();
  const g = D("/api/guide"), id = helpSection(), local = EDITION_HELP[id] || null, h = local || (g && g.sections && g.sections[id]);
  if (!g && !local) return failNote("/api/guide", null, "the help text");
  if (!h) return `<div class="muted">No help is written for this page yet.</div>`;
  return `<div class="help"><h3>What this page answers</h3><p>${esc(h.answers)}</p>
    ${h.money ? `<p class="soft">${esc(h.money)}</p>` : ""}
    <h3>What each panel means</h3><dl>${(h.panels || []).map((p) => `<dt>${esc(p[0])}</dt><dd>${esc(p[1])}</dd>`).join("")}</dl>
    <h3>When something is red</h3><dl class="red">${(h.red || []).map((p) => `<dt>${esc(p[0])}</dt><dd>${esc(p[1])}</dd>`).join("")}</dl>
    ${g && g.reading ? `<p class="small muted">${esc(g.reading)}</p>` : ""}<p class="small muted">Shortcuts: press ? for this help, g then h t m s r y x to jump, Esc to close.</p></div>`;
}
function sleeveDrawerHtml(sleeveId) {
  const ck = D("/api/cockpit"), gm = (ck && ck.grand_main_stack) || {};
  const liveRow = (gm.live_target_sleeves || []).find((x) => x && x.sleeve_id === sleeveId);
  const catRow = (gm.sleeves_catalog || []).find((x) => x && (x.sleeve_id === sleeveId || x.id === sleeveId));
  const meta = (typeof window !== "undefined" && window.ApexFrontier && typeof window.ApexFrontier.humanSleeveMeta === "function")
    ? window.ApexFrontier.humanSleeveMeta(sleeveId)
    : { title: sleeveId, mechanism: "" };
  return `<div class="card">
    <h2 style="margin-top:0">${esc(meta.title || sleeveId)}</h2>
    ${meta.mechanism ? `<p class="small soft">${esc(meta.mechanism)}</p>` : ""}
    <div class="small muted mono" style="margin-bottom:8px">${esc(sleeveId)}</div>
    ${liveRow ? line("Live target weight", `<b>${num(liveRow.weight, 3)}x</b>`) + line("Notional per $100k", money(liveRow.notional_per_100k_usd, 0)) : line("Live status", pill("Standby / Inactive on this bar", ""))}
    ${catRow && catRow.status ? line("Hygiene bucket", pill(String(catRow.status), /DIAMOND|ACTIVE/i.test(catRow.status) ? "ok" : /QUARANTINE|BLEED/i.test(catRow.status) ? "bad" : "")) : ""}
    ${catRow && isNum(catRow.sharpe) ? line("Study Sharpe", num(catRow.sharpe, 2)) : ""}
    ${catRow && catRow.pnl_usd ? line("Study P&L contribution", esc(String(catRow.pnl_usd))) : ""}
    <div class="toolbar" style="margin-top:10px"><a class="button ghost small" href="#/strategies/arsenal">Open Strategy Library ›</a></div>
  </div>`;
}
function venueDrawerHtml(venueId) {
  const vc = D("/api/venues/connectivity") || (D("/api/cockpit") || {}).venue_connectivity || {};
  const v = (vc.venues || []).find((x) => x && (x.id === venueId || x.constellation_id === venueId));
  if (!v) return `<div class="card"><div class="small muted">Venue details not loaded for <code>${esc(venueId)}</code>.</div><div class="toolbar" style="margin-top:8px"><a class="button ghost small" href="#/treasury/venues">Open 4-Layer Venue Hub ›</a></div></div>`;
  const layers = v.layers || {};
  const layerRow = (lbl, obj) => obj ? line(lbl, `${pill(obj.state || "UNKNOWN", obj.tone || "")} <span class="small soft">${esc(obj.summary || obj.headline || "")}</span>`) : "";
  return `<div class="card">
    <h2 style="margin-top:0">${esc(v.label || venueId)}</h2>
    <p class="small soft">${esc(v.role || "")}</p>
    ${layerRow("1. Data Feed", layers.data_feed)}
    ${layerRow("2. Adapter / Engine", layers.adapter)}
    ${layerRow("3. Auth & Custody", layers.auth)}
    ${layerRow("4. Execution & Cap", layers.execution)}
    <div class="toolbar" style="margin-top:10px"><a class="button ghost small" href="#/treasury/venues">Inspect in Full 4-Layer Hub ›</a></div>
  </div>`;
}
function renderDrawer() {
  const d = $("#drawer"), sc = $("#scrim");
  if (!UI.drawer) { d.hidden = true; sc.hidden = true; return; }
  d.hidden = false; sc.hidden = false;
  $("#drawer-title").textContent = UI.drawer.name;
  $("#drawer-body").innerHTML = UI.drawer.kind === "strategy" ? strategyDrawer(UI.drawer.name)
    : UI.drawer.kind === "sleeve" ? sleeveDrawerHtml(UI.drawer.name)
    : UI.drawer.kind === "venue" ? venueDrawerHtml(UI.drawer.name)
    : UI.drawer.kind === "help" ? helpHtml()
    : UI.drawer.kind === "keys" ? keysHtml(D("/api/guide"))
    : UI.drawer.kind === "alerts" ? alertsDrawerHtml()
    : "";
}

/* ------------------------------------------------------------------------------------------ render loop */
let renderTimer = null, LAST_HTML = null;
function scheduleRender() { clearTimeout(renderTimer); renderTimer = setTimeout(render, 80); }
// Wave 40-E: what counts as "typing". A slider, checkbox, radio or planner control never blocks a background refresh; a text box being
// typed in (or the confirm dialog) only holds back the swap of #view itself. The chrome, HUD and data keep updating, and the held swap
// runs as soon as the box is left (focusout), with no polling.
const PLANNER_CONTROL = "[data-mm-control],[data-algo-control],[data-aum-preset],[data-aum-control]";
function textEntryFocused() {
  const a = typeof document !== "undefined" ? document.activeElement : null;
  if (!a || !/^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName || "") || !(a.closest && a.closest("#view"))) return false;
  if (a.tagName === "INPUT" && /^(range|checkbox|radio|button|submit|reset|color)$/i.test(a.type || "")) return false;
  if (typeof a.matches === "function" && a.matches(PLANNER_CONTROL)) return false;
  return true;
}
function busy() {                                        // never swap #view under a box being typed in, a slider being dragged or a dialog
  const cf = $("#confirm");
  return !!(cf && cf.open) || !!UI.dragging || textEntryFocused();
}
// The "N s ago" text inside <time data-at> ticks on its own (every 5 s, below), and a source stamped with the time it was read moves
// on every read: neither is a change of the page. Nor is a drawer the reader opened (its "open" is carried by openDrawers). All are
// taken out before the new page is compared with the last one drawn; a moved timestamp is then patched in place (patchTimes).
const TIME_RX = /<time data-at="(\d+)"(?: title="([^"]*)")?[^>]*>[^<]*/g;
const normHtml = (h) => String(h).replace(TIME_RX, "<time>").replace(/(<details\b[^>]*?)\s+open(?=[\s>])/g, "$1");
const timesOf = (h) => Array.from(String(h).matchAll(TIME_RX), (m) => [m[1], m[2] || ""]);
const unescAttr = (v) => String(v).replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
let LAST_TIMES = [];
function patchTimes(next) {
  const prev = LAST_TIMES;
  LAST_TIMES = next;
  if (prev.length !== next.length) return;
  const moved = new Map();
  for (let i = 0; i < next.length; i++) if (prev[i][0] !== next[i][0] && !moved.has(prev[i][0])) moved.set(prev[i][0], next[i]);
  if (!moved.size) return;
  for (const t of $$("time[data-at]", view)) {
    const m = moved.get(t.getAttribute("data-at"));
    if (!m) continue;
    t.setAttribute("data-at", m[0]);
    if (m[1]) t.setAttribute("title", unescAttr(m[1]));
    t.textContent = agoText(+m[0]);
  }
}
// Open <details> drawers, by page: kept from the reader's own toggles, so a drawer opened by hand stays open across every refresh.
const DRAWER_KEY_ATTRS = ["data-fos-drawer", "data-fv-deep-drawer", "id"];
function drawerKey(d) {
  if (!d || typeof d.getAttribute !== "function") return null;
  for (const a of DRAWER_KEY_ATTRS) { const v = d.getAttribute(a); if (v) return `${a}=${v}`; }
  return null;
}
function drawerSet(R) {
  const k = canonicalHash(R || route());
  UI.openDrawers = UI.openDrawers || {};
  return (UI.openDrawers[k] = UI.openDrawers[k] || new Set());
}
function openDrawerKeys() {
  const out = [];
  for (const k of drawerSet()) if (k.indexOf("data-fos-drawer=") === 0) out.push(k.slice("data-fos-drawer=".length));
  return out;
}
// What a real swap of #view must carry across: open drawers, the scroll of each scrolling table, the page's scroll and the focused control.
const SCROLLERS = ".tw, .fos-scroll";
const FOCUS_KEYS = ["id", "data-mm-control", "data-algo-control", "data-aum-control", "data-aum-preset", "data-fos-lens", "data-strat-search", "data-perf-search", "data-term-coin", "name"];
function captureView() {
  const snap = { open: new Set(), scroll: [], focus: null, y: typeof window !== "undefined" ? window.scrollY || 0 : 0 };
  for (const d of $$("details", view)) { const k = drawerKey(d); if (k && d.open) snap.open.add(k); }
  $$(SCROLLERS, view).forEach((el, i) => { if (el.scrollTop || el.scrollLeft) snap.scroll.push([i, el.scrollTop, el.scrollLeft]); });
  const a = document.activeElement;
  if (a && a !== view && a.closest && a.closest("#view") && typeof a.getAttribute === "function") {
    for (const k of FOCUS_KEYS) {
      const v = a.getAttribute(k);
      if (v !== null && v !== "") { const dv = a.getAttribute("data-value"); snap.focus = { tag: a.tagName, k, v, dv }; break; }
    }
  }
  return snap;
}
function restoreView(snap) {
  const keep = drawerSet();
  for (const k of snap.open) keep.add(k);
  for (const d of $$("details", view)) { const k = drawerKey(d); if (k && keep.has(k) && !d.open) d.open = true; }
  if (snap.scroll.length) {
    const els = $$(SCROLLERS, view);
    for (const [i, top, left] of snap.scroll) if (els[i]) { els[i].scrollTop = top; els[i].scrollLeft = left; }
  }
  if (snap.focus) {
    const f = snap.focus, cand = $$(`${f.tag.toLowerCase()}[${f.k}]`, view).filter((el) => el.getAttribute(f.k) === f.v && (f.dv === null || el.getAttribute("data-value") === f.dv));
    if (cand[0] && typeof cand[0].focus === "function") { try { cand[0].focus({ preventScroll: true }); } catch (_) { } }
  }
  if (typeof window !== "undefined" && typeof window.scrollTo === "function" && snap.y && Math.abs((window.scrollY || 0) - snap.y) > 1) window.scrollTo(0, snap.y);
}
function render() {
  const nh = oldHash(location.hash);
  if (nh) { if (location.replace) location.replace(nh); else location.hash = nh; return; }
  // Wave 39-C edition firewall: a page the edition (or a view-only link) may not open is never drawn; its home opens instead.
  const eg = editionGuard();
  if (eg) { if (location.replace) location.replace(eg); else location.hash = eg; return; }
  syncWireEdition();                                       // Wave 42-F: nothing read under the other edition is drawn in this one
  const R = route(), P = PAGES[R.sec];
  if (UI.edition !== "terminal") {                         // the licensed edition reads market snapshots only: no account, runner or desk
    ensure("/api/overview"); ensure("/api/runners");
    if (UI.money === "live") ensure("/api/mainnet");
    if (UI.money !== "paper") ensure("/api/desk");
  }
  for (const [p, q] of P.needs(R)) ensure(p, q);
  drawChrome(R);
  // the classic page's backdrop per section: the crosshair for the money, the spiral for research, the wave for the machine
  document.body.dataset.section = { home: "trading", terminal: "trading", trade: "trading", markets: "trading", coin: "trading", strategies: "research", intafaced: "trading", licensed: "trading" }[R.sec] || "system";
  applyBrand();
  applyEditionChrome();
  applyAtelierEnv(R);                                      // Wave 56: the page's architectural environment (none in the licensed edition)
  const s = SECTIONS.find((x) => x.id === R.sec);
  const edPage = { intafaced: ["MM Command", "Quote, skew and hedge our own book · 3-plane isolated", "Intafaced MM desk"], licensed: ["Licensed Terminal", "Markets, execution algos and costs · IP firewall", "Licensed terminal"] }[R.sec];
  const licensed = UI.edition === "terminal";
  const liquidation = R.sec === "risk" && R.tab === "liquidation";
  // Wave 55: the header title names the page the capsule marks (Go-Live has its own capsule entry inside Capital).
  $("#page-title").textContent = liquidation ? "Liquidation engine" : R.sec === "coin" ? R.coin : edPage ? edPage[0] : R.sec === "treasury" && R.tab === "golive" ? "Go-Live" : s.title;
  $("#page-sub").textContent = R.sec === "coin" ? `${moneyWord()} · every venue` : edPage ? `${edPage[1]} · ${EDITION_LABEL[UI.edition]}`
    : liquidation ? "Shadow screening and simulations" : licensed ? `${s.q}? · ${EDITION_LABEL.terminal} · public market data` : `${s.q}? · ${moneyWord()}${UI.money === "paper" && paperSel() ? " · " + paperSel() : ""}`;
  document.title = `${liquidation ? "Liquidation engine" : R.sec === "coin" ? R.coin : edPage ? edPage[2] : s.label} · APEX`;
  // With the Command HUD mounted, the health line keeps quiet: the HUD carries the alert counts; a code-update banner still shows here.
  const hl = $("#health-line");
  if (drawHud()) { const nb = codeChangedBanner(); hl.innerHTML = nb; if (hl.classList && typeof hl.classList.toggle === "function") hl.classList.toggle("fos-quiet", !nb); }
  else hl.innerHTML = healthLine();
  let html;
  try { html = P.render(R); } catch (e) { html = `<div class="card"><div class="err">This page could not be drawn: ${esc(e.message)}</div></div>`; console.error(e); }
  if (!liquidation) html = atelierStageHtml(R) + html;      // The liquidation tab has its own hero.
  // Compared with the last page drawn, not with view.innerHTML: live.js moves numbers in place, so the DOM differs from it between draws
  // and comparing with the DOM would redraw the whole page on every refresh (2026-11-20).
  // Another page or money is always redrawn, even to the same HTML: Live's Performance and Closed tabs draw the same "not connected" note
  // as Positions, so the Positions heatmap live.js had added stayed under them (2026-11-20 QA).
  const pageKey = R.sec + R.tab + UI.money + UI.edition + (R.sec === "terminal" ? UI.termCoin + UI.termTab : "") + (R.sec === "home" ? UI.fosHomeLens : "");
  // Wave 40-E: #view is torn down only when the page really changed. A refresh whose page is the same (ticking "ago" times and the
  // reader's own drawers aside) keeps every node, its focus, its scroll and its open drawers. A refresh held back by a text box being
  // typed in runs when the box is left. A real swap carries the drawers, scroll and focus across.
  const cmp = normHtml(html), samePage = UI.lastKey === pageKey && !!view.firstChild;
  if (samePage && LAST_HTML === cmp) { UI.viewDeferred = false; patchTimes(timesOf(html)); }
  else if (samePage && busy()) UI.viewDeferred = true;
  else {
    const snap = samePage ? captureView() : null;
    view.innerHTML = html;
    LAST_HTML = cmp;
    LAST_TIMES = timesOf(html);
    UI.viewDeferred = false;
    view.classList[R.sec + R.tab !== UI.lastPage ? "add" : "remove"]("enter");
    UI.lastPage = R.sec + R.tab; UI.lastKey = pageKey;
    if (snap) restoreView(snap);
    else { const keep = drawerSet(R); if (keep.size) for (const d of $$("details", view)) { const k = drawerKey(d); if (k && keep.has(k) && !d.open) d.open = true; } }
  }
  mountCharts();
  refreshTermWatchlist();
  mountWowWidgets(R);
  const livePanel = liquidation ? $("#liq-live", view) : null;
  if (livePanel) {
    const entry = DATA[window.ApexLiquidation.path];
    const previous = livePanel.querySelector(".liq-feed");
    const offset = previous?.scrollTop || 0;
    const html = window.ApexLiquidation.renderFeed(entry?.body, Boolean(entry?.err));
    if (livePanel.liquidationHtml !== html) {
      livePanel.innerHTML = html;
      livePanel.liquidationHtml = html;
      const feed = livePanel.querySelector(".liq-feed");
      if (feed && offset) feed.scrollTop = offset;
    }
  }
  if (typeof window !== "undefined" && window.ApexAtelier && typeof window.ApexAtelier.wire === "function") window.ApexAtelier.wire(view);
  if (UI.pendingFocusSel) {
    const sel = UI.pendingFocusSel;
    UI.pendingFocusSel = null;
    focusIntelTarget(sel);
  }
  if (UI.pendingDrawer) {
    const pd = UI.pendingDrawer;
    UI.pendingDrawer = null;
    openDrawer(pd.kind, pd.name);
  }
  if (UI.drawer) { if (UI.drawer.kind === "help" && UI.edition !== "terminal") ensure("/api/guide"); renderDrawer(); }
  try { if (typeof CustomEvent === "function" && document.dispatchEvent) document.dispatchEvent(new CustomEvent("apex:render", { detail: { section: R.sec, tab: R.tab, money: UI.money } })); } catch (e) { }
  if (typeof window.requestAnimationFrame === "function") window.requestAnimationFrame(markScrollers);
}
// A table wider than its card, or a row of tabs wider than the page, scrolls sideways: its right edge fades while there is more to see, so a cut-off column reads as "scroll",
// not as missing (2026-11-21). Measured once per draw (after live.js has added its column) and as the table is scrolled.
const moreRight = (t) => t.scrollWidth - t.clientWidth - t.scrollLeft > 4;
function markScrollers() { for (const t of $$(".tw", view).concat($$("#tabs, #health-line"))) t.classList.toggle("more", moreRight(t)); }
document.addEventListener("scroll", (e) => { const t = e.target; if (t && t.classList && (t.classList.contains("tw") || t.id === "tabs" || t.id === "health-line")) t.classList.toggle("more", moreRight(t)); }, true);
window.addEventListener("resize", () => { clearTimeout(UI.moreT); UI.moreT = setTimeout(markScrollers, 150); });
// The server's build, as the classic page checks it: a newer Control Center on disk that is not running yet is said plainly, and a page
// left open after an update loads the new one, once for that build (sessionStorage, or window.name where storage is blocked).
let APP_BUILD = null;
function reloadedFor(b) {
  const k = "apex.reloaded", v = String(b);
  try { const d = sessionStorage.getItem(k); sessionStorage.setItem(k, v); return { done: d === v, kept: sessionStorage.getItem(k) === v }; } catch (e) { }
  try {
    const name = String(window.name || ""), m = /(?:^|;)apex\.reloaded=([^;]*)/.exec(name), d = m ? decodeURIComponent(m[1]) : null;
    window.name = name.replace(/(?:^|;)apex\.reloaded=[^;]*/, "") + ";" + k + "=" + encodeURIComponent(v);
    return { done: d === v, kept: String(window.name).indexOf(k + "=" + encodeURIComponent(v)) >= 0 };
  } catch (e) { }
  return { done: true, kept: false };
}
async function checkBuild() {
  try {
    const r = await fetch("/api/ping", { headers: wireHeaders(), cache: "no-store" }), pj = await r.json();
    UI.codeChanged = !!pj.code_changed_since_start;
    const b = pj.app_build;
    if (b === undefined || b === null || b === "") return;
    if (APP_BUILD === null) { APP_BUILD = String(b); return; }
    if (String(b) === APP_BUILD || busy()) return;
    APP_BUILD = String(b);
    const RR = reloadedFor(b);
    if (!RR.done && RR.kept) location.reload();
  } catch (e) { }
}
function refreshNow() { for (const k of Object.keys(DATA)) if (DATA[k]) DATA[k].at = 0; scheduleRender(); }
function setMoney(m) { if (m !== "live" && m !== "paper") return; UI.money = m; store.set("money", m); scheduleRender(); }

/* ------------------------------------------------------------------------------------------ events */
// Plain buttons whose flow is the classic page's own: they read their box, then ask through control() like every other control.
const CLICKS = {
  "gear-set": async () => { if (TESTNET_ARCHIVE_READONLY) { toast("Testnet retired", "Historical testnet archive is read-only.", true); return; } const r = await control("testnet.gear", { value: +$("#gear").value }); if (r && r.ok) UI.gearPick = null; },
  "gear-glide": async () => { if (TESTNET_ARCHIVE_READONLY) { toast("Testnet retired", "Historical testnet archive is read-only.", true); return; } const r = await control("testnet.gear_glide", { value: +$("#gear").value }); if (r && r.ok) UI.gearPick = null; },
  "tn-switch": async () => { if (TESTNET_ARCHIVE_READONLY) { toast("Testnet retired", "Historical testnet archive is read-only.", true); return; } const r = await control("testnet.runner", { value: $("#tn-runner").value }); if (r && r.ok) UI.tnPick = null; },
  "mn-save": async () => { const r = await control("mainnet.config", { value: { address: $("#mn-addr").value.trim(), agent_address: $("#mn-agent").value.trim(), cap_usd: Number($("#mn-cap").value) } }); if (r && r.ok) UI.mn = {}; },
  "bk-size-set": async () => { const r = await control("book.command", { target: UI.bookTab, value: { cmd: "size_multiplier", value: +$("#bk-size").value } }); if (r && r.ok) UI.bkSize = null; },
  "bk-lvl-set": async () => { const r = await control("book.command", { target: UI.bookTab, value: { cmd: "circuit_level", level: +$("#bk-lvl").value } }); if (r && r.ok) UI.bkLvl = null; },
  "bk-sym-set": async () => { const s = $("#bk-sym").value.trim(); if (!s) return; const r = await control("book.command", { target: UI.bookTab, value: { cmd: "disable_symbol", symbol: s } }); if (r && r.ok) UI.bkSym = null; },
  "hb-save": () => control("alerts", { value: "heartbeat", target: $("#hb-url").value.trim() }),
  "ph-add": () => { const n = $("#ph-name").value.trim(); if (!n) return toast("Name needed", "Type the team member's name first.", true); control("phone", { value: "add", target: n }); },
  "pf-save": () => { const L = PF_LAST; if (!L) return; control("portfolio", { value: "save_plan", target: { name: $("#pf-name").value.trim() || "Plan", capital: UI.pf.capital, method: UI.pf.method,
    weights: Object.fromEntries(L.names.map((n, k) => [n, +L.w[k].toFixed(4)])), stats: { total: L.ps.total, vol: L.ps.vol, sharpe: L.ps.sharpe, maxdd: L.ps.maxdd, days: L.ps.days, mc_p50: L.mc && L.mc.p50, mc_stop: L.mc && L.mc.stop } } }); },
  "pa-save": () => control("portfolio", { value: "add_account", target: { name: $("#pa-name").value.trim(), venue: $("#pa-venue").value, address: $("#pa-addr").value.trim(), stack: $("#pa-stack").value, cap_usd: Number($("#pa-cap").value) || null } }),
  "btn-stop": async () => {
    if (VIEWER || REMOTE) return;
    const ok = await confirmDialog({ title: "Stop the Control Center", level: "safe", effect: "Stops this app's server. The runners, loops and scheduled tasks are not touched. Start it again with APEX Control Center.bat.", ok: "Stop app" });
    if (ok === null) return;
    await post("/api/shutdown", {});
    document.body.innerHTML = '<div class="stopped">The Control Center is stopped. Start it again with APEX Control Center.bat.</div>';
  },
};
// A segmented choice (data-ui="<what>" data-v="<value>"): what it sets, kept on this page only unless noted.
const UI_SET = {
  win: (v) => { UI.desk.win = v; }, cmode: (v) => { UI.desk.cmode = v; }, deskview: (v) => { UI.desk.view = v; store.set("deskview", v); },
  outcome: (v) => { UI.desk.outcome = v; UI.desk.more.closed = 1; }, sortClosed: (v) => { UI.desk.sortClosed = v; }, rankBy: (v) => { UI.desk.rankBy = v; }, stratBy: (v) => { UI.desk.stratBy = v; },
  book: (v) => { UI.desk.book = v; UI.desk.more.bclosed = 1; }, showInactive: (v) => { UI.showInactive = v === "1"; }, testnetTab: (v) => { UI.testnetTab = v; }, tnLive: () => { UI.tnLive = true; },
  runnerTab: (v) => { UI.runnerTab = v; }, fwdGroup: (v) => { UI.fwdGroup = v; }, papersView: (v) => { UI.papersView = v; }, bookTab: (v) => { UI.bookTab = v; UI.bkSize = UI.bkLvl = UI.bkSym = null; if (route().sec === "strategies") location.hash = `#/strategies/fund/${v}`; },
  regFilter: (v) => { UI.regFilter = v; }, pfMethod: (v) => { UI.pf.method = v; }, logFollow: (v) => { UI.logFollow = v === "1"; },
};
document.addEventListener("click", (e) => {
  const skipEl = e.target.closest('a.skip[href="#view"], [data-skip-view]');
  if (skipEl) {
    e.preventDefault();
    if (view) {
      if (!view.hasAttribute("tabindex")) view.setAttribute("tabindex", "-1");
      try { view.focus({ preventScroll: false }); } catch (_) { try { view.focus(); } catch (__) { } }
    }
    return;
  }
  const cl = e.target.closest("button[id]");
  if (cl && CLICKS[cl.id] && !cl.disabled) { e.preventDefault(); CLICKS[cl.id](); return; }
  const cp = e.target.closest("[data-copy]");
  if (cp) { e.preventDefault(); copyText(cp.dataset.copy, cp.dataset.copyWhat || "Link"); return; }
  if (e.target.closest("#classic-link")) { e.preventDefault(); try { sessionStorage.setItem("apex.classic", "1"); } catch (_) {} location.href = "/?classic=1"; return; }
  if (e.target.closest("#btn-hide")) { HIDE = !HIDE; store.set("hide", HIDE); scheduleRender(); return; }
  const u = e.target.closest("[data-ui]");
  if (u && UI_SET[u.dataset.ui]) { e.preventDefault(); UI_SET[u.dataset.ui](u.dataset.v); scheduleRender(); return; }
  const mo2 = e.target.closest("[data-more]");
  if (mo2) { const k = mo2.dataset.more; UI.desk.more[k] = k === "liq" ? 1 : (UI.desk.more[k] || 1) + 1; scheduleRender(); return; }
  const pk = e.target.closest("[data-pick]");
  if (pk) { const n = pk.dataset.pick, S = UI.pf; S.picks = (S.picks || []).includes(n) ? S.picks.filter((x) => x !== n) : [...(S.picks || []), n]; S.preset = null; scheduleRender(); return; }
  const pr = e.target.closest("[data-preset]");
  if (pr) { const k = pr.dataset.preset, PF = D("/api/portfolio"), S = UI.pf; if (PF && PF.returns) { S.picks = k === "live" ? Object.keys(pfLivePreset(PF)) : k === "suggest" ? pfSuggest(PF) : []; S.preset = k === "clear" ? null : k; } scheduleRender(); return; }
  if (e.target.closest("[data-variants]")) { UI.pf.showVariants = !UI.pf.showVariants; scheduleRender(); return; }
  const ld = e.target.closest("[data-load]");
  if (ld) { const p = ((D("/api/portfolio") || {}).plans || []).find((x) => x.id === ld.dataset.load); if (p) { const S = UI.pf; S.picks = Object.keys(p.weights || {}); S.method = p.method || S.method; S.capital = p.capital || S.capital; S.preset = null; scheduleRender(); } return; }
  const hr = e.target.closest("tr[data-href]");
  if (hr && !e.target.closest("button,a,input,select")) { location.hash = hr.dataset.href; return; }
});
// The boxes: what is typed is kept, so a redraw after the box is left shows it until it is sent.
document.addEventListener("input", (e) => {
  const t = e.target, id = t && t.id;
  if (t && t.hasAttribute && t.hasAttribute("data-strat-search")) {
    if (!UI.stratOrg) UI.stratOrg = { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
    UI.stratOrg.search = String(t.value || "");
    refreshStrategyOrganizerDom();
    return;
  }
  if (t && t.hasAttribute && t.hasAttribute("data-perf-search")) {
    if (!UI.perfLedger) UI.perfLedger = { search: "", category: "ALL", provenance: "ALL" };
    UI.perfLedger.search = String(t.value || "");
    refreshPerfLedgerDom();
    return;
  }
  if (id === "gear") { UI.gearPick = +t.value; const gv = $("#gear-v"), gs = $("#gear-set"), gg = $("#gear-glide"), tn = D("/api/testnet") || {};
    if (gv) gv.textContent = num(+t.value, 1) + "×"; if (gs) gs.disabled = +t.value === tn.gear && !isNum(tn.gear_target); if (gg) gg.disabled = +t.value === tn.gear; }
  else if (id === "mn-addr" || id === "mn-agent" || id === "mn-cap") UI.mn[{ "mn-addr": "address", "mn-agent": "agent_address", "mn-cap": "cap_usd" }[id]] = t.value;
  else if (id === "bk-size") UI.bkSize = t.value; else if (id === "bk-sym") UI.bkSym = t.value;
  else if (id === "pf-cap") { const v = $("#pf-capv"); if (v) v.textContent = t.value + "%"; }
  else if (id === "reg-q") { UI.regSearch = t.value; clearTimeout(UI.regT); UI.regT = setTimeout(() => { const at = t.selectionStart; t.blur(); scheduleRender(); setTimeout(() => { const n = $("#reg-q"); if (n) { n.focus(); try { n.setSelectionRange(at, at); } catch (x) { } } }, 120); }, 400); }
  else if (id === "dk-q") { UI.desk.q = t.value.trim(); clearTimeout(UI.dkT); UI.dkT = setTimeout(() => { t.blur(); scheduleRender(); setTimeout(() => { const n = $("#dk-q"); if (n) { n.focus(); n.setSelectionRange(n.value.length, n.value.length); } }, 120); }, 400); }
});
document.addEventListener("change", (e) => {
  const t = e.target, id = t && t.id;
  if (t && t.hasAttribute && t.hasAttribute("data-strat-filter-desk")) {
    if (!UI.stratOrg) UI.stratOrg = { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
    UI.stratOrg.desk = String(t.value || "ALL").trim().toUpperCase();
    refreshStrategyOrganizerDom();
    return;
  }
  if (t && t.hasAttribute && t.hasAttribute("data-strat-filter-venue")) {
    if (!UI.stratOrg) UI.stratOrg = { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
    UI.stratOrg.venue = String(t.value || "ALL").trim().toLowerCase();
    refreshStrategyOrganizerDom();
    return;
  }
  if (t && t.hasAttribute && t.hasAttribute("data-perf-filter-prov")) {
    if (!UI.perfLedger) UI.perfLedger = { search: "", category: "ALL", provenance: "ALL" };
    UI.perfLedger.provenance = String(t.value || "ALL").trim().toUpperCase();
    refreshPerfLedgerDom();
    return;
  }
  if (id === "tn-runner") { UI.tnPick = t.value; const sw = $("#tn-switch"); if (sw) sw.disabled = t.value === (D("/api/testnet") || {}).runner; }
  else if (id === "bk-lvl") UI.bkLvl = +t.value;
  else if (id === "pf-cap") { UI.pf.cap = Number(t.value) / 100; t.blur(); scheduleRender(); }
  else if (id === "pf-capital") { UI.pf.capital = Math.max(100, Number(t.value) || 5000); t.blur(); scheduleRender(); }
  else if (id === "log-n") { UI.logN = +t.value; t.blur(); scheduleRender(); }
});
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (b && !b.disabled) { e.preventDefault(); let params = {}; try { params = JSON.parse(b.dataset.params || "{}"); } catch (_) { } control(b.dataset.act, params); return; }
  // Wave 39-C: edition switch, the 3-bucket alert drawer (HUD pills open it on their bucket), simulated-fixture toggle, every page
  const se = e.target.closest("[data-set-edition]");
  if (se) { e.preventDefault(); setEdition(se.dataset.setEdition); return; }
  if (e.target.closest("[data-fos-close-alerts]")) { closeDrawer(); return; }
  const oa = e.target.closest("[data-fos-open-alerts]");
  if (oa) { openAlerts(oa.dataset.fosAlertTab || "live"); return; }
  const atab = e.target.closest("[data-fos-alert-tab]");
  if (atab) { UI.alertTab = ["live", "stale", "sim"].includes(atab.dataset.fosAlertTab) ? atab.dataset.fosAlertTab : "live"; renderDrawer(); return; }
  if (e.target.closest("[data-fos-hide-sim]")) { UI.hideSimulated = !UI.hideSimulated; store.set("hideSimulated", UI.hideSimulated); render(); return; }
  if (e.target.closest("[data-fos-all-pages]")) { cmdOpen(); return; }
  const mo = e.target.closest("[data-money]");
  if (mo) { setMoney(mo.dataset.money); return; }
  const iv = e.target.closest("[data-interval]");
  if (iv) { UI.interval = iv.dataset.interval; store.set("interval", UI.interval); scheduleRender(); return; }
  const tc = e.target.closest("[data-term-coin]");
  if (tc) { UI.termCoin = tc.dataset.termCoin; store.set("termCoin", UI.termCoin); scheduleRender(); return; }
  const tt = e.target.closest("[data-term-tab]");
  if (tt) { UI.termTab = tt.dataset.termTab; store.set("termTab", UI.termTab); scheduleRender(); return; }
  const ov = e.target.closest("[data-ov]");
  if (ov) { const k = ov.dataset.ov; UI.overlays = { ...(UI.overlays || {}), [k]: !(UI.overlays && UI.overlays[k]) }; store.set("overlays", UI.overlays); scheduleRender(); return; }
  const th = e.target.closest("button[data-theme]");
  if (th) { applyTheme(th.dataset.theme); render(); return; }
  if (e.target.closest("[data-intel-open-cmdk]")) { cmdOpen(); return; }
  const iwl = e.target.closest("[data-intel-layout]");
  if (iwl) {
    setDeskLayout(iwl.dataset.intelLayout);
    render();
    return;
  }
  const zct = e.target.closest("[data-zc-tab]");
  if (zct) {
    const tab = String(zct.dataset.zcTab || "all").toLowerCase();
    if (["all", "venues", "sleeves"].includes(tab)) {
      UI.zcTab = tab;
      render();
    }
    return;
  }
  const mdt = e.target.closest("[data-md-tab]");
  if (mdt) {
    const tab = String(mdt.dataset.mdTab || "all").toLowerCase();
    if (["all", "rates", "desks"].includes(tab)) {
      UI.mdTab = tab;
      render();
    }
    return;
  }
  const ltt = e.target.closest("[data-lt-tab]");
  if (ltt) {
    const tab = String(ltt.dataset.ltTab || "all").toLowerCase();
    const allowedLt = (typeof window !== "undefined" && window.ApexIntelWorkbench && window.ApexIntelWorkbench.LIVE_TRACK_TABS) || [
      "all", "couplings", "fleet", "venues", "neural", "estate", "secrets", "pods", "exchanges",
      "zero_cap", "cherry_pick", "perf_ledger", "resurrection", "venues_14",
    ];
    if (allowedLt.includes(tab)) {
      UI.ltTab = tab;
      render();
    }
    return;
  }
  const smt = e.target.closest("[data-sysmap-lt-tab]");
  if (smt) {
    const tab = String(smt.dataset.sysmapLtTab || "all").toLowerCase();
    const allowedLt = (typeof window !== "undefined" && window.ApexIntelWorkbench && window.ApexIntelWorkbench.LIVE_TRACK_TABS) || [
      "all", "couplings", "fleet", "venues", "neural", "estate", "secrets", "pods", "exchanges",
      "zero_cap", "cherry_pick", "perf_ledger", "resurrection", "venues_14",
    ];
    if (allowedLt.includes(tab)) {
      UI.ltTab = tab;
      const href = smt.getAttribute("href");
      if (!href || location.hash === href) render();
    }
    return;
  }
  const mvf = e.target.closest("[data-mv-filter-tier]");
  if (mvf) {
    e.preventDefault();
    const tierVal = String(mvf.dataset.mvFilterTier || "ALL").trim().toUpperCase();
    if (["ALL", "TIER_1", "TIER_2", "TIER_3", "GUARDS"].includes(tierVal)) {
      UI.mvTier = tierVal;
      refreshMultiVenueConnectorDom();
    }
    return;
  }
  const pfc = e.target.closest("[data-perf-filter-cat]");
  if (pfc) {
    e.preventDefault();
    const catVal = String(pfc.dataset.perfFilterCat || "ALL").trim().toUpperCase();
    if (!UI.perfLedger) UI.perfLedger = { search: "", category: "ALL", provenance: "ALL" };
    UI.perfLedger.category = catVal;
    refreshPerfLedgerDom();
    return;
  }
  const pReset = e.target.closest("[data-perf-reset]");
  if (pReset) {
    e.preventDefault();
    UI.perfLedger = { search: "", category: "ALL", provenance: "ALL" };
    const rootEl = pReset.closest('[data-v21-15-perf-ledger="1"]') || document;
    const qEl = rootEl.querySelector("[data-perf-search]");
    if (qEl) qEl.value = "";
    const pvEl = rootEl.querySelector("[data-perf-filter-prov]");
    if (pvEl) pvEl.value = "ALL";
    refreshPerfLedgerDom();
    return;
  }
  const sfs = e.target.closest("[data-strat-filter-status]");
  if (sfs) {
    e.preventDefault();
    const stVal = String(sfs.dataset.stratFilterStatus || "ALL").trim().toUpperCase();
    if (!UI.stratOrg) UI.stratOrg = { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
    UI.stratOrg.status = stVal;
    refreshStrategyOrganizerDom();
    return;
  }
  const srReset = e.target.closest("[data-strat-reset]");
  if (srReset) {
    e.preventDefault();
    UI.stratOrg = { search: "", status: "ALL", desk: "ALL", venue: "ALL" };
    const rootEl = srReset.closest('[data-v21-14-strategy-organizer="1"]') || document;
    const qEl = rootEl.querySelector("[data-strat-search]");
    if (qEl) qEl.value = "";
    const dEl = rootEl.querySelector("[data-strat-filter-desk]");
    if (dEl) dEl.value = "ALL";
    const vEl = rootEl.querySelector("[data-strat-filter-venue]");
    if (vEl) vEl.value = "ALL";
    refreshStrategyOrganizerDom();
    return;
  }
  const iwf = e.target.closest("[data-intel-filter]");
  if (iwf) {
    const cat = String(iwf.dataset.intelFilter || "ALL").toUpperCase();
    const allowedCats = (typeof window !== "undefined" && window.ApexIntelWorkbench && window.ApexIntelWorkbench.CATEGORIES) || ["ALL", "OEV", "HIP-3", "SQUEEZE", "DEPEG", "GEX", "CRISIS", "PRED", "PRIME", "TCA", "REGIME", "COMP", "MARGIN", "CREDIT", "OPT", "SLA", "CARRY"];
    if (allowedCats.includes(cat)) {
      UI.intelFilter = cat;
      render();
    }
    return;
  }
  const iwj = e.target.closest("[data-intel-jump-card]");
  if (iwj && !e.target.closest("a,button")) {
    const k = String(iwj.dataset.intelJumpCard || "");
    const sel = k === "hip3" ? '[data-telemetry-spine-tile="1"]' : (k ? `[data-intel-card="${k}"]` : "");
    if (k && k !== "hip3" && ensureCardVisibleInLayout(k)) render();
    if (sel) focusIntelTarget(sel);
    return;
  }
  const ws = e.target.closest("[data-workspace-id]");
  if (ws) {
    UI.workspace = ws.dataset.workspaceId;
    store.set("workspace", UI.workspace);
    const ck = D("/api/cockpit");
    const hit = ((ck && ck.workspaces) || []).find((x) => x && x.id === UI.workspace);
    if (hit && hit.default_theme && !store.get("themeId")) { UI.themeId = hit.default_theme; applyBrand(); }
    if (ws.dataset.route && /^#\/[a-z0-9/_-]+$/i.test(ws.dataset.route)) location.hash = ws.dataset.route;
    render();
    return;
  }
  const hm = e.target.closest("[data-hero-mode]");
  if (hm) {
    const m = hm.dataset.heroMode;
    if (["real_pc", "omnibus_82", "total_12pillar"].includes(m)) {
      UI.heroMode = m;
      store.set("heroMode", m);
      render();
    }
    return;
  }
  const rpv = e.target.closest("[data-realpc-view]");
  if (rpv) {
    const v = rpv.dataset.realpcView;
    if (["separate", "hl_only"].includes(v)) {
      UI.realPcView = v;
      store.set("realPcView", v);
      render();
    }
    return;
  }
  const omv = e.target.closest("[data-omni-variant]");
  if (omv) {
    const v = omv.dataset.omniVariant;
    if (["separate", "prime_max", "haircut_070", "cost_2x"].includes(v)) {
      UI.omnibusVariant = v;
      store.set("omnibusVariant", v);
      render();
    }
    return;
  }
  const tsp = e.target.closest("[data-ts-profile]");
  if (tsp) {
    UI.totalProfile = tsp.dataset.tsProfile;
    store.set("totalProfile", UI.totalProfile);
    render();
    return;
  }
  const ds = e.target.closest("[data-density-set]");
  if (ds) {
    if (!VIEWER) {
      const next = ds.dataset.densitySet === "pro" ? "pro" : "simple";
      UI.density = next;
      store.set("density", next);
      if (document.body && document.body.dataset) document.body.dataset.density = next;
      drawChrome(route());
      render();
    }
    return;
  }
  if (e.target.closest("[data-density-toggle]")) {
    if (!VIEWER) {
      UI.density = UI.density === "pro" ? "simple" : "pro";
      store.set("density", UI.density);
      if (document.body && document.body.dataset) document.body.dataset.density = UI.density;
      drawChrome(route());
      render();
    }
    return;
  }
  if (e.target.closest("[data-enter-preview]")) {
    if (ROLE === "owner" && !IS_PREVIEW) {
      try { sessionStorage.setItem("apexPreview", "investor"); } catch (_) {}
      purgeCache(null);
      if (typeof location !== "undefined" && location.reload) location.reload();
    }
    return;
  }
  if (e.target.closest("[data-exit-preview]")) {
    if (IS_PREVIEW) {
      try { sessionStorage.removeItem("apexPreview"); } catch (_) {}
      purgeCache(null);
      // W63 E2: a preview the server marked (?preview=investor) would come back on a reload: open the same page without it.
      const out = typeof location !== "undefined" ? previewExitUrl(location.href) : null;
      if (out && location.replace) location.replace(out);
      else if (typeof location !== "undefined" && location.reload) location.reload();
    }
    return;
  }
  const isl = e.target.closest("[data-inspect-sleeve]");
  if (isl) { openDrawer("sleeve", isl.dataset.inspectSleeve); return; }
  const ivn = e.target.closest("[data-inspect-venue]");
  if (ivn) { openDrawer("venue", ivn.dataset.inspectVenue); return; }
  const wrt = e.target.closest("[data-wr-tab]");
  if (wrt) {
    const next = wrt.dataset.wrTab;
    if (["radar", "council", "gates"].includes(next) && UI.wrTab !== next) {
      UI.wrTab = next;
      if (WOW_CTRLS.waterfall) WOW_CTRLS.waterfall._el = null;
      if (WOW_CTRLS.liqMagnet) WOW_CTRLS.liqMagnet._el = null;
      render();
    }
    return;
  }
  const wro = e.target.closest("[data-wr-orient]");
  if (wro) {
    const next = wro.dataset.wrOrient === "horizontal" ? "horizontal" : "vertical";
    if (UI.wrOrient !== next) { UI.wrOrient = next; render(); }
    return;
  }
  const wrg = e.target.closest("[data-wr-gfilter]");
  if (wrg) {
    const next = wrg.dataset.wrGfilter || "ALL";
    if (["ALL", "PASS", "WARN", "BLOCK"].includes(next) && UI.wrGateFilter !== next) {
      UI.wrGateFilter = next;
      render();
    }
    return;
  }
  const s1f = e.target.closest("[data-stage1-filter]");
  if (s1f) {
    const next = String(s1f.dataset.stage1Filter || "ALL").toUpperCase();
    if (["ALL", "TOKYO", "SOLANA", "ATTENTION"].includes(next) && UI.wrStage1Filter !== next) {
      UI.wrStage1Filter = next;
      render();
    }
    return;
  }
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
  const v23Exp = e.target.closest("[data-v23-export]");
  if (v23Exp) {
    e.preventDefault();
    const kind = String(v23Exp.dataset.v23Export || "").trim().toLowerCase();
    const [panel, fmt] = kind.split("-");
    let exp = null;
    if (panel === "waterfall" && window.ApexWarRoom) {
      const wr = D("/api/war-room") || {};
      const content = fmt === "csv" ? window.ApexWarRoom.exportProfitWaterfallCsv(wr) : window.ApexWarRoom.exportProfitWaterfallJson(wr);
      exp = { filename: `apex_profit_waterfall.${fmt === "csv" ? "csv" : "json"}`, mime: fmt === "csv" ? "text/csv;charset=utf-8" : "application/json;charset=utf-8", content };
    } else if (window.ApexIntelWorkbench && typeof window.ApexIntelWorkbench.exportPanelData === "function") {
      const ov = D("/api/overview") || {};
      const ks = D("/api/kill_status");
      exp = window.ApexIntelWorkbench.exportPanelData(panel, ks ? { ...ov, kill_status: ks } : ov, fmt || "json");
    }
    if (exp && typeof exp.content === "string" && typeof Blob !== "undefined" && typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
      const blob = new Blob([exp.content], { type: exp.mime || "application/octet-stream" });
      const href = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = href;
      a.download = exp.filename || "apex_export.json";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => { try { URL.revokeObjectURL(href); } catch (_) { } }, 1000);
    }
    return;
  }
  const li = e.target.closest("#cmdk-list li[data-i]");
  if (li) { cmdRun(CMD.items[+li.dataset.i]); return; }
});
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); cmdOpen(); return; }
  if (e.key === "Escape" && UI.drawer) { closeDrawer(); return; }
  const t = e.target, typing = t && (t.isContentEditable || /^(INPUT|SELECT|TEXTAREA)$/.test(t.tagName || "")) || $("#cmdk").open || $("#confirm").open;
  if (!typing && !e.ctrlKey && !e.metaKey && !e.altKey) {                  // g then a letter jumps to a section; : or / opens Bloomberg Command Bar; ? opens this page's help
    if (e.key === ":" || e.key === "/") { e.preventDefault(); UI.goAt = 0; cmdOpen(); return; }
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
if (view && typeof view.addEventListener === "function") {
  view.addEventListener("focusout", () => { if (UI.viewDeferred) setTimeout(() => { if (UI.viewDeferred && !busy()) render(); }, 0); });
  // A slider held by the pointer is never swapped out from under the drag; the held refresh runs when it is released.
  view.addEventListener("pointerdown", (e) => { const t = e && e.target; if (t && t.tagName === "INPUT" && /^range$/i.test(t.type || "")) UI.dragging = true; }, true);
  const release = () => { if (!UI.dragging) return; UI.dragging = false; if (UI.viewDeferred) scheduleRender(); };
  document.addEventListener("pointerup", release, true);
  document.addEventListener("pointercancel", release, true);
  // The reader's own drawers, by page: opened or closed by hand, they stay that way across every refresh of the page.
  view.addEventListener("toggle", (e) => {
    const d = e && e.target;
    if (!d || d.tagName !== "DETAILS") return;
    const k = drawerKey(d);
    if (!k) return;
    const set = drawerSet();
    if (d.open) set.add(k); else set.delete(k);
  }, true);
}
{ const cf = typeof document !== "undefined" ? $("#confirm") : null; if (cf && typeof cf.addEventListener === "function") cf.addEventListener("close", () => { if (UI.viewDeferred) scheduleRender(); }); }
document.addEventListener("visibilitychange", () => { if (!document.hidden) scheduleRender(); });
document.addEventListener("apex:pods-updated", () => {
  purgeCache("/api/cockpit");
  load("/api/cockpit").then(() => scheduleRender()).catch(() => {});
});
document.addEventListener("apex:stream", (ev) => {
  const det = (ev && ev.detail) || {};
  UI.streamLive = { mode: det.mode || "push", at: det.at || Date.now(), grand_main: det.grand_main || null };
  try { drawHud(); } catch (_) { }                         // the HUD's counts and link state follow each live frame, in place
  try { refreshTermWatchlist(); } catch (_) { }             // the licensed watchlist's public prices, in place
  const badge = $("#fv-sse-badge");
  if (badge) {
    const lbl = det.mode === "push" ? "Live stream" : det.mode === "poll" ? "Live poll" : "Syncing";
    badge.className = "pill " + (det.mode === "push" || det.mode === "poll" ? "ok" : "");
    badge.innerHTML = `<span class="fv-live-dot"></span> ${esc(lbl)}`;
  }
  const gmTick = det.grand_main && typeof det.grand_main === "object" ? det.grand_main : null;
  const fpb = gmTick && gmTick.forward_paper_book && gmTick.forward_paper_book.available ? gmTick.forward_paper_book : null;
  if (fpb) {
    const pNavEl = $('[data-live="gm_paper_nav"]');
    const pNavNum = Number(fpb.nav_usd);
    if (pNavEl && Number.isFinite(pNavNum)) pNavEl.textContent = HIDE ? "$••••" : `$${pNavNum.toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
    const pPnlEl = $('[data-live="gm_paper_pnl"]');
    const pPnlNum = Number(fpb.cumulative_pnl_usd);
    if (pPnlEl && Number.isFinite(pPnlNum)) {
      const sgn = pPnlNum >= 0 ? "+" : "-";
      const rTxt = isNum(fpb.return_pct) ? ` (${fpb.return_pct >= 0 ? "+" : ""}${fpb.return_pct.toFixed(2)}%)` : "";
      pPnlEl.textContent = `${sgn}$${Math.abs(pPnlNum).toLocaleString("en-US", { maximumFractionDigits: 0 })}${rTxt}`;
    }
  }
});
setInterval(() => { $$("time[data-at]").forEach((t) => { t.textContent = agoText(+t.dataset.at); }); }, 5000);
setInterval(() => { const T = fosTriage(), slot = $("#fos-hud-slot"); if (T && slot && !document.hidden && typeof slot.querySelector === "function") T.updateHudClock(slot); }, 1000);
setInterval(() => { if (!document.hidden) scheduleRender(); }, 20000);
setInterval(() => {
  const current = route();
  if (!document.hidden && !VIEWER && !wireIsTerminal() && current.sec === "risk" && current.tab === "liquidation" && window.ApexLiquidation) {
    ensure(window.ApexLiquidation.path);
  }
}, 5000);
setInterval(() => { const R = route(); if (!document.hidden && R.sec === "system" && R.tab === "logs" && UI.logFollow && UI.logName && !VIEWER && !busy()) load("/api/log", logQ()); }, 5000);   // follow, as the classic Logs
checkBuild();
setInterval(() => { if (!document.hidden) checkBuild(); }, 30000);

// Audit A18 / W63 E8: ?t=<token> is stripped from the address bar at the top of this file (stripLinkToken), before anything renders,
// and unconditionally: the web-app manifest's start_url no longer carries the token (server.py), so nothing depends on it staying.

// Phone PWA app-shell service worker: register /sw.js over HTTPS and reload cleanly when the PC serves an updated page.
if (typeof navigator !== "undefined" && "serviceWorker" in navigator) {
  navigator.serviceWorker.addEventListener("message", (e) => {
    if (!e.data || e.data.type !== "apex-page-updated" || busy()) return;
    const RR = reloadedFor("sw:" + e.data.id);
    if (!RR.done && RR.kept) location.reload();
  });
  if (typeof location !== "undefined" && location.protocol === "https:") {
    window.addEventListener("load", () => {
      const reg = (isLicensed() || EDITION_LOCKED_TERMINAL)
        ? navigator.serviceWorker.register("/sw.js?edition=terminal", { scope: "/" })
        : navigator.serviceWorker.register("/sw.js", { scope: "/" });
      reg.then(() => notifySwEdition(UI.edition)).catch(() => {});
    });
  }
}

loadCache();
// Wave 39-C: one delegated binding on #view for the edition studio (Home lenses, MM quote planner, execution algos, AUM calculator).
if (fosStudio() && view && typeof view.addEventListener === "function") fosStudio().bindInteractiveControls(view, UI.fosState, onFosChange);
applyEditionChrome();
try {
  render();
} catch (err) {
  if (view) {
    view.innerHTML = `<div class="card err"><b>APEX failed to draw this view</b><div class="small">${esc(err && err.message ? err.message : String(err))}</div><button class="ghost" id="btn-reset-cache" style="margin-top:8px">Clear device cache & reload</button></div>`;
    const btn = $("#btn-reset-cache");
    if (btn) btn.onclick = () => { try { localStorage.clear(); } catch (_) {} location.reload(); };
  }
}
