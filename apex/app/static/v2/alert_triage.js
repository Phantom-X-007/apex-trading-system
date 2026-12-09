/* APEX Frontier Command OS: Kinetic Command HUD + Alert Triage (window.ApexAlertTriage), Wave 39-B, v26.10.2.

   Splits every alert into three buckets so stale feeds and stress fixtures stop looking like outages:
     actionable_live     real, fresh alerts (counted by relevance to the money view being watched)
     stale_feeds         aged snapshots, shown as one quiet "N STALE · Refresh" chip
     simulated_fixtures  quarantined offline stress tests, never toasted, never counted as live

   Consumes overview.alert_triage (Wave 39-A) and falls back to the stream's own alert list when an
   older snapshot has no triage block. Never shows NaN, undefined or a blank count.

   Invariants:
     - CSP 'self': no remote hosts, no inline scripts, no inline DOM event handlers, no dynamic code.
     - esc() on every interpolated string; route jumps pass the #/ allowlist.
     - The only control this module renders is the owner "Refresh Live Feeds" status check
       (health.refresh, a SAFE read-only action). It is never rendered for a viewer or in the
       licensed APEX TERMINAL edition, which also hides internal desk alerts behind its IP firewall.
     - The oscilloscope moves only on real ticks; with none it settles to a flat baseline. It draws one
       static frame under prefers-reduced-motion and pauses while the page is hidden.
     - Wave 40-E: once the energy decays the scope draws one resting frame and stops its animation loop
       (zero idle GPU/CPU) until the next real tick; its stroke colour is read once and refreshed only when
       the theme or edition changes; its backing store follows the canvas's real CSS box (never squashed).
       The licensed edition's drawer never says how many internal alerts exist. */
