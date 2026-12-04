/* APEX Control Center 2.0 — the live layer (owner, 2026-11-20: the new page "feels too static").
   One subscription to the Control Center's own /api/stream (Server-Sent Events, read with fetch so the page's X-APEX-Token header goes
   with it, exactly as every other read); when the stream cannot be held, /api/stream?once=1 every 5 s instead. Nothing else is read and
   nothing is sent: no control, no other host.
   It moves what app.js draws, in place, without redrawing pages:
   - a ticker tape (coins held by the money chosen, then the market's top coins), each price flashing on its tick; tap a coin for its page;
   - a LIVE dot with the age of the last update (amber, then red, when it stops), countdowns to the next funding and the next hourly pass;
   - the headline numbers count to their new value; open positions' mark, P&L and % from entry move, each with a sparkline of its ticks;
   - the P&L chart on Home gains a point per tick; a heatmap of the positions on Trade; market movers on Markets;
   - toasts for new fills, tripped limits and alerts; hover or tap any number for its source and time; space pauses.
   Live figures are the account as last read, restated at the live mid (stream.py says how); each says so where it is shown.
   app.js redraws its pages from scratch; a MutationObserver on #view puts the live parts back after every redraw, before it is painted.
   Everything here is inside one function, so no name can clash with app.js. */