(function (root) {
  "use strict";

  const VERSION = "26.10.2";
  const SAFE_HASH_ROUTE_RE = /^#\/[a-z0-9/_-]*$/i;
  const SAFE_ID_RE = /^[A-Za-z0-9:_.-]{1,96}$/;
  const SEEN_KEY = "apex.fos.seenAlerts.v1";
  const SEEN_MAX = 400;
  const SCOPES = Object.freeze(["live", "testnet", "paper", "system", "market"]);
  const SEV_RANK = Object.freeze({ crit: 3, warn: 2, info: 1 });
  const TABS = Object.freeze(["live", "stale", "sim"]);
  const EDITION_LABELS = Object.freeze({ prime: "APEX PRIME", intafaced: "APEX INTAFACED", terminal: "APEX TERMINAL" });
  const SCOPE_ROUTES = Object.freeze({ live: "#/risk/limits", testnet: "#/trade/testnet", paper: "#/trade/models", system: "#/system/status", market: "#/markets/moving" });

  const memSeen = new Set();
  const SCOPE = { samples: [], cap: 120, ticks: [], energy: 0, controllers: [] };
  const SCOPE_IDLE_ENERGY = 0.02;            // below this the loop draws one resting frame and sleeps until the next tick
  const SCOPE_REGISTRY = typeof WeakMap === "function" ? new WeakMap() : null;

  /* ------------------------------------------------------------------ pure helpers */
  function esc(val) {
    if (val === null || val === undefined) return "";
    return String(val).replace(/[&<>"'`]/g, function (ch) {
      if (ch === "&") return "&amp;";
      if (ch === "<") return "&lt;";
      if (ch === ">") return "&gt;";
      if (ch === '"') return "&quot;";
      if (ch === "'") return "&#39;";
      return "&#96;";
    });
  }

  function isObj(v) {
    return !!v && typeof v === "object" && !Array.isArray(v);
  }

  function arr(v) {
    return Array.isArray(v) ? v : [];
  }

  function num(v) {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }

  function firstNum() {
    for (let i = 0; i < arguments.length; i++) {
      const n = num(arguments[i]);
      if (n !== null) return n;
    }
    return null;
  }

  function count(v) {
    const n = num(v);
    return n !== null && n >= 0 ? Math.floor(n) : null;
  }

  function clamp(n, lo, hi) {
    return Math.min(hi, Math.max(lo, n));
  }

  function cleanText(v, max) {
    const s = String(v === null || v === undefined ? "" : v).replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim();
    return s.length > max ? s.slice(0, max - 1) + "…" : s;
  }

  function safeRoute(raw, fallback) {
    const s = String(raw === null || raw === undefined ? "" : raw).trim();
    if (SAFE_HASH_ROUTE_RE.test(s)) return s;
    return fallback && SAFE_HASH_ROUTE_RE.test(fallback) ? fallback : "#/home";
  }

  function hashId(str) {
    let h = 5381;
    const s = String(str);
    for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) >>> 0;
    return ("00000000" + h.toString(16)).slice(-8);
  }

  function nowMs() {
    return Date.now();
  }

  function normMoney(mode) {
    const m = String(mode === null || mode === undefined ? "" : mode).trim().toLowerCase();
    if (m === "testnet") return "testnet";
    if (m === "paper") return "paper";
    return "live";
  }

  function normEdition(ed) {
    const id = isObj(ed) ? String(ed.id || "") : String(ed === null || ed === undefined ? "" : ed);
    const s = id.trim().toLowerCase();
    return Object.prototype.hasOwnProperty.call(EDITION_LABELS, s) ? s : "prime";
  }

  function fmtAge(sec) {
    const n = num(sec);
    if (n === null || n < 0) return "age unknown";
    if (n < 60) return Math.round(n) + "s ago";
    if (n < 3600) return Math.round(n / 60) + "m ago";
    if (n < 86400) return (n / 3600).toFixed(1) + "h ago";
    return (n / 86400).toFixed(1) + "d ago";
  }

  function fmtDur(sec) {
    const n = num(sec);
    if (n === null || n < 0) return "–";
    if (n < 60) return Math.round(n) + "s";
    if (n < 3600) return Math.round(n / 60) + "m";
    if (n < 86400) return (n / 3600).toFixed(1) + "h";
    return (n / 86400).toFixed(1) + "d";
  }

  function pad2(n) {
    return (n < 10 ? "0" : "") + n;
  }

  /* ------------------------------------------------------------------ alert normalisation */
  function normSeverity(raw) {
    const s = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    if (s === "bad" || s === "crit" || s === "critical" || s === "error" || s === "high" || s === "danger") return "crit";
    if (s === "warn" || s === "warning" || s === "medium" || s === "amber") return "warn";
    return "info";
  }

  function inferScope(raw) {
    const s = String(raw.scope || "").trim().toLowerCase();
    if (SCOPES.indexOf(s) >= 0) return s;
    if (s === "mainnet" || s === "live_money") return "live";
    const hay = [raw.runner, raw.account, raw.net, raw.text, raw.message, raw.title].map(function (v) { return String(v === null || v === undefined ? "" : v); }).join(" ");
    if (/testnet/i.test(hay)) return "testnet";
    if (/mainnet/i.test(hay)) return "live";
    if (/\bpaper\b/i.test(hay)) return "paper";
    const kind = String(raw.kind || "").toLowerCase();
    if (kind === "market" || kind === "price" || kind === "funding") return "market";
    return "system";
  }

  function isSimulated(raw, text) {
    if (raw.simulated === true || raw.fixture === true || raw.is_fixture === true) return true;
    const s = String(raw.scope || raw.origin || raw.data_origin || "").toLowerCase();
    if (s === "simulated" || s === "fixture" || s === "stress_fixture") return true;
    /* Text markers are the uppercase SIMULATED tag or "stress fixture": a genuine alert that merely
       mentions a simulation in lower case is never quarantined. */
    return /\bSIMULATED\b/.test(text) || /\bstress[ -]?(?:test )?fixture\b/i.test(text);
  }

  /* Wave 39-A triage rows carry a short `label` ("OEV · xyz:RELIANCE") and a `summary` ("+81.5 bp · dispersion_crit").
     An explicit text/message/title still wins; otherwise both halves are kept as "label — summary" so a row shows its full
     context, never just the short label. A summary that already contains its label is shown alone. */
  function alertText(raw) {
    const direct = cleanText(raw.text || raw.message || raw.title || "", 240);
    if (direct) return direct;
    const label = cleanText(raw.label || "", 240);
    const summary = cleanText(raw.summary || "", 240);
    if (label && summary) {
      if (label.toLowerCase() === summary.toLowerCase() || summary.toLowerCase().indexOf(label.toLowerCase()) >= 0) return summary;
      return cleanText(label + " — " + summary, 240);
    }
    return cleanText(label || summary || raw.detail || raw.feed || raw.name || "", 240);
  }

  function normalizeAlert(raw, bucket) {
    if (!isObj(raw)) return null;
    const text = alertText(raw);
    const kind = cleanText(raw.kind || raw.type || "", 24).toLowerCase();
    const rawId = cleanText(raw.id || raw.alert_id || raw.key || "", 96);
    const id = SAFE_ID_RE.test(rawId) ? rawId : "fos:" + hashId(kind + "|" + (rawId || text));
    const age = firstNum(raw.age_s, raw.age_sec, num(raw.age_ms) !== null ? num(raw.age_ms) / 1000 : null);
    const ttl = firstNum(raw.ttl_s, raw.ttl_sec, raw.max_age_s);
    const scope = inferScope(raw);
    const simulated = bucket === "sim" || isSimulated(raw, text);
    const stale = bucket === "stale" || raw.stale === true || (age !== null && ttl !== null && ttl > 0 && age > ttl);
    return {
      id: id,
      kind: kind || "alert",
      severity: normSeverity(raw.severity || raw.level),
      scope: scope,
      text: text || "Unlabelled alert",
      age_s: age,
      ttl_s: ttl,
      route: safeRoute(raw.route || raw.href, SCOPE_ROUTES[scope]),
      stale: !!stale,
      simulated: !!simulated,
      source: cleanText(raw.source || raw.feed_source || "", 96),
      runner: cleanText(raw.runner || "", 64),
    };
  }

  function isRelevant(alert, moneyMode) {
    const mode = normMoney(moneyMode);
    if (alert.scope === "testnet") return mode === "testnet";
    if (alert.scope === "paper") return mode === "paper";
    return true;
  }

  /* Most severe first, then alerts for the money view being watched, then freshest first. */
  function bySeverity(moneyMode) {
    return function (a, b) {
      const d = (SEV_RANK[b.severity] || 0) - (SEV_RANK[a.severity] || 0);
      if (d !== 0) return d;
      const r = (isRelevant(b, moneyMode) ? 1 : 0) - (isRelevant(a, moneyMode) ? 1 : 0);
      if (r !== 0) return r;
      if (a.age_s === null && b.age_s === null) return 0;
      if (a.age_s === null) return 1;
      if (b.age_s === null) return -1;
      return a.age_s - b.age_s;
    };
  }

  function dedupe(list) {
    const seen = {};
    return list.filter(function (a) {
      if (!a || seen[a.id]) return false;
      seen[a.id] = true;
      return true;
    });
  }

  /* ------------------------------------------------------------------ triage builder */
  function buildTriageFromPayload(overview, streamSnap, moneyMode) {
    const ov = isObj(overview) ? overview : {};
    const snap = isObj(streamSnap) ? streamSnap : {};
    const mode = normMoney(moneyMode);
    const at = isObj(ov.alert_triage) ? ov.alert_triage : isObj(snap.alert_triage) ? snap.alert_triage : null;
    let live = [];
    let stale = [];
    let sim = [];
    let declared = { live: null, stale: null, sim: null };
    let source;

    function route(a) {
      if (!a) return;
      if (a.simulated) sim.push(a);
      else if (a.stale) stale.push(a);
      else live.push(a);
    }

    if (at) {
      source = "overview.alert_triage";
      arr(at.actionable_live).forEach(function (r) { route(normalizeAlert(r, null)); });
      arr(at.stale_feeds).forEach(function (r) { route(normalizeAlert(r, "stale")); });
      arr(at.simulated_fixtures).forEach(function (r) { route(normalizeAlert(r, "sim")); });
      const c = isObj(at.counts) ? at.counts : {};
      declared = {
        live: count(at.actionable_live_count !== undefined ? at.actionable_live_count : c.actionable_live),
        stale: count(at.stale_feed_count !== undefined ? at.stale_feed_count : c.stale_feeds),
        sim: count(at.simulated_fixture_count !== undefined ? at.simulated_fixture_count : c.simulated_fixtures),
      };
    } else {
      source = "stream.alerts fallback";
      arr(snap.alerts).concat(arr(ov.alerts)).forEach(function (r) { route(normalizeAlert(r, null)); });
      arr(ov.stale_feeds).concat(arr(snap.stale_feeds)).forEach(function (r) { route(normalizeAlert(r, "stale")); });
      arr(ov.simulated_fixtures).forEach(function (r) { route(normalizeAlert(r, "sim")); });
    }

    live = dedupe(live).sort(bySeverity(mode));
    stale = dedupe(stale).sort(function (a, b) { return (b.age_s || 0) - (a.age_s || 0); });
    sim = dedupe(sim);

    const relevant = live.filter(function (a) { return isRelevant(a, mode); });
    const hiddenUnknown = declared.live !== null ? Math.max(0, declared.live - live.length) : 0;
    const relevantCount = relevant.length + hiddenUnknown;
    const staleCount = Math.max(stale.length, declared.stale || 0);
    const simCount = Math.max(sim.length, declared.sim || 0);
    const anyCrit = relevant.some(function (a) { return a.severity === "crit"; });
    return {
      schema: "apex.alert_triage.ui.v1",
      version: VERSION,
      source: source,
      money_mode: mode,
      actionable_live: live,
      stale_feeds: stale,
      simulated_fixtures: sim,
      relevant_live: relevant,
      actionable_live_count: Math.max(live.length, declared.live || 0),
      relevant_live_count: relevantCount,
      other_view_live_count: live.length - relevant.length,
      stale_feed_count: staleCount,
      simulated_fixture_count: simCount,
      tone: relevantCount === 0 ? "clean" : anyCrit ? "crit" : "warn",
    };
  }

  /* The licensed edition sees market alerts only; internal desk, runner and system alerts stay inside. */
  function viewForEdition(triage, editionId) {
    const t = isObj(triage) ? triage : buildTriageFromPayload(null, null, "live");
    if (normEdition(editionId) !== "terminal") return t;
    const pub = function (a) { return a && a.scope === "market"; };
    const live = arr(t.actionable_live).filter(pub);
    const relevant = arr(t.relevant_live).filter(pub);
    const stale = arr(t.stale_feeds).filter(pub);
    const hidden = arr(t.actionable_live).length - live.length + (arr(t.stale_feeds).length - stale.length);
    return Object.assign({}, t, {
      actionable_live: live,
      relevant_live: relevant,
      stale_feeds: stale,
      simulated_fixtures: [],
      actionable_live_count: live.length,
      relevant_live_count: relevant.length,
      other_view_live_count: 0,
      stale_feed_count: stale.length,
      simulated_fixture_count: 0,
      firewall_hidden_count: hidden + arr(t.simulated_fixtures).length,
      tone: relevant.length === 0 ? "clean" : relevant.some(function (a) { return a.severity === "crit"; }) ? "crit" : "warn",
    });
  }

  /* ------------------------------------------------------------------ command HUD bar */
  function clockParts(ms) {
    const d = new Date(Number.isFinite(ms) ? ms : nowMs());
    return {
      utc: pad2(d.getUTCHours()) + ":" + pad2(d.getUTCMinutes()) + ":" + pad2(d.getUTCSeconds()) + " UTC",
      local: "Local " + pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds()),
      iso: d.toISOString(),
    };
  }

  function connState(conn) {
    const c = String(conn === null || conn === undefined ? "" : conn).trim().toLowerCase();
    if (c === "live" || c === "stream") return { cls: "", label: "LIVE STREAM" };
    if (c === "poll" || c === "polling") return { cls: " is-warn", label: "POLLING" };
    // Wave 55: no stream frame yet is a calm standby, not an alarm; a stream that was live and dropped still says RECONNECTING.
    if (c === "connecting") return { cls: " is-idle", label: "LIVE STREAM · STANDBY" };
    if (c === "reconnecting") return { cls: " is-warn", label: "RECONNECTING" };
    return { cls: " is-off", label: "OFFLINE" };
  }

  function renderCommandHudBarHtml(triage, editionObj, opts) {
    const o = isObj(opts) ? opts : {};
    const ed = normEdition(editionObj);
    const name = isObj(editionObj) && editionObj.name ? cleanText(editionObj.name, 32) : EDITION_LABELS[ed];
    const t = viewForEdition(triage, ed);
    const rel = count(t.relevant_live_count) || 0;
    const stale = count(t.stale_feed_count) || 0;
    const sim = count(t.simulated_fixture_count) || 0;
    const conn = connState(o.connection === undefined ? "live" : o.connection);
    const clk = clockParts(num(o.nowMs) !== null ? num(o.nowMs) : nowMs());
    const rate = count(o.tickRate);
    const livePill = rel === 0
      ? '<button type="button" class="fos-hud-pill is-clean" data-fos-open-alerts="1" data-fos-alert-tab="live" data-fos-pill="live"><span class="fos-dot" aria-hidden="true"></span>0 LIVE ALERTS</button>'
      : '<button type="button" class="fos-hud-pill is-' + (t.tone === "crit" ? "crit" : "warn") + '" data-fos-open-alerts="1" data-fos-alert-tab="live" data-fos-pill="live"><span class="fos-dot" aria-hidden="true"></span>' + esc(String(rel)) + " LIVE</button>";
    const stalePill = stale > 0
      ? '<button type="button" class="fos-hud-pill is-stale" data-fos-open-alerts="1" data-fos-alert-tab="stale" data-fos-pill="stale">' + esc(String(stale)) + " STALE · Refresh</button>"
      : "";
    const simPill = sim > 0
      ? '<button type="button" class="fos-hud-pill is-sim" data-fos-open-alerts="1" data-fos-alert-tab="sim" data-fos-pill="sim">' + esc(String(sim)) + " SIM FIXTURES</button>"
      : "";
    return (
      '<div class="fos-hud" data-fos-command-hud="1" data-edition="' + esc(ed) + '" role="region" aria-label="Command telemetry">' +
      '<div class="fos-hud-left">' +
      '<span class="fos-hud-ed"><span class="fos-ed-aura" aria-hidden="true"></span>' + esc(name) + "</span>" +
      '<span class="fos-live-node' + conn.cls + '" aria-hidden="true"></span><span class="fos-conn" data-fos-conn="1">' + esc(conn.label) + "</span>" +
      '<canvas class="fos-scope-canvas" data-fos-scope="1" width="140" height="28" aria-hidden="true"></canvas>' +
      '<span class="fos-tick-rate" data-fos-tick-rate="1"><b>' + esc(String(rate === null ? getTickRate() : rate)) + "</b> ticks/min</span>" +
      "</div>" +
      '<div class="fos-hud-center" role="group" aria-label="Alert status">' + livePill + stalePill + simPill + "</div>" +
      '<div class="fos-hud-right">' +
      '<span class="fos-clock" data-fos-clock="1"><time class="fos-clock-utc" data-fos-clock-utc="1" datetime="' + esc(clk.iso) + '">' + esc(clk.utc) + '</time><span class="fos-clock-loc" data-fos-clock-local="1">' + esc(clk.local) + "</span></span>" +
      '<button type="button" class="fos-btn is-quiet" data-fos-open-alerts="1" aria-haspopup="dialog">Alerts ' + '<span class="fos-pill' + (rel > 0 ? (t.tone === "crit" ? " is-crit" : " is-warn") : " is-ok") + '">' + esc(String(rel)) + "</span></button>" +
      "</div>" +
      "</div>"
    );
  }

  function updateHudClock(rootEl, ms) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return;
    const clk = clockParts(num(ms) !== null ? num(ms) : nowMs());
    Array.prototype.forEach.call(rootEl.querySelectorAll("[data-fos-clock-utc]"), function (n) {
      n.textContent = clk.utc;
      n.setAttribute("datetime", clk.iso);
    });
    Array.prototype.forEach.call(rootEl.querySelectorAll("[data-fos-clock-local]"), function (n) { n.textContent = clk.local; });
  }

  /* ------------------------------------------------------------------ alert triage drawer */
  const SCOPE_TONE = Object.freeze({ live: "crit", testnet: "info", paper: "", system: "warn", market: "accent" });

  function pill(text, tone) {
    return '<span class="fos-pill' + (tone ? " is-" + esc(tone) : "") + '">' + esc(text) + "</span>";
  }

  function provBadge(tier) {
    const t = (tier === "LIVE" || tier === "PAPER" || tier === "SIMULATED" || tier === "OFFLINE") ? tier : "OFFLINE";
    const tone = t === "LIVE" ? "ok" : (t === "PAPER" ? "info" : (t === "SIMULATED" ? "sim" : ""));
    return '<span class="fos-pill' + (tone ? " is-" + esc(tone) : "") + ' v23-prov v23-prov-' + esc(t.toLowerCase()) + '" data-provenance-badge="' + esc(t) + '">' + esc(t) + "</span>";
  }

  function liveRow(a, mode) {
    const relevant = isRelevant(a, mode);
    const tier = a.scope === "paper" ? "PAPER" : "LIVE";
    return (
      '<li class="fos-alert-row is-' + esc(a.severity) + '" data-fos-alert-id="' + esc(a.id) + '" data-fos-scope="' + esc(a.scope) + '">' +
      '<span class="fos-alert-sev" aria-hidden="true"></span>' +
      '<div class="fos-alert-main">' +
      '<div class="fos-alert-meta">' + provBadge(tier) + pill(a.severity === "crit" ? "CRITICAL" : a.severity === "warn" ? "WARNING" : "INFO", a.severity === "info" ? "info" : a.severity) + pill(a.scope.toUpperCase(), SCOPE_TONE[a.scope] || "") +
      '<span class="fos-prov">' + esc(fmtAge(a.age_s)) + "</span>" +
      (relevant ? "" : pill("OTHER MONEY VIEW", "")) +
      "</div>" +
      '<span class="fos-alert-text">' + esc(a.text) + "</span>" +
      "</div>" +
      '<a class="fos-btn is-quiet fos-alert-act" href="' + esc(safeRoute(a.route, SCOPE_ROUTES[a.scope])) + '">Open →</a>' +
      "</li>"
    );
  }

  function staleRow(a) {
    return (
      '<li class="fos-alert-row is-stale" data-fos-alert-id="' + esc(a.id) + '" data-fos-scope="' + esc(a.scope) + '">' +
      '<span class="fos-alert-sev" aria-hidden="true"></span>' +
      '<div class="fos-alert-main">' +
      '<div class="fos-alert-meta">' + provBadge("OFFLINE") + pill("STALE", "") + pill(a.scope.toUpperCase(), "") +
      '<span class="fos-prov">' + esc("age " + fmtDur(a.age_s) + " vs TTL " + fmtDur(a.ttl_s)) + "</span></div>" +
      '<span class="fos-alert-text">' + esc(a.text) + "</span>" +
      (a.source ? '<span class="fos-prov">' + esc(a.source) + "</span>" : "") +
      "</div>" +
      '<a class="fos-btn is-quiet fos-alert-act" href="' + esc(safeRoute(a.route, SCOPE_ROUTES[a.scope])) + '">Open →</a>' +
      "</li>"
    );
  }

  function simRow(a) {
    return (
      '<li class="fos-alert-row is-sim" data-fos-alert-id="' + esc(a.id) + '">' +
      '<span class="fos-alert-sev" aria-hidden="true"></span>' +
      '<div class="fos-alert-main">' +
      '<div class="fos-alert-meta">' + provBadge("SIMULATED") + '<span class="fos-prov">Quarantined offline stress fixture · not a real emergency</span></div>' +
      '<span class="fos-alert-text">' + esc(a.text) + "</span>" +
      (a.source ? '<span class="fos-prov">' + esc(a.source) + "</span>" : "") +
      "</div>" +
      "<span></span>" +
      "</li>"
    );
  }

  function renderAlertTriageDrawerHtml(triage, opts) {
    const o = isObj(opts) ? opts : {};
    const viewer = !!o.viewer;
    const ed = normEdition(o.edition);
    const t = viewForEdition(triage, ed);
    const tabRaw = String(o.activeTab || "live").trim().toLowerCase();
    let tab = TABS.indexOf(tabRaw) >= 0 ? tabRaw : "live";
    if (ed === "terminal" && tab === "sim") tab = "live";
    const mode = normMoney(t.money_mode);
    const liveN = count(t.actionable_live_count) || 0;
    const staleN = count(t.stale_feed_count) || 0;
    const simN = count(t.simulated_fixture_count) || 0;
    const tabs = [
      ["live", "Actionable Live (" + liveN + ")"],
      ["stale", "Stale Feeds (" + staleN + ")"],
      ["sim", "Simulated Stress Fixtures (" + simN + ")"],
    ];
    if (ed === "terminal") tabs.pop();
    let panel;
    if (tab === "stale") {
      const rows = arr(t.stale_feeds);
      const canRefresh = !viewer && ed !== "terminal";
      panel =
        (rows.length
          ? '<ul class="fos-alert-list">' + rows.map(staleRow).join("") + "</ul>" + (staleN > rows.length ? '<p class="fos-prov">' + esc("Showing " + rows.length + " of " + staleN + " stale feeds") + "</p>" : "")
          : '<div class="fos-empty">' + (staleN > 0 ? esc(staleN + " stale feeds reported; details not in this snapshot.") : "Every live feed is inside its freshness window.") + "</div>") +
        '<div class="fos-drawer-foot"><span class="fos-sub">Stale feeds are quiet by design: one chip, no toast. Refresh pulls fresh snapshots.</span>' +
        (canRefresh ? '<button type="button" class="fos-btn is-primary" data-act="health.refresh" data-params="{}">Refresh Live Feeds</button>' : "") +
        "</div>";
    } else if (tab === "sim") {
      const rows = arr(t.simulated_fixtures);
      panel = rows.length
        ? '<ul class="fos-alert-list">' + rows.map(simRow).join("") + "</ul>"
        : '<div class="fos-empty">' + (simN > 0 ? esc(simN + " stress fixtures quarantined; details not in this snapshot.") : "No simulated stress fixtures loaded.") + "</div>";
    } else {
      const rows = arr(t.actionable_live);
      const other = count(t.other_view_live_count) || 0;
      panel = rows.length
        ? '<ul class="fos-alert-list">' + rows.map(function (a) { return liveRow(a, mode); }).join("") + "</ul>" +
          (other > 0 ? '<p class="fos-prov">' + esc(other + " alert" + (other === 1 ? "" : "s") + " belong to another money view; shown here, not toasted.") + "</p>" : "")
        : '<div class="fos-empty" data-fos-all-clear="1">All clear: no actionable live alerts.</div>';
    }
    const hidden = count(t.firewall_hidden_count) || 0;
    return (
      '<section class="fos-drawer" data-fos-alert-drawer="1" data-edition="' + esc(ed) + '" role="dialog" aria-modal="false" aria-label="Alert triage">' +
      '<div class="fos-head"><h2 class="fos-title"><span class="fos-idx">ALERTS //</span> Triage</h2>' +
      '<button type="button" class="fos-btn is-quiet" data-fos-close-alerts="1">Close</button></div>' +
      '<div class="fos-tabs" role="tablist" aria-label="Alert buckets">' +
      tabs.map(function (x) {
        const on = x[0] === tab;
        return '<button type="button" class="fos-tab' + (on ? " is-on" : "") + '" role="tab" aria-selected="' + (on ? "true" : "false") + '" data-fos-alert-tab="' + esc(x[0]) + '">' + esc(x[1]) + "</button>";
      }).join("") +
      "</div>" +
      '<div role="tabpanel" data-fos-alert-panel="' + esc(tab) + '">' + panel + "</div>" +
      (ed === "terminal"
        ? '<p class="fos-prov" data-fos-firewall-scope-note="1">Commercial Terminal · Public Market Feed Status Only</p>'
        : (hidden > 0 ? '<p class="fos-prov" data-fos-firewall-hidden="1">' + esc(hidden + " internal desk alerts stay behind the licensed-edition IP firewall.") + "</p>" : "")) +
      '<p class="fos-prov">' + esc("Source " + (t.source || "none") + " · money view " + mode.toUpperCase() + " · toasts fire only for fresh, relevant, non-simulated alerts") + "</p>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ anti-spam toast gate */
  function storage() {
    try {
      const s = root.sessionStorage;
      if (s && typeof s.getItem === "function") return s;
    } catch (e) { /* storage blocked: fall back to memory */ }
    return null;
  }

  function readSeen() {
    const s = storage();
    if (!s) return [];
    try {
      const v = JSON.parse(s.getItem(SEEN_KEY) || "[]");
      return Array.isArray(v) ? v.filter(function (x) { return typeof x === "string" && SAFE_ID_RE.test(x); }) : [];
    } catch (e) {
      return [];
    }
  }

  function storedSeenHas(id) {
    if (memSeen.has(id)) return true;
    return readSeen().indexOf(id) >= 0;
  }

  function rememberSeen(id) {
    memSeen.add(id);
    if (memSeen.size > SEEN_MAX) memSeen.delete(memSeen.values().next().value);
    const s = storage();
    if (!s) return;
    try {
      const list = readSeen().filter(function (x) { return x !== id; });
      list.push(id);
      s.setItem(SEEN_KEY, JSON.stringify(list.slice(-SEEN_MAX)));
    } catch (e) { /* quota or privacy mode: memory copy still holds */ }
  }

  function resetSeenAlerts() {
    memSeen.clear();
    const s = storage();
    if (!s) return;
    try { s.removeItem(SEEN_KEY); } catch (e) { /* ignore */ }
  }

  function shouldToastAlert(alertObj, moneyMode, seenSet, editionId) {
    const a = normalizeAlert(alertObj, null);
    if (!a) return false;
    // The licensed edition toasts public market alerts at most: an internal desk, runner, account or system alert never does.
    if (normEdition(editionId) === "terminal" && a.scope !== "market") return false;
    const set = seenSet && typeof seenSet.has === "function" ? seenSet : null;
    if ((set && set.has(a.id)) || storedSeenHas(a.id)) return false;
    if (a.stale || a.simulated) return false;
    if (a.scope === "testnet" && normMoney(moneyMode) !== "testnet") return false;
    if (set && typeof set.add === "function") set.add(a.id);
    rememberSeen(a.id);
    return true;
  }

  /* ------------------------------------------------------------------ kinetic oscilloscope */
  function getTickRate(at) {
    const now = num(at) !== null ? num(at) : nowMs();
    const cutoff = now - 60000;
    while (SCOPE.ticks.length && SCOPE.ticks[0] < cutoff) SCOPE.ticks.shift();
    return SCOPE.ticks.length;
  }

  function pushLiveTick(metrics) {
    const m = isObj(metrics) ? metrics : {};
    const t = num(m.atMs) !== null ? num(m.atMs) : nowMs();
    const dp = num(m.priceDeltaPct);
    const active = num(m.activeCount);
    const lat = num(m.latencyMs);
    const v = clamp((dp === null ? 0 : dp) * 25, -1, 1);
    SCOPE.samples.push({ v: v, a: clamp((active === null ? 0 : active) / 40, 0, 1), lat: lat === null ? null : Math.max(0, lat), t: t });
    if (SCOPE.samples.length > SCOPE.cap) SCOPE.samples.splice(0, SCOPE.samples.length - SCOPE.cap);
    SCOPE.ticks.push(t);
    if (SCOPE.ticks.length > 5000) SCOPE.ticks.splice(0, SCOPE.ticks.length - 5000);
    SCOPE.energy = Math.min(1, SCOPE.energy * 0.6 + Math.abs(v) * 0.8 + 0.18);
    SCOPE.controllers.slice().forEach(function (c) {
      try { c.onTick(); } catch (e) { /* a broken canvas never stops the feed */ }
    });
    return { tickRate: getTickRate(t), samples: SCOPE.samples.length, energy: SCOPE.energy };
  }

  function prefersReducedMotion() {
    try {
      return !!(root.matchMedia && root.matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (e) {
      return false;
    }
  }

  function drawScope(ctx, w, h, color, phase) {
    ctx.clearRect(0, 0, w, h);
    const mid = h / 2;
    ctx.lineWidth = 1;
    ctx.globalAlpha = 0.28;
    ctx.strokeStyle = color;
    ctx.beginPath();
    ctx.moveTo(0, mid);
    ctx.lineTo(w, mid);
    ctx.stroke();
    ctx.globalAlpha = 1;
    const s = SCOPE.samples;
    if (!s.length) return;
    const amp = mid - 2;
    const e = SCOPE.energy;
    ctx.beginPath();
    for (let x = 0; x <= w; x++) {
      const pos = (x / w) * (s.length - 1);
      const i0 = Math.floor(pos);
      const i1 = Math.min(s.length - 1, i0 + 1);
      const f = pos - i0;
      const a0 = s[i0];
      const a1 = s[i1];
      const v = a0.v + (a1.v - a0.v) * f;
      const act = a0.a + (a1.a - a0.a) * f;
      const carrier = Math.sin(x * 0.34 + phase) * e * (0.25 + 0.45 * act);
      const y = mid - clamp(v * 0.6 + carrier, -1, 1) * amp;
      if (x === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.2;
    ctx.stroke();
  }

  function mountKineticScope(canvasEl) {
    const inert = { canvas: canvasEl || null, running: false, onTick: function () {}, redraw: function () {}, destroy: function () {}, isRunning: function () { return false; } };
    if (!canvasEl || typeof canvasEl.getContext !== "function") return inert;
    const existing = SCOPE_REGISTRY ? SCOPE_REGISTRY.get(canvasEl) : null;
    if (existing) return existing;
    let ctx = null;
    try { ctx = canvasEl.getContext("2d"); } catch (e) { ctx = null; }
    if (!ctx) return inert;
    const doc = root.document || null;
    const attrW = num(canvasEl.getAttribute ? canvasEl.getAttribute("width") : null) || 140;
    const attrH = num(canvasEl.getAttribute ? canvasEl.getAttribute("height") : null) || 28;
    let w = attrW;
    let h = attrH;
    let laidOut = true;
    const raf = typeof root.requestAnimationFrame === "function" ? root.requestAnimationFrame.bind(root) : null;
    const caf = typeof root.cancelAnimationFrame === "function" ? root.cancelAnimationFrame.bind(root) : null;
    let reduced = prefersReducedMotion();
    let frameId = 0;
    let phase = 0;
    let lastReadout = 0;
    let alive = true;
    let strokeColor = null;

    /* The backing store follows the canvas's real CSS box (a phone or a narrow HUD may draw it narrower than its
       140x28 attributes), so the trace is never squashed; a canvas with no layout box (hidden) is not drawn at all. */
    function sizeToBox() {
      const cw = num(canvasEl.clientWidth);
      const ch = num(canvasEl.clientHeight);
      const known = cw !== null || ch !== null;
      laidOut = !known || (cw || 0) > 0 || (ch || 0) > 0;
      w = cw !== null && cw > 0 ? cw : attrW;
      h = ch !== null && ch > 0 ? ch : attrH;
      const dpr = clamp(num(root.devicePixelRatio) || 1, 1, 2);
      const pw = Math.round(w * dpr);
      const ph = Math.round(h * dpr);
      if (canvasEl.width !== pw) canvasEl.width = pw;
      if (canvasEl.height !== ph) canvasEl.height = ph;
      if (typeof ctx.setTransform === "function") ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    /* The stroke colour is resolved once, then again only when the theme, the edition or an inline style changes
       (a MutationObserver), never once per frame. */
    function color() {
      if (strokeColor) return strokeColor;
      try {
        const cs = root.getComputedStyle ? root.getComputedStyle(canvasEl) : null;
        const c = cs && cs.color ? cs.color : "";
        strokeColor = c || "#ff6a2b";
      } catch (e) {
        strokeColor = "#ff6a2b";
      }
      return strokeColor;
    }

    function readout(force) {
      const t = nowMs();
      if (!force && t - lastReadout < 1000) return;
      lastReadout = t;
      const hud = typeof canvasEl.closest === "function" ? canvasEl.closest("[data-fos-command-hud]") : null;
      const el = hud && typeof hud.querySelector === "function" ? hud.querySelector("[data-fos-tick-rate] b") : null;
      if (el) el.textContent = String(getTickRate(t));
    }

    function drawOnce() {
      if (!alive) return;
      if (laidOut) drawScope(ctx, w, h, color(), phase);
      readout(true);
    }

    function connected() {
      return canvasEl.isConnected !== false;
    }

    function sleep() {
      controller.running = false;
      frameId = 0;
    }

    function frame() {
      frameId = 0;
      if (!alive) return;
      if (!connected()) { destroy(); return; }
      if (doc && doc.hidden) { controller.running = false; return; }
      phase += 0.16;
      SCOPE.energy *= 0.985;
      if (SCOPE.energy < SCOPE_IDLE_ENERGY || !laidOut) {
        // At rest (or with no box to draw into): one crisp resting frame, then the loop stops until the next tick.
        SCOPE.energy = 0;
        drawOnce();
        sleep();
        return;
      }
      drawScope(ctx, w, h, color(), phase);
      readout(false);
      frameId = raf(frame);
    }

    function start() {
      if (!alive) return;
      if (reduced || !raf) { controller.running = false; drawOnce(); return; }
      if (controller.running && frameId) return;
      if (SCOPE.energy < SCOPE_IDLE_ENERGY || !laidOut) { drawOnce(); sleep(); return; }
      controller.running = true;
      frameId = raf(frame);
    }

    function onVisibility() {
      if (doc && !doc.hidden) start();
    }

    let mq = null;
    function onMotionPref() {
      reduced = prefersReducedMotion();
      if (reduced && frameId && caf) { caf(frameId); frameId = 0; controller.running = false; }
      start();
    }

    let ro = null;
    let themeMo = null;
    function onBox() {
      if (!alive) return;
      if (!connected()) { destroy(); return; }
      sizeToBox();
      if (!controller.running) drawOnce();
    }
    function onTheme() {
      strokeColor = null;
      if (alive && !controller.running) drawOnce();
    }

    function destroy() {
      alive = false;
      controller.running = false;
      if (frameId && caf) caf(frameId);
      frameId = 0;
      if (doc && typeof doc.removeEventListener === "function") doc.removeEventListener("visibilitychange", onVisibility);
      if (mq && typeof mq.removeEventListener === "function") mq.removeEventListener("change", onMotionPref);
      if (ro && typeof ro.disconnect === "function") ro.disconnect();
      if (themeMo && typeof themeMo.disconnect === "function") themeMo.disconnect();
      SCOPE.controllers = SCOPE.controllers.filter(function (c) { return c !== controller; });
      if (SCOPE_REGISTRY) SCOPE_REGISTRY.delete(canvasEl);
    }

    const controller = {
      canvas: canvasEl,
      running: false,
      onTick: function () {
        if (!alive) return;
        if (!connected()) { destroy(); return; }
        if (reduced || !raf) { drawOnce(); return; }
        if (!controller.running) start();       // a real tick wakes the sleeping loop
        else readout(false);
      },
      redraw: drawOnce,
      destroy: destroy,
      isRunning: function () { return controller.running; },
      isReducedMotion: function () { return reduced; },
      isIdle: function () { return !controller.running && !frameId; },
    };

    sizeToBox();
    if (doc && typeof doc.addEventListener === "function") doc.addEventListener("visibilitychange", onVisibility);
    try {
      mq = root.matchMedia ? root.matchMedia("(prefers-reduced-motion: reduce)") : null;
      if (mq && typeof mq.addEventListener === "function") mq.addEventListener("change", onMotionPref);
    } catch (e) { mq = null; }
    try {
      if (typeof root.ResizeObserver === "function") { ro = new root.ResizeObserver(onBox); ro.observe(canvasEl); }
    } catch (e) { ro = null; }
    try {
      if (typeof root.MutationObserver === "function" && doc) {
        themeMo = new root.MutationObserver(onTheme);
        if (doc.documentElement) themeMo.observe(doc.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-edition", "style"] });
        if (doc.body) themeMo.observe(doc.body, { attributes: true, attributeFilter: ["data-edition", "data-theme"] });
      }
    } catch (e) { themeMo = null; }
    SCOPE.controllers.push(controller);
    if (SCOPE_REGISTRY) SCOPE_REGISTRY.set(canvasEl, controller);
    drawOnce();
    // The loop runs while ticks keep the energy up; the very first mount runs one settle pass so the trace eases in.
    if (reduced || !raf) controller.running = false;
    else if (SCOPE.energy >= SCOPE_IDLE_ENERGY || SCOPE.samples.length === 0) { controller.running = true; frameId = raf(frame); }
    return controller;
  }

  /* ------------------------------------------------------------------ drawer interaction (delegated) */
  function bindTriageControls(rootEl, state, onChange) {
    if (!rootEl || typeof rootEl.addEventListener !== "function") return function noop() {};
    const st = isObj(state) ? state : {};
    function onClick(ev) {
      let el = ev && ev.target;
      let depth = 0;
      while (el && el !== rootEl.parentNode && depth < 10) {
        if (typeof el.getAttribute === "function") {
          if (el.getAttribute("data-fos-close-alerts") !== null) {
            st.open = false;
            if (typeof onChange === "function") onChange("close", st);
            return;
          }
          const tab = el.getAttribute("data-fos-alert-tab");
          if (tab !== null) {
            st.open = true;
            st.activeTab = TABS.indexOf(tab) >= 0 ? tab : "live";
            if (typeof onChange === "function") onChange("tab", st);
            return;
          }
          if (el.getAttribute("data-fos-open-alerts") !== null) {
            st.open = true;
            st.activeTab = st.activeTab || "live";
            if (typeof onChange === "function") onChange("open", st);
            return;
          }
        }
        el = el.parentNode;
        depth += 1;
      }
    }
    rootEl.addEventListener("click", onClick);
    return function unbind() { rootEl.removeEventListener("click", onClick); };
  }

  /* ------------------------------------------------------------------ export */
  root.ApexAlertTriage = Object.freeze({
    VERSION: VERSION,
    version: VERSION,
    TABS: TABS,
    SEEN_KEY: SEEN_KEY,
    esc: esc,
    normalizeAlert: normalizeAlert,
    isRelevant: isRelevant,
    buildTriageFromPayload: buildTriageFromPayload,
    viewForEdition: viewForEdition,
    renderCommandHudBarHtml: renderCommandHudBarHtml,
    renderAlertTriageDrawerHtml: renderAlertTriageDrawerHtml,
    updateHudClock: updateHudClock,
    mountKineticScope: mountKineticScope,
    pushLiveTick: pushLiveTick,
    getTickRate: getTickRate,
    shouldToastAlert: shouldToastAlert,
    resetSeenAlerts: resetSeenAlerts,
    bindTriageControls: bindTriageControls,
  });
})(typeof window !== "undefined" ? window : globalThis);