(function () {
  "use strict";
  const W = typeof window !== "undefined" ? window : globalThis;
  const doc = document;
  const TOKEN = ((doc.querySelector('meta[name="apex-token"]') || {}).content) || "";
  const STREAM = "/api/stream";
  const TOPICS = Object.freeze(["pnl", "fleet", "risk", "alerts", "carry", "meme_shield"]);
  const TOPIC_SET = new Set(TOPICS);
  const POLL_MS = 5000, STALE_MS = 12000, DEAD_MS = 25000, TICKS = 40, CHART_EVERY_MS = 5000;
  const BACKOFF_BASE_MS = 1000, BACKOFF_MAX_MS = 30000;
  const mq = W.matchMedia ? W.matchMedia("(prefers-reduced-motion: reduce)") : null;
  let REDUCED = !!(mq && mq.matches);
  if (mq && mq.addEventListener) mq.addEventListener("change", (e) => { REDUCED = e.matches; drawTapeTrack(true); });
  const NARROW = W.matchMedia ? W.matchMedia("(max-width: 699px)") : null;
  const raf = W.requestAnimationFrame ? (f) => W.requestAnimationFrame(f) : (f) => setTimeout(() => f(Date.now()), 16);
  const nowMs = () => Date.now();

  const L = {
    snap: null, gotAt: 0, beatAt: 0, mode: "connecting", connState: "connecting", paused: false, pending: null, queued: false,
    fails: 0, reconnectAttempt: 0, nextRetryMs: 0, serverRetryMs: 3000, lastEventId: 0, replayGapCount: 0, topics: {},
    ctl: null, seenFills: null, seenAlerts: null, hist: {}, histAt: {}, session: {}, series: { testnet: [], mainnet: [] }, chartAt: 0,
    tapeKey: "", tape: new Map(), anims: new Map(), rows: new Map(), lastMidsAt: {},
  };

  function nextBackoffMs(attempt, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const base = isNum(o.baseMs) && o.baseMs > 0 ? o.baseMs : BACKOFF_BASE_MS;
    const cap = isNum(o.maxMs) && o.maxMs >= base ? o.maxMs : BACKOFF_MAX_MS;
    const n = Math.max(1, Math.floor(isNum(attempt) ? attempt : 1));
    return Math.min(cap, Math.round(base * Math.pow(2, Math.min(n - 1, 6))));
  }

  /* -------------------------------------------------------------------------------- formatting (the same as app.js's) */
  const isNum = (v) => typeof v === "number" && isFinite(v);
  const DASH = '<span class="faint">–</span>';
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const loc = (v, d) => Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  const fusd = (v, d = 0) => (isNum(v) ? (v < 0 ? "−$" : "$") + loc(v, d) : DASH);
  const sign = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
  const fsusd = (v, d = 0) => (isNum(v) ? `<span class="${sign(v)}">${v > 0 ? "+" : v < 0 ? "−" : ""}$${loc(v, d)}</span>` : DASH);
  function fk(v) { if (!isNum(v)) return DASH; const a = Math.abs(v), s = v < 0 ? "−$" : "$"; return a >= 1e6 ? s + (a / 1e6).toFixed(2) + "M" : a >= 1e4 ? s + (a / 1e3).toFixed(1) + "k" : s + a.toLocaleString("en-US", { maximumFractionDigits: 0 }); }
  function fpx(v) { if (!isNum(v)) return DASH; const a = Math.abs(v); return v.toLocaleString("en-US", { maximumFractionDigits: a >= 100 ? 2 : a >= 1 ? 4 : 6 }); }
  const fpct = (v, d = 2) => (isNum(v) ? `<span class="${sign(v)}">${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v * 100).toFixed(d)}%</span>` : DASH);
  const upct = (v, d = 1) => (isNum(v) ? (Math.max(0, v) * 100).toFixed(d) + "%" : DASH);
  function agoS(ms) { if (!isNum(ms)) return "time unknown"; const s = Math.max(0, (nowMs() - ms) / 1000); return s < 60 ? Math.round(s) + " s ago" : s < 3600 ? Math.round(s / 60) + " min ago" : (s / 3600).toFixed(1) + " h ago"; }
  function clockOf(ms) { if (!isNum(ms)) return "–"; const s = Math.max(0, Math.round((ms - nowMs()) / 1000)); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60; return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0"); }
  const utc = (ms) => (isNum(ms) ? new Date(ms).toISOString().slice(11, 19) + " UTC" : "");
  const isSpot = (c) => String(c).includes("spot");
  // The headline numbers app.js marks with data-live and live.js moves (including live drawdown restated from peak).
  const KPI = { nav: 1, pnl_reset: 1, pnl_24h: 1, drawdown: 1, upnl_total: 1, long: 1, short: 1, net: 1, gross: 1 };

  /* -------------------------------------------------------------------------------- small DOM helpers (layout is never read in a tick) */
  function mk(tag, cls, html) { const e = doc.createElement(tag); if (cls) e.className = cls; if (html !== undefined) e.innerHTML = html; return e; }
  const kids = (e) => (e && e.children ? Array.prototype.slice.call(e.children) : []);
  const all = (e, sel) => (e && e.querySelectorAll ? Array.prototype.slice.call(e.querySelectorAll(sel)) : []);
  const txt = (e) => (e ? String(e.textContent || "").trim() : "");
  function after(ref, node) { const p = ref.parentNode, k = kids(p), i = k.indexOf(ref); p.insertBefore(node, k[i + 1] || null); }
  function flash(el, dir) {
    if (!el || REDUCED || !dir || typeof el.animate !== "function") return;
    // a short tint, not a block: on a tick most prices move at once, and a strong flash on each made the tape strobe (screenshots, 2026-11-20)
    el.animate([{ backgroundColor: dir > 0 ? "rgba(214,251,62,.16)" : "rgba(255,79,94,.18)" }, { backgroundColor: "rgba(0,0,0,0)" }], { duration: 650, easing: "ease-out" });
  }
  function setSrc(el, label, at) { if (!el || !el.setAttribute) return; el.setAttribute("data-lv-src", label); if (isNum(at)) el.setAttribute("data-lv-at", String(at)); }
  function count(el, to, fmt) {                       // a number counts to its new value; the first value is written at once
    if (!el) return;
    const from = el.__lv;
    el.__lv = to;
    if (!isNum(to)) { el.innerHTML = fmt(to); L.anims.delete(el); return; }
    if (!isNum(from) || from === to || REDUCED) { L.anims.delete(el); el.innerHTML = fmt(to); if (isNum(from) && from !== to) flash(el, to - from); return; }
    L.anims.set(el, { from: L.anims.has(el) ? L.anims.get(el).cur : from, to, fmt, t0: nowMs(), cur: from });
    flash(el, to - from);
    if (L.anims.size === 1) raf(stepAnims);
  }
  function stepAnims() {
    const t = nowMs();
    for (const [el, a] of L.anims) {
      const k = Math.min(1, (t - a.t0) / 450), e = 1 - Math.pow(1 - k, 3);
      a.cur = a.from + (a.to - a.from) * e;
      el.innerHTML = a.fmt(k >= 1 ? a.to : a.cur);
      if (k >= 1) L.anims.delete(el);
    }
    if (L.anims.size) raf(stepAnims);
  }
  function spark(vals, up) {
    const v = (vals || []).filter(isNum);
    if (v.length < 2) return '<svg class="lv-spark" viewBox="0 0 64 18" aria-hidden="true"></svg>';
    let lo = Math.min(...v), hi = Math.max(...v);
    if (hi - lo < 1e-12) { lo -= 1; hi += 1; }
    const d = v.map((x, i) => `${i ? "L" : "M"}${((i / (v.length - 1)) * 64).toFixed(1)},${(17 - ((x - lo) / (hi - lo)) * 16).toFixed(1)}`).join("");
    return `<svg class="lv-spark ${up ? "up" : "down"}" viewBox="0 0 64 18" preserveAspectRatio="none" aria-hidden="true"><path d="${d}"/></svg>`;
  }

  /* -------------------------------------------------------------------------------- which money, which page */
  function money() {
    try { if (typeof UI === "object" && UI && UI.money) return UI.money; } catch (e) { /* app.js not loaded */ }
    const m = doc.getElementById("money");
    const on = kids(m).find((b) => b.getAttribute && b.getAttribute("aria-pressed") === "true");
    return (on && on.dataset && on.dataset.money) || "testnet";
  }
  function hidden() {                                   // app.js's hide-balance switch: the account's value is never shown while it is on
    try { if (typeof HIDE !== "undefined") return !!HIDE; } catch (e) { }
    const b = doc.getElementById("btn-hide");
    return !!(b && b.getAttribute && b.getAttribute("aria-pressed") === "true");
  }
  const netOf = (m) => (m === "live" ? "mainnet" : m === "testnet" ? "testnet" : null);
  // Wave 40-E IP firewall: the licensed APEX TERMINAL edition sees public market data only. No held coin, no fill or limit toast, no
  // internal loop, pass or fund-tick status, and every coin link opens the licensed Pro chart (#/terminal), never the blocked coin page.
  const isLicensed = () => { try { return (typeof UI === "object" && UI && UI.edition === "terminal") || (doc.body && doc.body.dataset && doc.body.dataset.edition === "terminal"); } catch (e) { return false; } };
  const coinHref = (c) => (isLicensed() ? "#/terminal" : "#/coin/" + encodeURIComponent(c));
  function safeDecode(s) {
    try { return decodeURIComponent(s); } catch (_) { return String(s || ""); }
  }
  function page() {
    const p = String((W.location && W.location.hash) || "#/home").replace(/^#\/?/, "").split("/");
    return { sec: p[0] || "home", tab: p[1] || "", coin: p[0] === "coin" ? safeDecode(p[1] || "") : null };
  }
  function paperHeld() {
    try { if (typeof acc === "function") { const A = acc(); return A && A.ok && Array.isArray(A.open) ? A.open.map((p) => String(p.coin)).filter((c) => !isSpot(c)) : []; } } catch (e) { }
    return [];
  }

  /* -------------------------------------------------------------------------------- the bar: tape and status */
  let bar, track, stateEl, fundEl, passEl, loopsEl, hourEl, dotEl, tipEl;
  function buildBar() {
    if (doc.getElementById("lv-bar")) return;
    bar = mk("div", "lv-bar");
    bar.id = "lv-bar";
    const tape = mk("div", "lv-tape");
    tape.id = "lv-tape";
    tape.setAttribute("aria-label", "Prices, live");
    track = mk("div", "lv-track");
    tape.appendChild(track);
    const st = mk("div", "lv-status");
    st.id = "lv-status";
    st.setAttribute("aria-live", "off");
    dotEl = mk("span", "lv-dot");
    stateEl = mk("span", "lv-state", "Connecting…");
    stateEl.id = "lv-state";
    fundEl = mk("span", "lv-cd");
    fundEl.id = "lv-fund";
    passEl = mk("span", "lv-cd");
    passEl.id = "lv-pass";
    loopsEl = mk("span", "lv-cd lv-wide");
    loopsEl.id = "lv-loops";
    hourEl = mk("span", "lv-cd lv-wide");
    hourEl.id = "lv-hour";
    const hint = mk("span", "lv-hint lv-wide", "space pauses");
    for (const e of [dotEl, stateEl, fundEl, passEl, loopsEl, hourEl, hint]) st.appendChild(e);
    bar.appendChild(tape);
    bar.appendChild(st);
    const main = doc.querySelector(".main") || doc.body;
    main.insertBefore(bar, main.firstChild || null);
    tipEl = mk("div", "lv-tip");
    tipEl.id = "lv-tip";
    tipEl.setAttribute("role", "tooltip");
    tipEl.hidden = true;
    doc.body.appendChild(tipEl);
  }
  function tapeCoins(s, m) {
    const net = isLicensed() ? null : netOf(m);
    const held = isLicensed() ? [] : net ? (((s.accounts || {})[net] || {}).positions || []).map((p) => p.coin).filter((c) => !isSpot(c)) : paperHeld();
    const out = [];
    for (const c of held) if (!out.some((x) => x.coin === c)) out.push({ coin: c, net: net || "mainnet", held: true });
    for (const c of s.top || []) if (!out.some((x) => x.coin === c)) out.push({ coin: c, net: "mainnet", held: false });
    return out.filter((x) => isNum(((s.mids || {})[x.net] || {})[x.coin]));
  }
  function drawTapeTrack(force) {
    if (!track || !L.snap) return;
    const lic = isLicensed();
    const items = tapeCoins(L.snap, money()), key = items.map((x) => x.net + x.coin).join(",") + (REDUCED ? "r" : "") + (lic ? "|lic" : "");
    if (!force && key === L.tapeKey) return false;
    L.tapeKey = key;
    L.tape = new Map();
    track.innerHTML = "";
    const copies = REDUCED ? 1 : 2;                    // the strip scrolls as one endless loop: two copies, moved by half its width
    for (let k = 0; k < copies; k++) {
      for (const x of items) {
        const a = mk("a", "lv-item" + (x.held && !lic ? " held" : ""));
        a.setAttribute("href", lic ? "#/terminal" : "#/coin/" + encodeURIComponent(x.coin));
        a.setAttribute("data-coin", x.coin);
        if (lic) a.setAttribute("data-term-coin", x.coin);       // app.js switches the licensed Pro chart to this coin
        if (k) a.setAttribute("aria-hidden", "true"), a.setAttribute("tabindex", "-1");
        const b = mk("b", "", esc(x.coin)), p = mk("span", "lv-px num"), c = mk("span", "lv-ch num");
        a.appendChild(b); a.appendChild(p); a.appendChild(c);
        track.appendChild(a);
        const r = L.tape.get(x.coin) || { x, els: [] };
        r.els.push({ a, p, c });
        L.tape.set(x.coin, r);
      }
    }
    track.style.setProperty && track.style.setProperty("--lv-dur", Math.max(20, items.length * 3.2) + "s");
    track.className = "lv-track" + (REDUCED ? "" : " run");
    return true;
  }
  function drawTape(s, fresh) {
    const rebuilt = drawTapeTrack(false);
    for (const [coin, r] of L.tape) {
      const net = r.x.net, mid = ((s.mids || {})[net] || {})[coin], cx = ((s.ctx || {})[net] || {})[coin] || {};
      const ch = isNum(mid) && cx.prev ? mid / cx.prev - 1 : null, last = r.last;
      const at = (s.mids_at || {})[net];
      for (const e of r.els) {
        const pt = fpx(mid).replace(/<[^>]+>/g, "");
        e.p.textContent = pt;
        // a price that loses a trailing digit would pull the rest of the moving strip left: its box keeps the widest it has shown
        if (pt.length > (e.pw || 0)) { e.pw = pt.length; if (e.p.style) e.p.style.minWidth = (pt.length * 0.86).toFixed(1) + "ch"; }
        e.c.innerHTML = isNum(ch) ? fpct(ch) : '<span class="faint">24h –</span>';
        setSrc(e.a, `${coin}: Hyperliquid ${net} mid, 24 h against prevDayPx${r.x.held && !isLicensed() ? " · held" : ""}`, at);
        if (fresh && !rebuilt && isNum(last) && isNum(mid) && mid !== last) flash(e.p, mid - last);
      }
      r.last = mid;
    }
  }
  // The pill's colour and words for a snapshot. Audit 2026-11-21 (A4): a poller that had never read a price (mids_at null: the exchange
  // unreachable since the app started) showed a green, pulsing "LIVE · updated 1 s ago", since only an old price turned it amber.
  function pillState(s, net, gotAt, beatAt, t, mode) {
    const age = gotAt ? t - gotAt : null, beat = Math.max(gotAt, beatAt);
    const midsAt = (s.mids_at || {})[net || "mainnet"];
    const dead = !beat || t - beat > DEAD_MS, none = !isNum(midsAt), old = !none && t - midsAt > STALE_MS * 2;
    const k = dead ? "bad" : age > STALE_MS || none || old ? "warn" : "ok";
    let text = `${dead ? "OFFLINE" : none ? "NO PRICES" : mode === "poll" ? "POLLING" : "LIVE"} · updated ${agoS(gotAt)}`;
    if (old) text += ` · prices ${agoS(midsAt)}`;            // "NO PRICES" says the rest; the pill's source line names what failed
    return [k, text];
  }
  /* end pillState */
  function drawStatus() {
    if (!stateEl) return;
    const s = L.snap, t = nowMs();
    const net = netOf(money());
    let k = "ok", text, conn = L.connState || "connecting";
    if (L.paused) { k = "pause"; text = "PAUSED · space resumes"; conn = "paused"; }
    else if (L.connState === "reconnecting") {
      k = "warn";
      const sec = Math.max(1, Math.ceil((L.nextRetryMs || BACKOFF_BASE_MS) / 1000));
      text = `RECONNECTING (${sec}s)` + (L.lastEventId ? ` · #${L.lastEventId}` : "");
      conn = "reconnecting";
    } else if (!s) {
      k = L.mode === "poll" ? "warn" : "";
      text = L.mode === "poll" ? "Polling…" : "Connecting…";
      conn = L.mode === "poll" ? "polling" : "connecting";
    } else {
      [k, text] = pillState(s, net, L.gotAt, L.beatAt, t, L.mode);
      conn = k === "bad" ? "offline" : L.mode === "poll" ? "polling" : "live";
    }
    dotEl.className = "lv-dot " + k + (k === "ok" && !REDUCED ? " pulse" : "");
    stateEl.className = "lv-state " + k;
    stateEl.textContent = text;
    if (stateEl.setAttribute) {
      stateEl.setAttribute("data-lv-conn", conn);
      stateEl.setAttribute("data-lv-seq", String(L.lastEventId || 0));
      stateEl.setAttribute("data-lv-retry-ms", String(L.nextRetryMs || 0));
    }
    const stBox = doc.getElementById("lv-status");
    if (stBox && stBox.setAttribute) stBox.setAttribute("data-lv-conn", conn);
    const lic = isLicensed();
    setSrc(stateEl, s ? (lic ? `Public market stream: ${L.mode === "poll" ? "polled every 5 s" : "pushed every " + (s.poll_s || 3) + " s"}${L.lastEventId ? " · seq #" + L.lastEventId : ""}`
      : `Live stream /api/stream: ${L.mode === "poll" ? "polled every 5 s" : "pushed every " + (s.poll_s || 3) + " s"} · ${s.streams || 0} stream(s) open on the PC`
      + (L.lastEventId ? ` · seq #${L.lastEventId}` : "")
      + (L.reconnectAttempt ? ` · retry #${L.reconnectAttempt} (${Math.ceil((L.nextRetryMs || 0) / 1000)}s backoff)` : "")
      + (Object.keys(s.errors || {}).length ? " · not read: " + Object.entries(s.errors).map(([n, e]) => `${n} (${e.error}, retry in ${e.retry_in_s} s)`).join("; ") : "")) : (lic ? "Public market stream" : "Live stream /api/stream"), L.gotAt);
    if (!s) return;
    if (lic) {                                          // the licensed edition: funding clock only; no internal pass, loop or fund-tick status
      const c0 = s.clock || {};
      fundEl.textContent = "Funding " + clockOf(c0.funding_next_ms);
      setSrc(fundEl, `Hyperliquid funding · next at ${utc(c0.funding_next_ms)}`);
      for (const el of [passEl, loopsEl, hourEl]) {
        if (el.textContent) el.textContent = "";
        el.className = el === passEl ? "lv-cd" : "lv-cd lv-wide";
        if (el.removeAttribute) { el.removeAttribute("data-lv-src"); el.removeAttribute("data-lv-at"); }
      }
      return;
    }
    const c = s.clock || {}, pass = (c.passes || [])[0];
    fundEl.textContent = "Funding " + clockOf(c.funding_next_ms);
    setSrc(fundEl, `${c.funding_rule || "Hyperliquid funding"} · next at ${utc(c.funding_next_ms)}`);
    passEl.textContent = pass ? "Hourly pass " + clockOf(pass.next_ms) : "";
    if (pass) setSrc(passEl, pass.rule);
    const lp = s.loops || [], up = lp.filter((l) => l.running === true).length, down = lp.filter((l) => l.running === false);
    loopsEl.textContent = lp.length ? `Loops ${up}/${lp.length}` : "";
    loopsEl.className = "lv-cd lv-wide" + (down.length ? " warn-t" : "");
    setSrc(loopsEl, lp.map((l) => `${l.label || l.name}: ${l.running === true ? "running" : l.running === false ? "stopped" : "unknown"}${l.note ? " (" + l.note + ")" : ""}`).join(" · ") || "no loops read", (s.heart || {}).overview_at);
    const f = (s.heart || {}).fund || {};
    hourEl.textContent = isNum(f.age_s) ? `Hourly run ${f.age_s < 3600 ? Math.round(f.age_s / 60) + " min" : (f.age_s / 3600).toFixed(1) + " h"} ago` : "";
    hourEl.className = "lv-cd lv-wide" + (isNum(f.age_s) && f.age_s > 2 * 3600 ? " warn-t" : "");
    setSrc(hourEl, `The hourly fund tick's last good run (state/fund/health.json)${f.errors ? ", " + f.errors + " errors in a row" : ""}`, (s.heart || {}).overview_at);
  }

  /* -------------------------------------------------------------------------------- the page's own numbers, moved in place */
  function decorate() {
    const view = doc.getElementById("view");
    if (!view) return;
    const R = page(), m = money(), net = isLicensed() ? null : netOf(m);
    L.rows = new Map();
    for (const card of all(view, ".card")) {                                       // every number of a card carries the card's source
      const s = card.querySelector(".src");
      if (!s) continue;
      const tm = s.querySelector("time"), at = tm ? Number(tm.getAttribute("data-at")) : null, label = "Source: " + txt(s).replace(/\s*·\s*(time unknown|[^·]*\bago)$/, "");
      for (const el of all(card, ".big").concat(all(card, "td.n"))) if (!el.getAttribute("data-lv-src")) setSrc(el, label, at);
    }
    if (net) {
      // app.js marks the numbers live.js may move: data-live="<key>" on the headline numbers, and on each position row
      // (tr[data-coin]) its mark, value, P&L and liquidation-distance cells (2026-11-20 parity hooks).
      for (const table of all(view, "table")) if (table.querySelector('tr[data-coin] td[data-live="mark"]')) tagPositions(table, net);
      for (const card of all(view, ".card")) {
        const h = txt(card.querySelector("h2"));
        if (R.sec === "home" && /^Profit and loss since the reset/.test(h)) { const cb = card.querySelector(".chartbox"); if (cb && !cb.getAttribute("data-live")) { cb.setAttribute("data-live", "chart"); L.chartAt = 0; } }
      }
      if (R.sec === "trade" && (!R.tab || R.tab === "positions") && !doc.getElementById("lv-heat") && !notConnected(L.snap && (L.snap.accounts || {})[net])) {
        const kp = view.querySelector(".kpis");
        const sec = mk("section", "card full lv-heat-card", `<h2>Positions heatmap <span class="aside lv-heat-src"></span></h2><div class="lv-heat" id="lv-heat-box" role="img" aria-label="Positions heatmap: size is exposure, colour is open P&L"></div>
          <div class="ht-legend" aria-hidden="true"><span class="num">−5%</span><i class="ht-ramp" style="background:${heatRamp()}"></i><span class="num">+5%</span><span class="ht-keys"><i class="ht-side long">L</i>long <i class="ht-side short">S</i>short</span></div>
          <span class="small muted">Size: what each position is worth. Colour: its open P&L against that value, green up, red down (full colour at 5%). Tap a tile for the coin.</span>`);
        sec.id = "lv-heat";
        if (kp) after(kp, sec); else view.insertBefore(sec, view.firstChild || null);
      }
    }
    if (R.sec === "markets" && (!R.tab || R.tab === "moving") && !doc.getElementById("lv-movers")) {
      const sec = mk("section", "card full lv-movers-card", '<h2>Movers <span class="aside lv-mv-src"></span></h2><div id="lv-movers-box"></div>');
      sec.id = "lv-movers";
      view.insertBefore(sec, view.firstChild || null);
    }
    if (L.snap) apply(L.snap, false);
  }
  function notConnected(a) { return !!(a && a.ok === false && /not connected/i.test(String(a.error || ""))); }
  function tagPositions(table, net) {
    const head = kids(table.querySelector("thead"))[0], body = table.querySelector("tbody");
    if (!head || !body) return;
    const tagged = table.getAttribute("data-lv");
    if (tagged && tagged !== net) return;                // drawn for the other money: app.js redraws it in a moment
    const rows = kids(body).filter((tr) => tr.getAttribute("data-coin"));
    if (!tagged) {
      table.setAttribute("data-lv", net);
      const card = table.closest && table.closest(".card");
      if (card) card.classList.add("lv-wide-card");
      // On a phone the table scrolls sideways: the Live column goes right after the coin, where it is seen without scrolling.
      const at = (tr, node) => (NARROW && NARROW.matches ? tr.insertBefore(node, kids(tr)[1] || null) : tr.appendChild(node));
      at(head, mk("th", "n", '<abbr title="Move from the entry price at the live mid, and the last ticks">Live</abbr>'));
      for (const tr of rows) at(tr, mk("td", "n lv-live", '<span class="lv-pct"></span><span class="lv-sp"></span>'));
    }
    for (const tr of rows) {
      const coin = tr.getAttribute("data-coin"), live = tr.querySelector("td.lv-live");
      const cell = (k) => tr.querySelector(`td[data-live="${k}"]`);
      if (!coin || isSpot(coin) || !live || !/lv-live/.test(live.className || "")) continue;
      L.rows.set(coin, { mark: cell("mark"), value: cell("value"), upnl: cell("upnl"), liq: cell("liq"), live, pct: live.querySelector(".lv-pct"), sp: live.querySelector(".lv-sp") });
    }
  }

  /* -------------------------------------------------------------------------------- one snapshot onto the page */
  // Wave 39-C: the Command HUD oscilloscope moves only on real ticks. A tick is a new mids read (mids_at moved, or any mid changed)
  // for the money being watched (paper watches mainnet); its size is the mean signed % move of the coins that changed.
  function tickTelemetry(s) {
    const T = W.ApexAlertTriage;
    if (!T || typeof T.pushLiveTick !== "function") return;
    const net = netOf(money()) || "mainnet", mids = (s.mids || {})[net] || (s.mids || {}).mainnet;
    if (!mids || typeof mids !== "object") return;
    const at = (s.mids_at || {})[net], prev = L.tickPrev, fresh = !prev || prev.net !== net || (isNum(at) ? at !== prev.at : true);
    let n = 0, sum = 0;
    if (prev && prev.net === net) {
      for (const [c, v] of Object.entries(mids)) {
        const p = prev.mids[c];
        if (isNum(v) && isNum(p) && p > 0 && v !== p) { n++; sum += ((v - p) / p) * 100; }
      }
    }
    L.tickPrev = { net, at, mids: Object.assign({}, mids) };
    if (!prev || prev.net !== net || !fresh || (!isNum(at) && n === 0)) return;
    try { T.pushLiveTick({ priceDeltaPct: n ? sum / n : 0, activeCount: n, atMs: nowMs(), latencyMs: isNum(s.at) ? Math.max(0, nowMs() - s.at) : null }); } catch (e) { /* the scope is decoration: never break the feed */ }
  }
  function onSnap(s) {
    if (!s || s.v !== 1 || !s.ok) return;
    if (isNum(s.seq) && s.seq > L.lastEventId) L.lastEventId = Math.floor(s.seq);
    L.gotAt = nowMs();
    if (L.connState === "connecting" || L.connState === "reconnecting") L.connState = L.mode === "poll" ? "polling" : "live";
    tickTelemetry(s);
    if (L.paused) { L.pending = s; return; }
    L.pending = s;
    if (!L.queued) { L.queued = true; raf(() => { L.queued = false; const p = L.pending; L.pending = null; if (p) apply(p, true); }); }
  }
  function record(s) {
    for (const net of ["testnet", "mainnet"]) {
      const at = (s.mids_at || {})[net];
      if (!isNum(at) || at === L.lastMidsAt[net]) continue;
      L.lastMidsAt[net] = at;
      const ses = L.session[net] = L.session[net] || {};
      for (const [c, v] of Object.entries((s.mids || {})[net] || {})) {
        if (!(c in ses)) ses[c] = v;
        const h = L.hist[net + ":" + c] = L.hist[net + ":" + c] || [];
        h.push(v);
        if (h.length > TICKS) h.shift();
      }
      const a = (s.accounts || {})[net];
      if (a && a.ok && isNum(a.pnl_live)) { const ser = L.series[net]; ser.push([at, a.pnl_live]); if (ser.length > 1200) ser.shift(); }
    }
  }
  function liveDrawdown(el, a) {
    if (!a || !a.ok) return null;
    if (isNum(a.drawdown_live)) return Math.max(0, a.drawdown_live);
    if (!isNum(a.equity) || a.equity <= 0 || !isNum(a.equity_live)) return null;
    if (el && el.__lvPeak === undefined) {
      const m = String(el.textContent || "").match(/([0-9]+(?:\.[0-9]+)?)\s*%/);
      if (m) {
        const dd0 = Number(m[1]) / 100;
        if (isNum(dd0) && dd0 >= 0 && dd0 < 0.9999) el.__lvPeak = a.equity / (1 - dd0);
      }
    }
    if (el && isNum(el.__lvPeak) && el.__lvPeak > 0) {
      const peak = Math.max(el.__lvPeak, a.equity_live);
      el.__lvPeak = peak;
      return Math.max(0, 1 - a.equity_live / peak);
    }
    return null;
  }
  function applyGrandMain(view, s, fresh) {
    const gm = s && s.grand_main && typeof s.grand_main === "object" ? s.grand_main : null;
    if (!view || !gm) return;
    const hide = hidden();
    const rawAt = gm.as_of_utc ? Date.parse(gm.as_of_utc) : NaN;
    const gmAt = isNum(rawAt) ? rawAt : s.at;
    const gmSrc = `Wave 20 Grand Main paper shadow (${gm.execution_mode || "PAPER_SHADOW_ONLY"})${gm.latest_bar_date ? " · bar " + gm.latest_bar_date : ""}`;
    const navVal = isNum(gm.nav_usd) ? gm.nav_usd : (typeof gm.nav_usd === "string" && gm.nav_usd.trim() !== "" && isFinite(Number(gm.nav_usd)) ? Number(gm.nav_usd) : null);
    for (const el of all(view, "[data-live]")) {
      const k = String(el.getAttribute("data-live") || "");
      if (k === "gm_nav" && isNum(navVal)) {
        count(el, navVal, (v) => (hide ? "$••••" : fusd(v, 0)));
        setSrc(el, gmSrc, gmAt);
      } else if (k === "gm_gross" && isNum(gm.gross_leverage)) {
        count(el, gm.gross_leverage, (v) => v.toFixed(2) + "x");
        setSrc(el, gmSrc, gmAt);
      } else if (k === "gm_regime" && typeof gm.regime === "string" && gm.regime.trim()) {
        const nextTxt = gm.regime.trim();
        if (el.textContent !== nextTxt) {
          el.textContent = nextTxt;
          if (fresh && el.__lvSeen) flash(el, 1);
        }
        el.__lvSeen = true;
        setSrc(el, gmSrc, gmAt);
      } else if (k === "gm_tick") {
        const parts = [];
        if (isNum(gm.ledger_entries)) parts.push("Tick #" + Math.round(gm.ledger_entries));
        if (isNum(rawAt)) parts.push(agoS(rawAt));
        else if (typeof gm.status === "string" && gm.status.trim()) parts.push(gm.status.trim());
        const nextTxt = parts.join(" · ");
        if (nextTxt) {
          if (el.textContent !== nextTxt) {
            el.textContent = nextTxt;
            if (fresh && el.__lvSeen) flash(el, 1);
          }
          el.__lvSeen = true;
          setSrc(el, gmSrc, gmAt);
        }
      }
    }
  }
  function emitStream(s) {
    try {
      if (typeof doc.dispatchEvent === "function" && typeof CustomEvent === "function") {
        doc.dispatchEvent(new CustomEvent("apex:stream", {
          detail: { mode: L.mode, at: (s && isNum(s.at)) ? s.at : L.gotAt, grand_main: (s && s.grand_main) || null },
        }));
      }
    } catch (e) { /* minimal DOM / restricted host */ }
  }
  function apply(s, fresh) {
    if (fresh) { record(s); L.snap = s; toasts(s); }
    const m = money(), net = isLicensed() ? null : netOf(m), a = net ? (s.accounts || {})[net] : null, R = page();
    drawTape(s, fresh);
    drawStatus();
    const view = doc.getElementById("view");
    if (view && a && a.ok) {
      const lbl = `${a.venue} account as read ${agoS(a.read_ms)}, open positions restated at the live mid (${agoS((s.mids_at || {})[net])})`;
      const perps = (a.positions || []).filter((p) => !isSpot(p.coin));
      const sum = (side) => perps.filter((p) => p.side === side).reduce((x, p) => x + Math.abs(p.value_live || 0), 0);
      const long = sum("long"), short = sum("short"), hide = hidden();
      const vals = { nav: [a.equity_live, (v) => (hide ? "$••••" : fusd(v))], pnl_reset: [a.pnl_live, (v) => fsusd(v)], pnl_24h: [a.day_live, (v) => fsusd(v)],
        upnl_total: [a.upnl_live, (v) => fsusd(v)], long: [long, fk], short: [short, fk], net: [long - short, fk], gross: [long + short, fk] };
      for (const el of all(view, "[data-live]")) {
        const k = String(el.getAttribute("data-live") || "");
        if (!KPI[k]) continue;
        if (k === "drawdown") {
          const dd = liveDrawdown(el, a);
          if (!isNum(dd)) continue;
          count(el, dd, (v) => upct(v, 1));
          setSrc(el, lbl + "; drawdown restated at the live mid", a.read_ms);
          continue;
        }
        const v = vals[k];
        if (!v || !isNum(v[0])) continue;
        count(el, v[0], v[1]);
        setSrc(el, lbl + (k === "nav" && !hide ? `; equity as read ${fusd(a.equity).replace(/<[^>]+>/g, "")}` : k === "pnl_reset" ? `; since the reset as read ${fusd(a.pnl).replace(/<[^>]+>/g, "")}` : ""), a.read_ms);
      }
      for (const p of a.positions || []) {
        const r = L.rows.get(p.coin);
        if (!r) continue;
        const mid = p.mark_live, h = L.hist[net + ":" + p.coin] || [];
        if (r.mark && isNum(mid)) { const prev = r.mark.__lv; r.mark.__lv = mid; r.mark.innerHTML = fpx(mid); if (fresh && isNum(prev) && prev !== mid) flash(r.mark, mid - prev); setSrc(r.mark, `Hyperliquid ${net} mid via the live stream; the account read ${fpx(p.mark).replace(/<[^>]+>/g, "")}`, (s.mids_at || {})[net]); }
        if (r.upnl) { count(r.upnl, p.upnl_live, (v) => fsusd(v)); setSrc(r.upnl, `Open P&L at the live mid: the account's ${fsusd(p.upnl).replace(/<[^>]+>/g, "")} as read, plus size x the move of the mid since`, (s.mids_at || {})[net]); }
        if (r.value && isNum(p.value_live)) r.value.innerHTML = fk(p.value_live);
        if (r.liq && isNum(p.liq_dist)) r.liq.innerHTML = (p.liq_dist * 100).toFixed(1) + "%";
        if (r.pct) r.pct.innerHTML = fpct(p.pct);
        if (r.sp) r.sp.innerHTML = spark(h, p.side === "long" ? h[h.length - 1] >= h[0] : h[h.length - 1] <= h[0]);
        setSrc(r.live, `% from the entry at the live mid, and the last ${h.length} ticks of the mid`, (s.mids_at || {})[net]);
      }
      if (R.sec === "home") drawChart(view, net, a);
      if (R.sec === "trade") drawHeat(a, net, s);
    } else if (view && R.sec === "trade" && doc.getElementById("lv-heat-box")) {
      // an account that is not connected: the page already says so, so no second card says it again (2026-11-20 QA). A failed read
      // (the testnet's 502s and timeouts) says what failed and that the table is the last good read.
      if (notConnected(a)) { const h = doc.getElementById("lv-heat"); if (h) h.remove(); }
      else doc.getElementById("lv-heat-box").innerHTML = `<div class="muted small">${!net ? "Paper books are marked by their hourly pass: no live marks." : a && a.error ? `The live read failed just now (${esc(a.error)}); the table below is the last good read.` : "The account is not read yet."}</div>`;
    }
    if (view) applyGrandMain(view, s, fresh);
    if (R.sec === "markets") drawMovers(s);
    if (fresh) emitStream(s);
  }
  function drawChart(view, net, a) {
    const cb = view.querySelector('[data-live="chart"]');
    if (!cb || typeof lineChart !== "function" || typeof acc !== "function") return;   // app.js draws the chart; without it nothing is redrawn
    if (nowMs() - L.chartAt < CHART_EVERY_MS) return;
    L.chartAt = nowMs();
    let base = [];
    try { const A = acc(); if (A && A.ok && netOf(A.money) === net) base = A.curve || []; } catch (e) { return; }
    const t0 = base.length ? base[base.length - 1][0] : 0, live = L.series[net].filter((p) => p[0] > t0);
    if (!live.length) return;
    const host = mk("div", "lv-chart");
    host.innerHTML = lineChart(base.concat(live), { zero: true, sign: true, fmt: (v) => fk(v).replace(/<[^>]+>/g, ""), label: "P&L since the reset, with live points" });
    const nb = host.querySelector(".chartbox") || host;
    nb.setAttribute && nb.setAttribute("data-live", "chart");
    setSrc(nb, `${a.venue}: the account's P&L curve, then one point per live tick (${live.length} so far, at the live mid)`, a.read_ms);
    cb.parentNode.insertBefore(nb, cb);
    cb.remove();
  }

  /* -------------------------------------------------------------------------------- heatmap: size is exposure, colour is P&L */
  function worst(row, side) {
    let sum = 0, mx = 0, mn = Infinity;
    for (const r of row) { sum += r.a; mx = Math.max(mx, r.a); mn = Math.min(mn, r.a); }
    return Math.max((side * side * mx) / (sum * sum), (sum * sum) / (side * side * mn));
  }
  function squarify(items, x, y, w, h) {                   // Bruls, Huizing and van Wijk's squarified treemap; items' a sum to w*h
    const out = [];
    let rest = items.slice();
    while (rest.length) {
      const side = Math.min(w, h);
      let row = [rest[0]], i = 1, wv = worst(row, side);
      while (i < rest.length) { const c = row.concat([rest[i]]), cw = worst(c, side); if (cw > wv) break; row = c; wv = cw; i++; }
      const sum = row.reduce((t, r) => t + r.a, 0);
      if (w >= h) { const cw = sum / h; let yy = y; for (const r of row) { const rh = r.a / cw; out.push({ ...r, x, y: yy, w: cw, h: rh }); yy += rh; } x += cw; w -= cw; }
      else { const rh = sum / w; let xx = x; for (const r of row) { const rw = r.a / rh; out.push({ ...r, x: xx, y, w: rw, h: rh }); xx += rw; } y += rh; h -= rh; }
      rest = rest.slice(row.length);
    }
    return out;
  }
  // One diverging scale for every heatmap on the page (2026-11-21; app.js keeps the same one for the position map and the correlations):
  // charcoal at zero, through deep green to acid for a gain and through deep red to coral for a loss. The flat alpha tints it replaced
  // mixed acid and red into the dark card and came out olive and maroon (owner: "the heat map looks bad").
  const HEAT = { up: [[0, [28, 33, 27]], [0.4, [32, 76, 38]], [0.75, [76, 140, 46]], [1, [196, 236, 64]]],
    down: [[0, [28, 33, 27]], [0.4, [82, 28, 36]], [0.75, [150, 38, 52]], [1, [226, 62, 80]]] };
  function heatFill(t) {                                  // t from −1 to 1; full colour at ±1
    t = isNum(t) ? Math.max(-1, Math.min(1, t)) : 0;
    const a = Math.abs(t), st = t >= 0 ? HEAT.up : HEAT.down;
    let i = 1;
    while (i < st.length - 1 && a > st[i][0]) i++;
    const x0 = st[i - 1][0], c0 = st[i - 1][1], x1 = st[i][0], c1 = st[i][1], k = Math.min(1, (a - x0) / (x1 - x0));
    const c = c0.map((v, j) => Math.round(v + (c1[j] - v) * k));
    return { bg: `rgb(${c.join(",")})`, dark: (0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]) / 255 > 0.5 };
  }
  const heatRamp = () => { const s = []; for (let i = 0; i <= 12; i++) s.push(heatFill(i / 6 - 1).bg); return `linear-gradient(90deg, ${s.join(", ")})`; };
  const HEAT_CLAMP = 0.05;                                // the P&L share of a position's value at which a tile is at full colour
  // What a tile can hold at its size, in pixels: a big tile the coin, its side, P&L and % from entry; the smallest only its colour (its
  // figures are in its tooltip, its tap opens the coin).
  const heatTier = (w, h) => (w >= 150 && h >= 96 ? "xl" : w >= 92 && h >= 64 ? "l" : w >= 56 && h >= 42 ? "m" : w >= 34 && h >= 22 ? "s" : "xs");
  function tileInner(p, tier) {
    const side = p.side === "long" ? "long" : "short";
    const mark = tier === "s" || tier === "xs" ? "" : `<i class="ht-side ${side}" title="${side === "long" ? "Long" : "Short"}">${tier === "xl" ? (side === "long" ? "Long" : "Short") : side === "long" ? "L" : "S"}</i>`;
    return `<span class="ht-top">${tier === "xs" ? "" : `<b class="ht-coin">${esc(p.coin)}</b>`}${mark}</span>`
      + (tier === "xl" || tier === "l" ? `<span class="ht-pnl num">${fsusd(p.upnl_live)}</span>` : "")
      + (tier === "xl" || tier === "l" || tier === "m" ? `<span class="ht-pct num">${fpct(p.pct)}${tier === "xl" ? '<span class="ht-from"> from entry</span>' : ""}</span>` : "");
  }
  function drawHeat(a, net, s) {
    const box = doc.getElementById("lv-heat-box");
    if (!box) return;
    const src = doc.querySelector(".lv-heat-src");
    if (src) src.textContent = `${a.venue} · live mid ${agoS((s.mids_at || {})[net])}`;
    const ps = (a.positions || []).filter((p) => isNum(p.value_live) && Math.abs(p.value_live) > 0);
    if (!ps.length) { box.innerHTML = '<div class="muted small">No open positions.</div>'; box.__key = ""; return; }
    const Wd = box.clientWidth || 1000, Hd = box.clientHeight || 320, tot = ps.reduce((t, p) => t + Math.abs(p.value_live), 0);
    const items = ps.map((p) => ({ p, a: (Math.abs(p.value_live) / tot) * Wd * Hd })).sort((x, y) => y.a - x.a);
    const laid = squarify(items, 0, 0, Wd, Hd).map((r) => {
      const p = r.p, rel = isNum(p.upnl_live) && p.value_live ? p.upnl_live / Math.abs(p.value_live) : 0, f = heatFill(rel / HEAT_CLAMP), tier = heatTier(r.w, r.h);
      const t = `${p.coin} ${p.side}: worth ${fk(p.value_live).replace(/<[^>]+>/g, "")}, open P&L ${fsusd(p.upnl_live).replace(/<[^>]+>/g, "")} (${(rel * 100).toFixed(2)}% of its value)`;
      return { coin: p.coin, href: "#/coin/" + encodeURIComponent(p.coin), cls: `lv-tile ${p.side === "long" ? "long" : "short"} ht t-${tier} ${f.dark ? "ink-dark" : "ink-light"}`,
        style: `left:${(r.x / Wd * 100).toFixed(3)}%;top:${(r.y / Hd * 100).toFixed(3)}%;width:${(r.w / Wd * 100).toFixed(3)}%;height:${(r.h / Hd * 100).toFixed(3)}%;background-color:${f.bg}`,
        title: t, srcTxt: t + " · at the live mid", inner: tileInner(p, tier) };
    });
    // The same coins in the same order: each tile is moved and recoloured in place, so its colour eases to the new P&L and a hovered or
    // focused tile stays so through a tick. Otherwise the map is drawn again.
    const key = laid.map((x) => x.coin).join("|"), tiles = kids(box);
    if (box.__key !== key || tiles.length !== laid.length) {
      box.innerHTML = laid.map((x) => `<a class="${x.cls}" href="${x.href}" style="${x.style}" title="${esc(x.title)}" data-lv-src="${esc(x.srcTxt)}">${x.inner}</a>`).join("");
      box.__key = key;
      return;
    }
    laid.forEach((x, i) => {
      const el = tiles[i];
      el.setAttribute("class", x.cls); el.setAttribute("style", x.style); el.setAttribute("title", x.title); el.setAttribute("data-lv-src", x.srcTxt);
      if (el.__inner !== x.inner) { el.innerHTML = x.inner; el.__inner = x.inner; }
    });
  }

  /* -------------------------------------------------------------------------------- market movers */
  function chip(c, ch, pxv, title) { return `<a class="lv-chip" href="${esc(coinHref(c))}"${isLicensed() ? ` data-term-coin="${esc(c)}"` : ""} data-lv-src="${esc(title)}"><b>${esc(c)}</b><span class="num">${fpx(pxv)}</span>${fpct(ch)}</a>`; }
  function drawMovers(s) {
    const box = doc.getElementById("lv-movers-box");
    if (!box) return;
    const mids = (s.mids || {}).mainnet || {}, ses = L.session.mainnet || {};
    const sess = Object.keys(mids).filter((c) => ses[c]).map((c) => ({ c, ch: mids[c] / ses[c] - 1, px: mids[c] })).filter((x) => x.ch !== 0)
      .sort((x, y) => Math.abs(y.ch) - Math.abs(x.ch)).slice(0, 8);
    const mv = s.movers24 || {}, at = (s.ctx_at || {}).mainnet;
    const src = doc.querySelector(".lv-mv-src");
    if (src) src.textContent = `Hyperliquid mainnet · mids ${agoS((s.mids_at || {}).mainnet)} · 24 h ${agoS(at)}`;
    // on a day the whole market falls, the top of the list is the coins that fell least: "up" over a column of red read as an error
    // (2026-11-20 QA, every one of the six below −1%)
    const upL = (mv.up || []).length && (mv.up || []).every((x) => x.ch < 0) ? "24 h, fell least (nothing is up)" : "24 h, up";
    const dnL = (mv.down || []).length && (mv.down || []).every((x) => x.ch > 0) ? "24 h, rose least (nothing is down)" : "24 h, down";
    box.innerHTML = `<div class="lv-mv"><span class="lbl">Since you opened this page</span><div class="lv-chips">${sess.length ? sess.map((x) => chip(x.c, x.ch, x.px, `${x.c}: mainnet mid now against the first one this page saw`)).join("") : '<span class="muted small">Collecting ticks: moves show from the second price read.</span>'}</div></div>
      <div class="lv-mv"><span class="lbl">${upL} · whole market${mv.of ? ` (${mv.of} coins over $1M a day)` : ""}</span><div class="lv-chips">${(mv.up || []).map((x) => chip(x.coin, x.ch, x.px, `${x.coin}: mark against prevDayPx (metaAndAssetCtxs), day volume ${fk(x.vol).replace(/<[^>]+>/g, "")}`)).join("") || '<span class="muted small">24 h context not read yet.</span>'}</div></div>
      <div class="lv-mv"><span class="lbl">${dnL}</span><div class="lv-chips">${(mv.down || []).map((x) => chip(x.coin, x.ch, x.px, `${x.coin}: mark against prevDayPx (metaAndAssetCtxs), day volume ${fk(x.vol).replace(/<[^>]+>/g, "")}`)).join("")}</div></div>`;
  }

  /* -------------------------------------------------------------------------------- toasts: new fills, tripped limits, alerts */
  // Toasts of one kind fold into one (2026-11-21: three "Status check" toasts stacked over Markets on the PC): the newest message, a count,
  // and its time to go starts again. app.js's toast() folds the same way; this copy keeps live.js free of app.js. At most three kinds show.
  function toast(title, msg, bad) {
    const host = doc.getElementById("toasts");
    if (!host) return;
    if (typeof W.apexToast === "function") return W.apexToast(title, msg, bad);
    let el = kids(host).find((t) => t.getAttribute && t.getAttribute("data-key") === title && !/\bout\b/.test(t.className || ""));
    const n = el ? Number(el.getAttribute("data-n") || 1) + 1 : 1;
    if (!el) { el = mk("div", "toast lv-toast" + (bad ? " bad" : "")); el.setAttribute("data-key", title); el.setAttribute("role", "status"); host.appendChild(el); }
    else if (bad) el.className = "toast lv-toast bad";
    el.setAttribute("data-n", String(n));
    el.innerHTML = `<b>${esc(title)}${n > 1 ? ` <span class="t-n">×${n}</span>` : ""}</b><span class="t-msg">${esc(msg || "")}</span>`;
    const gone = () => { el.className += " out"; setTimeout(() => el.remove(), REDUCED ? 0 : 220); };
    clearTimeout(el.__t);
    el.__t = setTimeout(gone, bad ? 9000 : 6000);
    el.onclick = () => { clearTimeout(el.__t); gone(); };
    const live = kids(host).filter((t) => !/\bout\b/.test(t.className || ""));
    if (live.length > 3) live.slice(0, live.length - 3).forEach((t) => t.remove());
  }
  function toasts(s) {
    const first = L.seenFills === null;
    if (first) { L.seenFills = new Set(); L.seenAlerts = new Set(); }
    if (L.seenFills.size > 5000) L.seenFills = new Set(Array.from(L.seenFills).slice(-1000));
    const net = netOf(money()), fresh = [];
    for (const n of ["testnet", "mainnet"]) for (const f of (((s.accounts || {})[n] || {}).fills) || []) {
      if (L.seenFills.has(f.id)) continue;
      L.seenFills.add(f.id);
      if (!first && n === net) fresh.push(f);
    }
    // The licensed edition: every fill and alert is still marked seen (so nothing replays when the owner switches back), and none
    // is toasted: no internal fill, tripped limit or desk alert ever shows in APEX TERMINAL.
    const edition = isLicensed() ? "terminal" : "prime";
    if (edition === "terminal") {
      for (const al of s.alerts || []) if (al && al.id !== undefined) L.seenAlerts.add(al.id);
      return;
    }
    fresh.slice(0, 3).forEach((f) => toast(`Fill · Hyperliquid ${net}`, `${f.side === "buy" ? "Bought" : "Sold"} ${isNum(f.qty) ? f.qty.toLocaleString("en-US", { maximumFractionDigits: 6 }) : "?"} ${f.coin} at ${fpx(f.px)}${isNum(f.usd) ? " (" + fk(f.usd) + ")" : ""}${isNum(f.pnl) ? ", realised " + fsusd(f.pnl, 2).replace(/<[^>]+>/g, "") : ""}`));
    if (fresh.length > 3) toast("More fills", `and ${fresh.length - 3} more on Trade`);
    // Wave 39-C anti-spam gate (alert_triage.js): a testnet-scoped flag never toasts while Live or Paper is watched, and a stale or
    // simulated alert never toasts at all. Without the triage module (older shell, unit tests) every new alert is a candidate, as before.
    const T = W.ApexAlertTriage, gate = T && typeof T.shouldToastAlert === "function" ? T : null;
    let n = 0;
    for (const al of s.alerts || []) {
      if (!al || L.seenAlerts.has(al.id)) continue;
      let ok = true;
      if (gate) { try { ok = gate.shouldToastAlert(al, money(), L.seenAlerts, edition) === true; } catch (e) { ok = true; } }
      L.seenAlerts.add(al.id);
      if (first || !ok || n++ >= 3) continue;
      toast({ limit: "Limit tripped", health: "Status check", loop: "Loop stopped", notice: "Notice" }[al.kind] || "Alert", al.text, al.level === "bad");
    }
  }

  /* -------------------------------------------------------------------------------- transport: the stream, else a poll */
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  function parseEventBlock(block) {
    let ev = "message", data = "", id = null, retry = null, comment = false;
    for (const line of String(block || "").split("\n")) {
      if (line.startsWith(":")) { comment = true; continue; }
      const i = line.indexOf(":"), k = i < 0 ? line : line.slice(0, i), v = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
      if (k === "event") ev = v;
      else if (k === "data") data += (data ? "\n" : "") + v;
      else if (k === "id" && /^[0-9]{1,12}$/.test(v.trim())) id = Number(v.trim());
      else if (k === "retry" && /^[0-9]{1,7}$/.test(v.trim())) retry = Math.max(500, Math.min(60000, Number(v.trim())));
    }
    return { ev, data, id, retry, comment };
  }
  function emitDelta(topic, env) {
    try {
      if (typeof doc.dispatchEvent === "function" && typeof CustomEvent === "function") {
        doc.dispatchEvent(new CustomEvent("apex:stream-delta", {
          detail: { topic, seq: env.seq || L.lastEventId, at: env.at || nowMs(), changed: !!env.changed, delta: env.delta || {}, payload: env.payload || {} },
        }));
      }
    } catch (e) { /* minimal DOM / restricted host */ }
  }
  function onBlock(block) {
    const parsed = parseEventBlock(block);
    if (parsed.comment) L.beatAt = nowMs();
    if (isNum(parsed.retry)) L.serverRetryMs = parsed.retry;
    if (isNum(parsed.id) && parsed.id > L.lastEventId) L.lastEventId = parsed.id;
    if (!parsed.data) return;
    if (parsed.ev === "tick") {
      try { onSnap(JSON.parse(parsed.data)); } catch (e) { /* a torn frame: the next one replaces it */ }
      return;
    }
    if (parsed.ev === "replay_gap") {
      L.replayGapCount += 1;
      try {
        const info = JSON.parse(parsed.data);
        if (typeof doc.dispatchEvent === "function" && typeof CustomEvent === "function") {
          doc.dispatchEvent(new CustomEvent("apex:stream-gap", { detail: info }));
        }
      } catch (e) { /* ignore */ }
      return;
    }
    if (TOPIC_SET.has(parsed.ev)) {
      try {
        const env = JSON.parse(parsed.data);
        if (env && typeof env === "object") {
          if (isNum(env.seq) && env.seq > L.lastEventId) L.lastEventId = Math.floor(env.seq);
          L.topics[parsed.ev] = env;
          L.beatAt = nowMs();
          L.gotAt = nowMs();
          emitDelta(parsed.ev, env);
        }
      } catch (e) { /* torn topic frame */ }
    }
  }
  function isInvestorPreview() {      // W63 E2: the owner's page the server marked as the preview (meta apex-preview), or the in-app toggle
    try {
      const m = typeof document !== "undefined" && document.querySelector ? document.querySelector('meta[name="apex-preview"]') : null;
      const r = typeof document !== "undefined" && document.querySelector ? document.querySelector('meta[name="apex-role"]') : null;
      if (m && r && r.getAttribute("content") === "owner" && m.getAttribute("content") === "investor") return true;
      return typeof sessionStorage !== "undefined" && sessionStorage && sessionStorage.getItem("apexPreview") === "investor";
    }
    catch (e) { return false; }
  }
  // Wave 42-F: in the licensed APEX TERMINAL edition the stream is read through the server's own licensed projection (server.py
  // for_licensed, Wave 42-A): ?edition=terminal on the URL and the X-APEX-Edition header, for an owner, team or licensed link alike.
  function streamUrl(extra) {
    const qs = [extra || "", isInvestorPreview() && !extra ? "view_as=viewer" : "", isLicensed() ? "edition=terminal" : ""].filter(Boolean);
    return STREAM + (qs.length ? "?" + qs.join("&") : "");
  }
  function streamHeaders(base) {
    const h = Object.assign({ "X-APEX-Token": TOKEN }, base || {});
    if (isInvestorPreview()) h["X-APEX-View-As"] = "viewer";
    if (isLicensed()) h["X-APEX-Edition"] = "terminal";
    if (base && base.Accept === "text/event-stream" && isNum(L.lastEventId) && L.lastEventId > 0) {
      h["Last-Event-ID"] = String(Math.floor(L.lastEventId));
    }
    return h;
  }
  // The edition changed (app.js): end the stream now so the loop reopens it under the new edition at once. Entering the licensed
  // edition also forgets the last frame, so nothing read under the full edition is drawn there.
  function reconnect() {
    if (isLicensed()) { L.snap = null; L.pending = null; L.tapeKey = ""; }
    L.lastEventId = 0;
    L.topics = {};
    L.fails = 0;
    L.reconnectAttempt = 0;
    L.nextRetryMs = 0;
    L.connState = "connecting";
    if (L.ctl) { try { L.ctl.abort(); } catch (e) { } }
  }
  async function streamOnce() {
    const ctl = typeof AbortController === "function" ? new AbortController() : null;
    L.ctl = ctl;
    L.streamEdition = isLicensed() ? "terminal" : "full";
    const hdrs = streamHeaders({ Accept: "text/event-stream" });
    const r = await fetch(streamUrl(), { headers: hdrs, cache: "no-store", signal: ctl ? ctl.signal : undefined });
    if (!r.ok || !r.body || typeof r.body.getReader !== "function") throw new Error("HTTP " + r.status);
    L.mode = "stream"; L.connState = "live"; L.fails = 0; L.reconnectAttempt = 0; L.nextRetryMs = 0; L.beatAt = nowMs();
    drawStatus();
    const rd = r.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await rd.read();
      if (done) return;
      buf += dec.decode(value, { stream: true }).replace(/\r\n/g, "\n");
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) { onBlock(buf.slice(0, i)); buf = buf.slice(i + 2); }
    }
  }
  async function pollOnce() {
    const r = await fetch(streamUrl("once=1"), { headers: streamHeaders(), cache: "no-store" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    L.beatAt = nowMs();
    onSnap(await r.json());
  }
  async function run() {
    let pollUntil = 0;
    for (;;) {
      if (doc.hidden) { await sleep(1500); continue; }
      if (nowMs() < pollUntil) {                         // stream failed twice: poll every 5 s, then retry SSE with Last-Event-ID
        L.mode = "poll";
        L.connState = "polling";
        try { await pollOnce(); } catch (e) { /* the dot turns amber, then red */ }
        drawStatus();
        await sleep(POLL_MS);
        continue;
      }
      let aborted = false;
      try { await streamOnce(); } catch (e) {
        if (e && e.name === "AbortError") aborted = true;
        else { L.fails++; L.reconnectAttempt++; }
      }
      if (aborted) { await sleep(150); continue; }
      if (L.fails >= 2) {
        L.nextRetryMs = nextBackoffMs(L.reconnectAttempt);
        pollUntil = nowMs() + Math.min(60000, Math.max(15000, L.nextRetryMs * 2));
        L.fails = 0;
        L.connState = "polling";
        drawStatus();
      } else if (L.fails > 0) {
        L.nextRetryMs = nextBackoffMs(L.reconnectAttempt);
        L.connState = "reconnecting";
        drawStatus();
        await sleep(L.nextRetryMs);
      } else {
        L.nextRetryMs = 0;
        await sleep(250);                                // a stream the server ended after STREAM_MAX_S: reconnect at once with Last-Event-ID
      }
    }
  }

  /* -------------------------------------------------------------------------------- interaction: source on hover or tap, space pauses */
  function showTip(el, x, y) {
    if (!tipEl) return;
    const at = Number(el.getAttribute("data-lv-at"));
    tipEl.textContent = el.getAttribute("data-lv-src") + (at ? ` · ${utc(at)}, ${agoS(at)}` : "");
    tipEl.style.left = Math.max(8, Math.min((W.innerWidth || 1000) - 300, x + 12)) + "px";
    tipEl.style.top = (y + 16) + "px";
    tipEl.hidden = false;
  }
  const hideTip = () => { if (tipEl) tipEl.hidden = true; };
  function bind() {
    doc.addEventListener("mouseover", (e) => { const el = e.target && e.target.closest && e.target.closest("[data-lv-src]"); if (el) showTip(el, e.clientX, e.clientY); else hideTip(); });
    doc.addEventListener("pointerup", (e) => {
      if (e.pointerType !== "touch") return;
      const el = e.target && e.target.closest && e.target.closest("[data-lv-src]");
      if (!el) { hideTip(); return; }
      showTip(el, e.clientX, e.clientY);
      clearTimeout(L.tipT); L.tipT = setTimeout(hideTip, 3500);
    });
    doc.addEventListener("keydown", (e) => {
      if (e.key !== " " && e.code !== "Space") return;
      const t = e.target || {}, tag = String(t.tagName || "").toUpperCase();
      if (e.ctrlKey || e.metaKey || e.altKey || t.isContentEditable || /^(INPUT|TEXTAREA|SELECT|BUTTON|A|SUMMARY)$/.test(tag) || (t.closest && t.closest("dialog[open]"))) return;
      e.preventDefault();
      setPaused(!L.paused);
    });
    doc.addEventListener("visibilitychange", () => { if (doc.hidden && L.ctl) { try { L.ctl.abort(); } catch (e) { } } });
    doc.addEventListener("click", (e) => { const m = e.target && e.target.closest && e.target.closest("[data-money]"); if (m) setTimeout(() => { L.tapeKey = ""; decorate(); }, 0); });
    W.addEventListener && W.addEventListener("hashchange", () => setTimeout(decorate, 0));
    // app.js sends apex:render after every draw (synchronously, before it is painted): the live parts go back on then. A page whose
    // app.js does not send it is watched with a MutationObserver instead, dropped once the event is seen.
    const view = doc.getElementById("view");
    let mo = null;
    if (view && typeof MutationObserver === "function") { mo = new MutationObserver(() => decorate()); mo.observe(view, { childList: true }); }
    doc.addEventListener("apex:render", () => { if (mo) { mo.disconnect(); mo = null; } decorate(); });
    setInterval(drawStatus, 1000);
  }
  function setPaused(p) {
    L.paused = p;
    if (bar) bar.className = "lv-bar" + (p ? " paused" : "");
    if (!p && L.pending) { const s = L.pending; L.pending = null; apply(s, true); }
    drawStatus();
  }

  buildBar();
  bind();
  decorate();
  run();
  W.ApexLive = { decorate, pause: setPaused, state: L, onBlock, parseEventBlock, nextBackoffMs, streamHeaders, streamUrl, TOPICS, squarify, heatFill, reconnect };   // for app.js (a redraw hook) and the tests
})();
