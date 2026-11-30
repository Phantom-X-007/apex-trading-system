/* APEX Terminal — Live 4-Layer Multi-Venue Connectivity Hub (window.ApexVenueHub).
   Obsidian-Glass institutional diagnostics across all 11 execution, data, options, macro & DeFi venues.
   Strict invariants:
     - 100% CSP 'self' compliant: ZERO external URLs, ZERO remote hosts, ZERO network calls,
       ZERO inline scripts, ZERO inline DOM event handlers, ZERO dynamic code execution.
     - Full HTML entity escaping via esc() on every interpolated string + strict hash route validation.
     - WeakMap mount lifecycle registry for deterministic listener cleanup on remount or destroy().
     - Zero horizontal overflow at 390px mobile and 1280px desktop; >= 44px touch targets; WCAG >= 4.5:1.
     - Works identically in modern browsers and headless Node VM. */
(function (root) {
  "use strict";

  const MOUNT_REGISTRY = new WeakMap();
  const SAFE_HASH_ROUTE_RE = /^#\/[a-z0-9/_-]+$/i;

  const FILTER_CHIPS = Object.freeze([
    { id: "ALL", label: "All Venues" },
    { id: "ACTIVE", label: "Active Core" },
    { id: "CEX", label: "CEX Liquidity" },
    { id: "OPTIONS_MACRO", label: "Options & Macro" },
    { id: "DEFI_MEV", label: "DeFi & MEV" },
  ]);

  const PIPELINE_LAYERS = Object.freeze([
    { key: "data_feed", short: "DATA", letter: "D", title: "Data Feed" },
    { key: "adapter_engine", short: "ADAPTER", letter: "A", title: "Adapter Engine" },
    { key: "auth_custody", short: "AUTH", letter: "K", title: "Auth & Custody" },
    { key: "execution_path", short: "EXEC", letter: "E", title: "Execution Path" },
  ]);

  const LAYER_STYLE = Object.freeze({
    LIVE: Object.freeze({ fg: "var(--acid,#d6fb3e)", bg: "var(--ok-bg,#1d2a0c)", bar: "var(--acid,#d6fb3e)", pill: "ok" }),
    READY: Object.freeze({ fg: "var(--cyan,#38e8d6)", bg: "var(--info-bg,#0f1a2a)", bar: "var(--cyan,#38e8d6)", pill: "info" }),
    STAGED: Object.freeze({ fg: "var(--info,#9cc3ff)", bg: "var(--info-bg,#0f1a2a)", bar: "var(--info,#9cc3ff)", pill: "info" }),
    DEGRADED: Object.freeze({ fg: "var(--warn,#ffcf70)", bg: "var(--warn-bg,#2a2410)", bar: "var(--warn,#ffcf70)", pill: "warn" }),
    OFFLINE: Object.freeze({ fg: "var(--muted,#8d9686)", bg: "var(--muted-bg,#1a1d19)", bar: "var(--edge,#272d24)", pill: "" }),
  });

  const TONE_BEACON = Object.freeze({
    ok: "var(--acid,#d6fb3e)",
    info: "var(--cyan,#38e8d6)",
    warn: "var(--warn,#ffcf70)",
    muted: "var(--muted,#8d9686)",
  });

  /* ------------------------------------------------------------------ pure safety & format helpers */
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

  function safeRoute(raw, fallback) {
    const s = String(raw || "").trim();
    if (SAFE_HASH_ROUTE_RE.test(s)) return s;
    return fallback || "#/treasury/venues";
  }

  function toNum(v, fallback) {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") return fallback;
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function fmtInt(v) {
    const n = toNum(v, NaN);
    if (!Number.isFinite(n)) return "0";
    return Math.round(n).toLocaleString("en-US");
  }

  function fmtAge(sec) {
    const n = toNum(sec, NaN);
    if (!Number.isFinite(n) || n < 0) return "unrecorded";
    if (n < 60) return Math.round(n) + "s ago";
    if (n < 3600) return Math.round(n / 60) + "m ago";
    return (n / 3600).toFixed(1) + "h ago";
  }

  function fmtFees(tel) {
    if (!tel || typeof tel !== "object") return "Schedule pending";
    const tk = toNum(tel.taker_bp, NaN);
    const mk = toNum(tel.maker_bp, NaN);
    if (Number.isFinite(tk) && Number.isFinite(mk)) {
      return tk.toFixed(tk < 1 ? 2 : 1) + " / " + mk.toFixed(mk < 1 ? 2 : 1) + " bp";
    }
    return "Schedule pending";
  }

  function normLayerState(layer) {
    const raw = layer && typeof layer === "object" ? String(layer.state || "OFFLINE").toUpperCase() : "OFFLINE";
    return Object.prototype.hasOwnProperty.call(LAYER_STYLE, raw) ? raw : "OFFLINE";
  }

  function normTone(tone) {
    const t = String(tone || "muted").toLowerCase();
    return Object.prototype.hasOwnProperty.call(TONE_BEACON, t) ? t : "muted";
  }

  function pillClassForTone(tone) {
    const t = normTone(tone);
    if (t === "ok") return "ok";
    if (t === "info") return "info";
    if (t === "warn") return "warn";
    return "";
  }

  function readDataAttr(target, attrName) {
    let el = target;
    let depth = 0;
    while (el && depth < 10) {
      if (typeof el.getAttribute === "function") {
        const val = el.getAttribute(attrName);
        if (val !== null && val !== undefined && val !== "") return val;
      }
      el = el.parentElement || el.parentNode || null;
      depth++;
    }
    return "";
  }

  function matchesFilter(venue, filterId) {
    const f = String(filterId || "ALL").toUpperCase();
    if (f === "ALL") return true;
    const tier = String((venue && venue.tier) || "").toUpperCase();
    if (f === "ACTIVE") {
      const dfState = normLayerState(venue && venue.pipeline && venue.pipeline.data_feed);
      return tier === "ACTIVE" || Boolean(venue && venue.live_order_capable) || dfState === "LIVE";
    }
    return tier === f;
  }

  function filterVenues(venues, filterId) {
    const list = Array.isArray(venues) ? venues.filter(function (v) { return v && typeof v === "object" && v.id; }) : [];
    return list.filter(function (v) { return matchesFilter(v, filterId); });
  }


  /* ------------------------------------------------------------------ Wave 40-C Frontier executive strip kit
     Local + CSP-safe (zero inline handlers, zero URLs). Uses the Frontier OS design classes (.fos-console,
     .fos-kpis, .fos-pill, .fos-deep-drawer) so every strip inherits the obsidian grid, corner reticles and
     edition accent resonance (Ember / Cyan / Gold). */
  const FOS_SIM_ORIGINS = Object.freeze([
    "offline_sample",
    "simulated",
    "sample_institutional_model",
    "stress_fixture",
    "historical_replay",
    "demo_preview_sample",
    "ci_deterministic_benchmark",
    "degraded_clean_ci",
  ]);
  const OWNER_ONLY_ROUTES = Object.freeze([
    "#/admin",
    "#/intafaced",
    "#/treasury/golive",
    "#/treasury/desk",
    "#/home/launch",
    "#/system/phones",
    "#/system/logs",
    "#/system/jobs",
    "#/system/control",
    "#/system/status",
    "#/system/docs",
  ]);

  function fosEdition(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    let ed = String(o.edition === null || o.edition === undefined ? "" : o.edition).trim().toLowerCase();
    if (!ed) {
      try {
        if (typeof document !== "undefined" && document && document.body && document.body.dataset) {
          ed = String(document.body.dataset.edition || "").trim().toLowerCase();
        }
      } catch (_err) {
        ed = "";
      }
    }
    return ed === "prime" || ed === "intafaced" || ed === "terminal" ? ed : "";
  }

  function fosFirewalled(opts) {
    return fosEdition(opts) === "terminal" || Boolean(opts && typeof opts === "object" && opts.viewer === true);
  }

  function fosOwnerRoute(route) {
    const r = String(route || "");
    for (let i = 0; i < OWNER_ONLY_ROUTES.length; i++) {
      if (r === OWNER_ONLY_ROUTES[i] || r.indexOf(OWNER_ONLY_ROUTES[i] + "/") === 0) return true;
    }
    return false;
  }

  /* Simulated beats stale beats live: an offline sample is never a live alarm, an old snapshot never a live fault. */
  function fosClassify(src) {
    const c = src && typeof src === "object" ? src : {};
    const origin = String(c.data_origin === null || c.data_origin === undefined ? "" : c.data_origin).trim().toLowerCase();
    const mode = String(c.mode === null || c.mode === undefined ? "" : c.mode).trim().toUpperCase();
    const simulated =
      c.is_simulated === true ||
      c.simulated === true ||
      c.is_demo_sample === true ||
      mode === "DEMO_PREVIEW_SAMPLE" ||
      FOS_SIM_ORIGINS.indexOf(origin) !== -1;
    const stale = c.is_stale === true || c.stale === true;
    return { simulated: simulated, stale: stale, state: simulated ? "simulated" : stale ? "stale" : "live" };
  }

  function fosToneCls(tone) {
    return tone === "ok" || tone === "warn" || tone === "crit" || tone === "info" || tone === "sim" || tone === "accent"
      ? " is-" + tone
      : "";
  }

  function fosPill(label, tone) {
    return '<span class="fos-pill' + fosToneCls(tone) + '">' + esc(label) + "</span>";
  }

  /* Unflagged data is CURRENT (not simulated, not stale); an empty payload is STANDBY, never a verdict. */
  function fosStatePill(cls, hasData) {
    if (cls && cls.simulated) return fosPill("SIMULATED", "sim");
    if (cls && cls.stale) return fosPill("STALE", "warn");
    if (hasData === false) return fosPill("STANDBY", "");
    return fosPill("CURRENT", "ok");
  }

  function fosKpi(label, value, sub, tone, key) {
    const t = tone === "ok" || tone === "warn" || tone === "crit" ? " is-" + tone : tone === "muted" ? " is-muted" : "";
    return (
      '<div class="fos-kpi' + t + '"' + (key ? ' data-fos-kpi="' + esc(key) + '"' : "") + ">" +
      '<span class="fos-k">' + esc(label) + "</span>" +
      '<span class="fos-num fos-num-md fos-kpi-v">' + esc(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + esc(sub) + "</span>" : "") +
      "</div>"
    );
  }

  function fosStrip(id, title, pillsHtml, kpisHtml, noteText) {
    return (
      '<section class="fos-console fos-strip" data-fos-strip="' + esc(id) + '" aria-label="' + esc(title) + '">' +
      '<div class="fos-head"><h2 class="fos-title"><span class="fos-idx">3-SEC</span> ' + esc(title) + "</h2>" +
      pillsHtml + "</div>" +
      '<div class="fos-kpis fos-kpi-grid">' + kpisHtml + "</div>" +
      (noteText ? '<div class="fos-prov">' + esc(noteText) + "</div>" : "") +
      "</section>"
    );
  }

  function fosDrawer(id, title, countLabel, bodyHtml, isOpen) {
    return (
      '<details class="fos-deep-drawer" data-fos-drawer="' + esc(id) + '"' + (isOpen ? " open" : "") + ">" +
      '<summary class="fos-deep-summary">' + esc(title) +
      (countLabel ? ' <span class="fos-pill is-info" data-fos-drawer-count="1">' + esc(countLabel) + "</span>" : "") +
      "</summary>" +
      '<div class="fos-deep-body">' + bodyHtml + "</div></details>"
    );
  }


  /* ------------------------------------------------------------------ 0. 3-Second Executive Venue Strip (Wave 40-C) */
  function venueGuardState(venues) {
    const out = { driftPresent: 0, driftBreach: 0, mt5Present: 0, mt5Breach: 0 };
    for (let i = 0; i < venues.length; i++) {
      const v = venues[i];
      const key = (String(v.id || "") + " " + String(v.label || "") + " " + String(v.short_label || "")).toLowerCase();
      if (key.indexOf("drift") !== -1) {
        out.driftPresent += 1;
        if (v.live_order_capable === true) out.driftBreach += 1;
      }
      if (/mt5|metatrader|metaquotes/.test(key)) {
        out.mt5Present += 1;
        if (v.live_order_capable === true) out.mt5Breach += 1;
      }
    }
    return out;
  }

  function renderVenueStrip(payload, allVenues) {
    const p = payload && typeof payload === "object" ? payload : {};
    const s = p.summary && typeof p.summary === "object" ? p.summary : {};
    const cls = fosClassify(Object.assign({}, s, p));
    const total = Math.max(0, Math.round(toNum(s.total_venues, allVenues.length)));
    let ready = 0;
    let fresh = 0;
    let stale = 0;
    let unmeasured = 0;
    for (let i = 0; i < allVenues.length; i++) {
      const v = allVenues[i];
      const dfState = normLayerState(v.pipeline && v.pipeline.data_feed);
      if (dfState === "LIVE" || dfState === "READY") ready += 1;
      const tel = v.telemetry && typeof v.telemetry === "object" ? v.telemetry : null;
      if (tel && tel.feed_fresh === true) fresh += 1;
      else if (tel && tel.feed_fresh === false && toNum(tel.coins, 0) > 0) stale += 1;
      else unmeasured += 1;
    }
    if (!allVenues.length) ready = Math.max(0, Math.round(toNum(s.live_data_feeds, 0)));
    const liveExec = Math.max(0, Math.round(toNum(s.live_execution_venues, 0)));
    const armed = s.mainnet_armed === true;
    const guards = venueGuardState(allVenues);
    const guardBreach = guards.driftBreach + guards.mt5Breach > 0;
    const planeFlag = s.three_plane_isolated === true || p.three_plane_isolated === true
      ? true
      : (s.three_plane_isolated === false || p.three_plane_isolated === false ? false : null);

    const empty = allVenues.length === 0 && total === 0;
    const healthTone = cls.simulated || empty ? "muted" : stale > 0 ? "warn" : fresh > 0 ? "ok" : "muted";
    const kpis =
      fosKpi(
        "Venue readiness",
        fmtInt(ready) + " / " + fmtInt(total),
        empty ? "No venue snapshot loaded yet" : fmtInt(liveExec) + " execution-capable · testnet and paper first",
        empty ? "muted" : ready > 0 ? "ok" : "warn",
        "venues-ready"
      ) +
      fosKpi(
        "Live endpoint health",
        fmtInt(fresh) + " fresh",
        cls.simulated
          ? "Offline sample - not a live feed"
          : fmtInt(stale) + " stale · " + fmtInt(unmeasured) + " unmeasured",
        healthTone,
        "endpoint-health"
      ) +
      fosKpi(
        "Drift + MT5 guards",
        guardBreach ? "BREACH" : guards.driftPresent + guards.mt5Present > 0 ? "HELD" : "POLICY",
        "Drift hard-blocked · MT5 demo-only (" + fmtInt(guards.driftPresent + guards.mt5Present) + " in payload)",
        guardBreach ? "crit" : guards.driftPresent + guards.mt5Present > 0 ? "ok" : "muted",
        "venue-guards"
      ) +
      fosKpi(
        "Three-plane isolation",
        planeFlag === true ? "VERIFIED" : planeFlag === false ? "BREACH" : "POLICY",
        planeFlag === null
          ? "APEX unified account stays separate from the Intafaced builder-fee address; payload carries no attestation"
          : "APEX unified account separate from the Intafaced builder-fee address",
        planeFlag === true ? "ok" : planeFlag === false ? "crit" : "muted",
        "three-plane"
      );

    const pills =
      fosStatePill(cls, allVenues.length > 0) +
      fosPill(armed ? "MAINNET ARMED" : "MAINNET DISARMED", armed ? "warn" : "ok") +
      fosPill("READ-ONLY", "info");
    return fosStrip(
      "venues",
      "Venue readiness at a glance",
      pills,
      kpis,
      "Read-only diagnostics across data feeds, adapters, custody and order-path gates. Zero orders, zero keys."
    );
  }

  /* ------------------------------------------------------------------ 1. Pipeline Architecture Banner */
  function renderArchitectureBanner(summary, venues) {
    const s = summary && typeof summary === "object" ? summary : {};
    const totalV = toNum(s.total_venues, venues.length);
    const liveFeeds = toNum(s.live_data_feeds, 0);
    const verAdapters = toNum(s.verified_adapter_venues, 0);
    const totalLoc = toNum(s.total_verified_loc, 0);
    const liveExec = toNum(s.live_execution_venues, 0);
    const armed = s.mainnet_armed === true;
    const ccxtN = toNum(s.ccxt_indexed_count, 108);
    const spreadsN = toNum(s.active_spread_routes, 0);

    const svgBanner =
      '<svg viewBox="0 0 880 68" role="img" aria-label="4-layer venue connectivity architecture: Data Feed, Adapter Engine, Auth and Custody, Execution Path" ' +
      'style="width:100%;max-width:100%;height:auto;display:block;">' +
        '<rect x="2" y="8" width="194" height="52" rx="10" fill="var(--raise,#111410)" stroke="var(--edge,#272d24)" stroke-width="1.2"/>' +
        '<rect x="2" y="8" width="4" height="52" rx="2" fill="var(--acid,#d6fb3e)"/>' +
        '<text x="18" y="29" fill="var(--acid,#d6fb3e)" font-size="10.5" font-weight="700" font-family="monospace">01 · DATA FEED</text>' +
        '<text x="18" y="47" fill="var(--text2,#c9d1c0)" font-size="11.5" font-family="sans-serif">' + esc(fmtInt(liveFeeds)) + ' live / ' + esc(fmtInt(totalV)) + ' venues</text>' +
        '<path d="M202 34 L224 34 M218 28 L225 34 L218 40" fill="none" stroke="var(--cyan,#38e8d6)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>' +
        '<rect x="230" y="8" width="194" height="52" rx="10" fill="var(--raise,#111410)" stroke="var(--edge,#272d24)" stroke-width="1.2"/>' +
        '<rect x="230" y="8" width="4" height="52" rx="2" fill="var(--cyan,#38e8d6)"/>' +
        '<text x="246" y="29" fill="var(--cyan,#38e8d6)" font-size="10.5" font-weight="700" font-family="monospace">02 · ADAPTER ENGINE</text>' +
        '<text x="246" y="47" fill="var(--text2,#c9d1c0)" font-size="11.5" font-family="sans-serif">' + esc(fmtInt(verAdapters)) + '/' + esc(fmtInt(totalV)) + ' · ' + esc(fmtInt(totalLoc)) + ' LOC</text>' +
        '<path d="M430 34 L452 34 M446 28 L453 34 L446 40" fill="none" stroke="var(--info,#9cc3ff)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>' +
        '<rect x="458" y="8" width="194" height="52" rx="10" fill="var(--raise,#111410)" stroke="var(--edge,#272d24)" stroke-width="1.2"/>' +
        '<rect x="458" y="8" width="4" height="52" rx="2" fill="var(--info,#9cc3ff)"/>' +
        '<text x="474" y="29" fill="var(--info,#9cc3ff)" font-size="10.5" font-weight="700" font-family="monospace">03 · AUTH &amp; CUSTODY</text>' +
        '<text x="474" y="47" fill="var(--text2,#c9d1c0)" font-size="11.5" font-family="sans-serif">Zero-Withdraw API Lock</text>' +
        '<path d="M658 34 L680 34 M674 28 L681 34 L674 40" fill="none" stroke="var(--warn,#ffcf70)" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>' +
        '<rect x="686" y="8" width="192" height="52" rx="10" fill="var(--raise,#111410)" stroke="var(--edge,#272d24)" stroke-width="1.2"/>' +
        '<rect x="686" y="8" width="4" height="52" rx="2" fill="' + (armed ? "var(--warn,#ffcf70)" : "var(--acid,#d6fb3e)") + '"/>' +
        '<text x="702" y="29" fill="' + (armed ? "var(--warn,#ffcf70)" : "var(--acid,#d6fb3e)") + '" font-size="10.5" font-weight="700" font-family="monospace">04 · EXECUTION PATH</text>' +
        '<text x="702" y="47" fill="var(--text2,#c9d1c0)" font-size="11.5" font-family="sans-serif">' + esc(fmtInt(liveExec)) + ' live · ' + (armed ? "Mainnet ARMED" : "Mainnet Disarmed") + '</text>' +
      '</svg>';

    const kpis = [
      { lbl: "Venues Mapped", val: fmtInt(totalV), note: ccxtN + "+ CCXT indexed", tone: "ok" },
      { lbl: "Live Data Feeds", val: fmtInt(liveFeeds) + " / " + fmtInt(totalV), note: spreadsN + " spread routes", tone: liveFeeds > 0 ? "ok" : "warn" },
      { lbl: "Verified Adapters", val: fmtInt(verAdapters) + " / " + fmtInt(totalV), note: fmtInt(totalLoc) + " Python LOC", tone: "info" },
      { lbl: "Live Exec Venues", val: fmtInt(liveExec), note: armed ? "Mainnet ARMED" : "Testnet only · Mainnet disarmed", tone: armed ? "warn" : "ok" },
    ];

    const kpiHtml = kpis.map(function (k) {
      const col = TONE_BEACON[k.tone] || "var(--text,#e4e9dc)";
      return (
        '<div style="background:var(--raise,#111410);border:1px solid var(--line,#1f241d);border-radius:10px;padding:12px 14px;min-width:0;display:flex;flex-direction:column;gap:4px;">' +
          '<span style="font-size:11px;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,#8d9686);font-weight:600;">' + esc(k.lbl) + '</span>' +
          '<strong class="num" style="font-size:20px;line-height:1.15;color:' + col + ';font-family:var(--num,sans-serif);">' + esc(k.val) + '</strong>' +
          '<span style="font-size:12px;color:var(--soft,#a3ad9b);overflow-wrap:anywhere;">' + esc(k.note) + '</span>' +
        '</div>'
      );
    }).join("");

    return (
      '<section class="card vh-banner" data-vh="banner" style="background:var(--card,#0d0f0d);border:1px solid var(--line,#1f241d);border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;box-sizing:border-box;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,#e4e9dc);">4-Layer Institutional Venue Connectivity Hub</h2>' +
            '<span style="font-size:12.5px;color:var(--soft,#a3ad9b);">Read-only live diagnostics across data feeds, verified on-disk Python engines, custody guardrails, and order-path gates.</span>' +
          '</div>' +
          '<span class="pill ' + (armed ? "warn" : "ok") + '" style="font-size:11.5px;">' + (armed ? "MAINNET PILOT ARMED" : "READ-ONLY · MAINNET DISARMED") + '</span>' +
        '</div>' +
        '<div style="width:100%;overflow:hidden;">' + svgBanner + '</div>' +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,170px),1fr));gap:10px;width:100%;">' + kpiHtml + '</div>' +
      '</section>'
    );
  }

  /* ------------------------------------------------------------------ 2. 4-Segment Pipeline Micro Bar */
  function renderFourSegmentBar(pipeline) {
    const p = pipeline && typeof pipeline === "object" ? pipeline : {};
    return (
      '<div class="vh-segbar" style="display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:5px;width:100%;">' +
      PIPELINE_LAYERS.map(function (L) {
        const layer = p[L.key] || {};
        const st = normLayerState(layer);
        const sty = LAYER_STYLE[st];
        const tip = L.title + ": " + st + (layer.label ? " (" + layer.label + ")" : "");
        return (
          '<div title="' + esc(tip) + '" style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<div style="height:5px;border-radius:3px;background:' + sty.bar + ';opacity:' + (st === "OFFLINE" ? "0.55" : "0.95") + ';"></div>' +
            '<span class="mono" style="font-size:10px;line-height:1.1;color:' + (st === "OFFLINE" ? "var(--muted,#8d9686)" : sty.fg) + ';white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">' +
              esc(L.short) +
            '</span>' +
          '</div>'
        );
      }).join("") +
      '</div>'
    );
  }

  /* ------------------------------------------------------------------ 3. Venue Card */
  function renderVenueCard(venue, isSelected) {
    const tel = venue.telemetry && typeof venue.telemetry === "object" ? venue.telemetry : {};
    const tone = normTone(venue.status_tone);
    const beacon = TONE_BEACON[tone];
    const coins = toNum(tel.coins, 0);
    const freshTxt = tel.feed_fresh
      ? (coins > 0 ? fmtInt(coins) + " coins · fresh" : "feed live")
      : (coins > 0 ? fmtInt(coins) + " coins · stale" : "no live tape");
    const feeUnverifiedChip = tel.fee_verified === false
      ? '<span class="chip-unv" title="Base public fee tier not verified in account" style="font-size:10px;font-weight:700;color:var(--warn,#ffcf70);background:var(--warn-bg,#2a2410);border:1px solid var(--edge,#272d24);border-radius:4px;padding:1px 5px;margin-left:4px;white-space:nowrap;">UNVERIFIED</span>'
      : '<span style="font-size:10px;font-weight:700;color:var(--acid,#d6fb3e);background:var(--ok-bg,#1d2a0c);border:1px solid var(--edge,#272d24);border-radius:4px;padding:1px 5px;margin-left:4px;white-space:nowrap;">VERIFIED</span>';
    const borderCol = isSelected ? "var(--acid,#d6fb3e)" : "var(--line,#1f241d)";
    const bgCol = isSelected ? "var(--hover,#151915)" : "var(--raise,#111410)";
    const shadow = isSelected ? "box-shadow:0 0 0 1px var(--wow-halo-mid,rgba(214,251,62,0.28)),0 6px 20px rgba(0,0,0,0.35);" : "";

    return (
      '<article class="vh-card' + (isSelected ? " is-selected" : "") + '" ' +
      'data-vh-select="' + esc(venue.id) + '" role="button" tabindex="0" aria-pressed="' + (isSelected ? "true" : "false") + '" ' +
      'style="background:' + bgCol + ';border:1px solid ' + borderCol + ';border-left:3px solid ' + beacon + ';border-radius:12px;padding:14px;display:flex;flex-direction:column;gap:10px;cursor:pointer;min-width:0;max-width:100%;box-sizing:border-box;min-height:44px;' + shadow + '">' +
        '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;min-width:0;">' +
          '<div style="display:flex;align-items:center;gap:8px;min-width:0;flex:1 1 auto;">' +
            '<span aria-hidden="true" style="width:9px;height:9px;border-radius:50%;background:' + beacon + ';box-shadow:0 0 8px ' + beacon + ';flex:none;"></span>' +
            '<div style="display:flex;flex-direction:column;gap:2px;min-width:0;">' +
              '<strong style="font-size:14px;color:var(--text,#e4e9dc);overflow-wrap:anywhere;">' + esc(venue.label) + '</strong>' +
              '<span style="font-size:12px;color:var(--soft,#a3ad9b);overflow-wrap:anywhere;">' + esc(venue.role || "") + '</span>' +
            '</div>' +
          '</div>' +
          '<span class="pill ' + pillClassForTone(tone) + '" style="font-size:10.5px;flex:none;">' + esc(venue.headline_status || "STAGED") + '</span>' +
        '</div>' +
        renderFourSegmentBar(venue.pipeline) +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,145px),1fr));gap:6px 10px;font-size:12px;color:var(--soft,#a3ad9b);border-top:1px solid var(--line2,#151915);padding-top:8px;">' +
          '<div style="min-width:0;overflow-wrap:anywhere;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 5px;line-height:1.35;"><span style="color:var(--muted,#8d9686);">Feed:</span><strong style="color:var(--text2,#c9d1c0);font-weight:600;">' + esc(freshTxt) + '</strong></div>' +
          '<div style="min-width:0;overflow-wrap:anywhere;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 5px;line-height:1.35;"><span style="color:var(--muted,#8d9686);">Clock:</span><span style="color:var(--text2,#c9d1c0);">' + esc(tel.carry_clock || "--") + '</span></div>' +
          '<div style="min-width:0;overflow-wrap:anywhere;display:flex;flex-wrap:wrap;align-items:center;gap:2px 5px;line-height:1.35;"><span style="color:var(--muted,#8d9686);">Fees:</span><span class="mono" style="font-size:11.5px;color:var(--text2,#c9d1c0);">' + esc(fmtFees(tel)) + '</span>' + feeUnverifiedChip + '</div>' +
          '<div style="min-width:0;overflow-wrap:anywhere;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 5px;line-height:1.35;"><span style="color:var(--muted,#8d9686);">Adapter:</span><span class="mono" style="font-size:11.5px;color:var(--cyan,#38e8d6);">' + esc(fmtInt(venue.verified_loc_total)) + ' LOC</span></div>' +
        '</div>' +
      '</article>'
    );
  }

  /* ------------------------------------------------------------------ 4. Deep Venue Inspector Panel */
  function renderInspector(venue, fwOpts) {
    if (!venue) {
      return (
        '<aside class="card vh-inspector" data-vh="inspector" style="background:var(--card,#0d0f0d);border:1px solid var(--line,#1f241d);border-radius:14px;padding:18px;min-width:0;max-width:100%;box-sizing:border-box;">' +
          '<h3 style="margin:0 0 8px 0;font-size:15px;color:var(--text,#e4e9dc);">Venue Inspector</h3>' +
          '<p style="margin:0;font-size:13px;color:var(--muted,#8d9686);">Select any venue card to inspect its 4-layer diagnostics, verified Python modules, active guardrails, and promotion gate.</p>' +
        '</aside>'
      );
    }

    const tel = venue.telemetry && typeof venue.telemetry === "object" ? venue.telemetry : {};
    const pipe = venue.pipeline && typeof venue.pipeline === "object" ? venue.pipeline : {};
    const mods = Array.isArray(venue.verified_modules) ? venue.verified_modules : [];
    const guards = Array.isArray(venue.risk_guardrails) ? venue.risk_guardrails : [];
    const classes = Array.isArray(venue.asset_classes) ? venue.asset_classes : [];
    const unvFields = Array.isArray(tel.unverified_fields) ? tel.unverified_fields : [];
    const tone = normTone(venue.status_tone);
    const beacon = TONE_BEACON[tone];
    const deepHref = safeRoute(venue.deep_link, "#/treasury/venues");
    const showDeepLink = !(fosEdition(fwOpts) === "terminal" || (fosFirewalled(fwOpts) && fosOwnerRoute(deepHref)));

    const layersHtml = PIPELINE_LAYERS.map(function (L) {
      const layer = pipe[L.key] || {};
      const st = normLayerState(layer);
      const sty = LAYER_STYLE[st];
      return (
        '<div style="background:var(--raise,#111410);border:1px solid var(--line,#1f241d);border-left:3px solid ' + sty.bar + ';border-radius:9px;padding:10px 12px;display:flex;flex-direction:column;gap:4px;min-width:0;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
            '<span class="mono" style="font-size:11px;font-weight:700;color:var(--text2,#c9d1c0);">' + esc(L.title.toUpperCase()) + '</span>' +
            '<span class="pill ' + sty.pill + '" style="font-size:10.5px;color:' + sty.fg + ';background:' + sty.bg + ';">' + esc(st) + (layer.label ? " · " + esc(layer.label) : "") + '</span>' +
          '</div>' +
          '<div style="font-size:12.5px;color:var(--soft,#a3ad9b);overflow-wrap:anywhere;">' + esc(layer.detail || "No diagnostic note recorded.") + '</div>' +
        '</div>'
      );
    }).join("");

    const modsHtml = mods.length
      ? mods.map(function (m) {
          const ok = Boolean(m && m.exists);
          return (
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 0;border-bottom:1px solid var(--line2,#151915);font-size:12px;flex-wrap:wrap;">' +
              '<code style="color:var(--text2,#c9d1c0);overflow-wrap:anywhere;min-width:0;">' + esc(m && m.path) + '</code>' +
              '<span style="display:inline-flex;align-items:center;gap:6px;flex:none;">' +
                '<span class="mono" style="color:var(--soft,#a3ad9b);">' + esc(fmtInt(m && m.line_count)) + ' LOC</span>' +
                '<span class="pill ' + (ok ? "ok" : "bad") + '" style="font-size:10px;">' + (ok ? "VERIFIED" : "MISSING") + '</span>' +
              '</span>' +
            '</div>'
          );
        }).join("")
      : '<div style="font-size:12.5px;color:var(--muted,#8d9686);">No verified module entries listed.</div>';

    const guardsHtml = guards.length
      ? '<ul style="margin:0;padding-left:18px;display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--soft,#a3ad9b);">' +
          guards.map(function (g) { return '<li style="overflow-wrap:anywhere;">' + esc(g) + '</li>'; }).join("") +
        '</ul>'
      : '<div style="font-size:12.5px;color:var(--muted,#8d9686);">Standard read-only guardrails apply.</div>';

    const latTxt = tel.latency_measured && Number.isFinite(toNum(tel.latency_ms, NaN))
      ? toNum(tel.latency_ms, 0).toFixed(1) + " ms (measured)"
      : "Unmeasured";
    const skewTxt = Number.isFinite(toNum(tel.clock_skew_s, NaN))
      ? (toNum(tel.clock_skew_s, 0) >= 0 ? "+" : "") + toNum(tel.clock_skew_s, 0).toFixed(2) + " s"
      : "Not measured";
    const capTxt = Number.isFinite(toNum(tel.cap_usd, NaN))
      ? "$" + Math.round(toNum(tel.cap_usd, 0)).toLocaleString("en-US")
      : "N/A";
    const sessionTxt = (tel.market_open === true ? "OPEN" : tel.market_open === false ? "CLOSED" : "UNKNOWN") +
      (tel.market_session_note ? " · " + tel.market_session_note : "");

    return (
      '<aside class="card vh-inspector" data-vh="inspector" data-vh-selected="' + esc(venue.id) + '" ' +
      'style="background:var(--card,#0d0f0d);border:1px solid var(--edge,#272d24);border-top:3px solid ' + beacon + ';border-radius:14px;padding:18px;display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;box-sizing:border-box;">' +
        '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap;">' +
          '<div style="display:flex;flex-direction:column;gap:4px;min-width:0;">' +
            '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
              '<span aria-hidden="true" style="width:10px;height:10px;border-radius:50%;background:' + beacon + ';box-shadow:0 0 10px ' + beacon + ';"></span>' +
              '<h3 style="margin:0;font-size:17px;font-weight:700;color:var(--text,#e4e9dc);">' + esc(venue.label) + '</h3>' +
              '<span class="mono" style="font-size:11px;color:var(--muted,#8d9686);">' + esc(venue.short_label || venue.id) + '</span>' +
            '</div>' +
            '<span style="font-size:12.5px;color:var(--soft,#a3ad9b);">' + esc(venue.role || "") + '</span>' +
            '<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:2px;">' +
              '<span class="pill ' + pillClassForTone(tone) + '" style="font-size:11px;">' + esc(venue.headline_status || "STAGED") + '</span>' +
              '<span class="pill ' + (venue.live_order_capable ? "ok" : "warn") + '" style="font-size:11px;">' +
                (venue.live_order_capable ? "LIVE ORDER CAPABLE" : "PAPER / SHADOW ONLY") +
              '</span>' +
              classes.map(function (c) {
                return '<span class="pill" style="font-size:10.5px;">' + esc(String(c).toUpperCase()) + '</span>';
              }).join("") +
            '</div>' +
          '</div>' +
          (showDeepLink
            ? '<a href="' + esc(deepHref) + '" style="display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:0 14px;border-radius:10px;border:1px solid var(--edge,#272d24);background:var(--raise,#111410);color:var(--acid,#d6fb3e);font-size:13px;font-weight:600;white-space:nowrap;text-decoration:none;">' +
              'Open View &rarr;' +
            '</a>'
            : '') +
        '</div>' +

        '<div style="display:flex;flex-direction:column;gap:8px;">' +
          '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,#8d9686);">4-Layer Connectivity Diagnostics</span>' +
          layersHtml +
        '</div>' +

        '<div style="background:var(--raise,#111410);border:1px solid var(--line,#1f241d);border-radius:10px;padding:12px;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,140px),1fr));gap:8px 12px;font-size:12px;">' +
          '<div><div style="color:var(--muted,#8d9686);">Market Session</div><strong style="color:var(--text2,#c9d1c0);">' + esc(sessionTxt) + '</strong></div>' +
          '<div><div style="color:var(--muted,#8d9686);">Feed Freshness</div><strong style="color:var(--text2,#c9d1c0);">' + esc(fmtInt(tel.coins)) + ' coins · ' + esc(fmtAge(tel.feed_age_s)) + '</strong></div>' +
          '<div><div style="color:var(--muted,#8d9686);">Carry Clock</div><strong style="color:var(--text2,#c9d1c0);">' + esc(tel.carry_clock || "--") + '</strong></div>' +
          '<div><div style="color:var(--muted,#8d9686);">Fees (Taker / Maker)</div><strong class="mono" style="color:var(--text2,#c9d1c0);">' + esc(fmtFees(tel)) + '</strong>' +
            (tel.fee_verified === false
              ? ' <span style="color:var(--warn,#ffcf70);font-weight:700;font-size:10.5px;">UNVERIFIED</span>'
              : ' <span style="color:var(--acid,#d6fb3e);font-weight:700;font-size:10.5px;">VERIFIED</span>') +
          '</div>' +
          '<div><div style="color:var(--muted,#8d9686);">Latency</div><strong class="mono" style="color:var(--text2,#c9d1c0);">' + esc(latTxt) + '</strong></div>' +
          '<div><div style="color:var(--muted,#8d9686);">Clock Skew / Stops / Cap</div><strong class="mono" style="color:var(--text2,#c9d1c0);">' + esc(skewTxt) + ' · ' + esc(fmtInt(tel.resting_stops)) + ' stops · ' + esc(capTxt) + '</strong></div>' +
        '</div>' +

        (unvFields.length
          ? '<div style="font-size:12px;color:var(--warn,#ffcf70);background:var(--warn-bg,#2a2410);border:1px solid var(--edge,#272d24);border-radius:9px;padding:8px 12px;overflow-wrap:anywhere;">' +
              '<strong>Unverified profile fields:</strong> ' + esc(unvFields.join(", ")) +
            '</div>'
          : "") +

        '<div style="display:flex;flex-direction:column;gap:4px;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">' +
            '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,#8d9686);">Verified Python Modules on Disk</span>' +
            '<span class="mono" style="font-size:11.5px;color:var(--cyan,#38e8d6);">' + esc(fmtInt(venue.verified_loc_total)) + ' LOC total</span>' +
          '</div>' +
          modsHtml +
        '</div>' +

        '<div style="display:flex;flex-direction:column;gap:6px;">' +
          '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,#8d9686);">Active Risk Guardrails</span>' +
          guardsHtml +
        '</div>' +

        '<div style="background:var(--info-bg,#0f1a2a);border:1px solid var(--edge,#272d24);border-radius:10px;padding:12px;display:flex;flex-direction:column;gap:4px;">' +
          '<span style="font-size:11px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--info,#9cc3ff);">Next Promotion Step</span>' +
          '<span style="font-size:13px;color:var(--text,#e4e9dc);overflow-wrap:anywhere;">' + esc(venue.next_promotion_step || "Confirm account controls before promotion.") + '</span>' +
        '</div>' +
      '</aside>'
    );
  }

  /* ------------------------------------------------------------------ 5. Full Hub HTML Renderer */
  function renderVenueHub(payload, state) {
    const p = payload && typeof payload === "object" ? payload : {};
    const st = state && typeof state === "object" ? state : {};
    const allVenues = Array.isArray(p.venues) ? p.venues.filter(function (v) { return v && typeof v === "object" && v.id; }) : [];
    const activeFilter = String(st.filter || "ALL").toUpperCase();
    const visibleVenues = filterVenues(allVenues, activeFilter);

    let selectedVenue = null;
    if (st.selectedId) {
      selectedVenue = visibleVenues.find(function (v) { return v.id === st.selectedId; }) ||
        allVenues.find(function (v) { return v.id === st.selectedId; }) ||
        null;
    }
    if (!selectedVenue && visibleVenues.length) {
      selectedVenue = visibleVenues[0];
    }

    const chipsHtml = FILTER_CHIPS.map(function (c) {
      const count = filterVenues(allVenues, c.id).length;
      const isOn = activeFilter === c.id;
      return (
        '<button type="button" data-vh-filter="' + esc(c.id) + '" aria-pressed="' + (isOn ? "true" : "false") + '" ' +
        'class="' + (isOn ? "on" : "ghost") + '" ' +
        'style="min-height:44px;padding:0 14px;border-radius:999px;font-size:13px;font-weight:600;cursor:pointer;' +
        'background:' + (isOn ? "var(--acid,#d6fb3e)" : "var(--raise,#111410)") + ';' +
        'color:' + (isOn ? "var(--bg,#060706)" : "var(--text2,#c9d1c0)") + ';' +
        'border:1px solid ' + (isOn ? "var(--acid,#d6fb3e)" : "var(--edge,#272d24)") + ';">' +
          esc(c.label) + ' <span class="num" style="opacity:0.8;margin-left:4px;">(' + esc(fmtInt(count)) + ')</span>' +
        '</button>'
      );
    }).join("");

    const cardsHtml = visibleVenues.length
      ? visibleVenues.map(function (v) {
          return renderVenueCard(v, Boolean(selectedVenue && selectedVenue.id === v.id));
        }).join("")
      : '<div style="padding:20px;border-radius:12px;border:1px dashed var(--edge,#272d24);color:var(--muted,#8d9686);font-size:13px;">No venues match the active filter.</div>';

    return (
      '<div class="vh-root" data-vh="root" style="display:flex;flex-direction:column;gap:16px;width:100%;max-width:100%;min-width:0;box-sizing:border-box;">' +
        renderVenueStrip(p, allVenues) +
        renderArchitectureBanner(p.summary, allVenues) +
        '<div class="vh-filters chips" role="group" aria-label="Filter venues by tier" style="display:flex;flex-wrap:wrap;gap:8px;width:100%;">' +
          chipsHtml +
        '</div>' +
        '<div class="vh-layout" style="display:flex;flex-wrap:wrap;gap:16px;align-items:flex-start;width:100%;max-width:100%;min-width:0;">' +
          '<section aria-label="Connected venues" style="flex:1.55 1 460px;min-width:0;max-width:100%;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,270px),1fr));gap:12px;box-sizing:border-box;">' +
            cardsHtml +
          '</section>' +
          '<div style="flex:1 1 320px;min-width:0;max-width:100%;box-sizing:border-box;">' +
            renderInspector(selectedVenue, st) +
          '</div>' +
        '</div>' +
      '</div>'
    );
  }

  /* ------------------------------------------------------------------ 6. Interactive Mount Controller */
  function mountVenueHub(containerEl, payload, opts) {
    if (!containerEl || typeof containerEl !== "object") {
      throw new Error("mountVenueHub requires a container element");
    }

    const prevCtrl = MOUNT_REGISTRY.get(containerEl);
    if (prevCtrl && typeof prevCtrl.destroy === "function") {
      prevCtrl.destroy();
    }

    const o = opts && typeof opts === "object" ? opts : {};
    const rawFilter = o.onFilter;
    const rawSelect = o.onSelect;
    const filterCb = typeof rawFilter === "function" ? rawFilter : null;
    const selectCb = typeof rawSelect === "function" ? rawSelect : null;

    let currentPayload = payload;
    const initVenues = payload && Array.isArray(payload.venues) ? payload.venues : [];
    const state = {
      filter: String(o.filter || "ALL").toUpperCase(),
      selectedId: o.selectedId
        ? String(o.selectedId)
        : (initVenues.length && initVenues[0] && initVenues[0].id ? String(initVenues[0].id) : ""),
      theme: String(o.theme || "obsidian-acid"),
      edition: o.edition === undefined || o.edition === null ? "" : String(o.edition),
      viewer: o.viewer === true,
    };

    function rerender() {
      containerEl.innerHTML = renderVenueHub(currentPayload, state);
    }

    function applySelect(vid) {
      if (!vid) return;
      state.selectedId = String(vid);
      rerender();
      if (selectCb) selectCb(state.selectedId);
    }

    function applyFilter(fid) {
      if (!fid) return;
      state.filter = String(fid).toUpperCase();
      const vis = filterVenues(currentPayload && currentPayload.venues, state.filter);
      if (vis.length && !vis.some(function (v) { return v.id === state.selectedId; })) {
        state.selectedId = String(vis[0].id);
      }
      rerender();
      if (filterCb) filterCb(state.filter);
    }

    function handleClick(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;
      const filterVal = readDataAttr(target, "data-vh-filter");
      if (filterVal) {
        applyFilter(filterVal);
        return;
      }
      const selectVal = readDataAttr(target, "data-vh-select");
      if (selectVal) {
        applySelect(selectVal);
      }
    }

    function handleKeyDown(ev) {
      if (!ev || (ev.key !== "Enter" && ev.key !== " ")) return;
      const target = ev.target || null;
      if (!target) return;
      const selectVal = readDataAttr(target, "data-vh-select");
      if (selectVal) {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
        applySelect(selectVal);
      }
    }

    if (typeof containerEl.addEventListener === "function") {
      containerEl.addEventListener("click", handleClick);
      containerEl.addEventListener("keydown", handleKeyDown);
    }

    rerender();

    const controller = {
      selectVenue: function (id) {
        applySelect(id);
      },
      update: function (nextPayload) {
        currentPayload = nextPayload;
        const vis = filterVenues(currentPayload && currentPayload.venues, state.filter);
        if (vis.length && !vis.some(function (v) { return v.id === state.selectedId; })) {
          state.selectedId = String(vis[0].id);
        }
        rerender();
      },
      setState: function (patch) {
        if (patch && typeof patch === "object") {
          if (patch.filter !== undefined) state.filter = String(patch.filter).toUpperCase();
          if (patch.selectedId !== undefined) state.selectedId = String(patch.selectedId);
          if (patch.theme !== undefined) state.theme = String(patch.theme);
          if (patch.edition !== undefined) state.edition = String(patch.edition);
          if (patch.viewer !== undefined) state.viewer = patch.viewer === true;
        }
        rerender();
      },
      getState: function () {
        return Object.assign({}, state);
      },
      destroy: function () {
        if (typeof containerEl.removeEventListener === "function") {
          containerEl.removeEventListener("click", handleClick);
          containerEl.removeEventListener("keydown", handleKeyDown);
        }
        MOUNT_REGISTRY.delete(containerEl);
      },
    };

    MOUNT_REGISTRY.set(containerEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 7. Compact Overview Grid */
  function renderCompactVenueGrid(payload, liveDeskStatus, fwOpts) {
    const p = payload && typeof payload === "object" ? payload : {};
    const noLinks = fosEdition(fwOpts) === "terminal";
    const cardTag = noLinks ? "div" : "a";
    const hrefAttr = noLinks ? "" : ' href="#/treasury/venues"';
    const desk = liveDeskStatus && typeof liveDeskStatus === "object" ? liveDeskStatus : {};
    const venues = Array.isArray(p.venues)
      ? p.venues.filter(function (v) { return v && typeof v === "object" && v.id; })
      : [];

    if (!venues.length) {
      return (
        '<div class="vh-compact-empty" style="padding:14px;border-radius:10px;background:var(--raise,#111410);border:1px dashed var(--edge,#272d24);display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<span style="font-size:13px;color:var(--soft,#a3ad9b);">Venue connectivity snapshot not loaded yet.</span>' +
          (noLinks ? '' : '<a href="#/treasury/venues" style="color:var(--acid,#d6fb3e);font-size:13px;font-weight:600;min-height:44px;display:inline-flex;align-items:center;">Open Venue Hub &rarr;</a>') +
        '</div>'
      );
    }

    const cards = venues.map(function (v) {
      const tel = v.telemetry && typeof v.telemetry === "object" ? v.telemetry : {};
      const pipe = v.pipeline && typeof v.pipeline === "object" ? v.pipeline : {};
      let statusLabel = v.headline_status || "STAGED";
      let tone = normTone(v.status_tone);

      if (v.id === "hyperliquid_mainnet" && desk.mainnet_armed === true) {
        statusLabel = "ARMED · MAINNET PILOT";
        tone = "warn";
      } else if (v.id === "hyperliquid_testnet" && desk.live && desk.live.ok === false) {
        statusLabel = "TESTNET DEGRADED";
        tone = "warn";
      }

      const beacon = TONE_BEACON[tone];
      const dotsHtml = PIPELINE_LAYERS.map(function (L) {
        const layer = pipe[L.key] || {};
        const st = normLayerState(layer);
        const sty = LAYER_STYLE[st];
        const tip = L.title + ": " + st;
        return (
          '<span title="' + esc(tip) + '" style="display:inline-flex;align-items:center;gap:3px;font-size:10px;font-family:var(--mono,monospace);color:' + (st === "OFFLINE" ? "var(--muted,#8d9686)" : sty.fg) + ';">' +
            '<span aria-hidden="true" style="width:6px;height:6px;border-radius:50%;background:' + sty.bar + ';display:inline-block;"></span>' +
            esc(L.letter) +
          '</span>'
        );
      }).join('<span aria-hidden="true" style="color:var(--edge,#272d24);font-size:10px;">·</span>');

      const sessionLabel = tel.market_open === true ? "open" : (tel.market_open === false ? "closed" : "24/7");
      const feedLabel = tel.feed_fresh
        ? (toNum(tel.coins, 0) > 0 ? fmtInt(tel.coins) + " coins live" : "live feed")
        : (toNum(tel.coins, 0) > 0 ? fmtInt(tel.coins) + " stale" : "no feed");

      return (
        '<' + cardTag + hrefAttr + ' class="vh-compact-card" data-inspect-venue="' + esc(v.id) + '" ' +
        'style="background:var(--raise,#111410);border:1px solid var(--line,#1f241d);border-left:3px solid ' + beacon + ';border-radius:10px;padding:11px 12px;display:flex;flex-direction:column;gap:6px;text-decoration:none;color:var(--text,#e4e9dc);min-width:0;max-width:100%;box-sizing:border-box;min-height:44px;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;min-width:0;">' +
            '<span style="display:inline-flex;align-items:center;gap:6px;min-width:0;">' +
              '<span aria-hidden="true" style="width:7px;height:7px;border-radius:50%;background:' + beacon + ';flex:none;"></span>' +
              '<strong style="font-size:13px;color:var(--text,#e4e9dc);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + esc(v.label) + '</strong>' +
            '</span>' +
            '<span class="pill ' + pillClassForTone(tone) + '" style="font-size:10px;padding:2px 7px;flex:none;">' + esc(statusLabel) + '</span>' +
          '</div>' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
            '<span aria-label="Data Adapter Custody Execution layers" style="display:inline-flex;align-items:center;gap:4px;">' + dotsHtml + '</span>' +
            '<span style="font-size:11.5px;color:var(--soft,#a3ad9b);">' + esc(feedLabel) + ' · ' + esc(sessionLabel) + '</span>' +
          '</div>' +
        '</' + cardTag + '>'
      );
    }).join("");

    return (
      '<div class="vh-compact-wrap" style="display:flex;flex-direction:column;gap:10px;width:100%;max-width:100%;min-width:0;box-sizing:border-box;">' +
        '<div class="vh-compact-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,215px),1fr));gap:10px;width:100%;">' +
          cards +
        '</div>' +
        '<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;font-size:12px;color:var(--muted,#8d9686);">' +
          '<span>D·A·K·E = Data · Adapter · Keys/Custody · Execution</span>' +
          (noLinks ? '' : '<a href="#/treasury/venues" style="color:var(--acid,#d6fb3e);font-weight:600;min-height:44px;display:inline-flex;align-items:center;">Inspect all ' + esc(fmtInt(venues.length)) + ' venues &rarr;</a>') +
        '</div>' +
      '</div>'
    );
  }

  /* ------------------------------------------------------------------ UMD / Global Export */
  const ApexVenueHub = Object.freeze({
    version: "1.1.0",
    FILTER_CHIPS: FILTER_CHIPS,
    PIPELINE_LAYERS: PIPELINE_LAYERS,
    esc: esc,
    escapeHtml: esc,
    filterVenues: filterVenues,
    renderVenueHub: renderVenueHub,
    mountVenueHub: mountVenueHub,
    renderCompactVenueGrid: renderCompactVenueGrid,
  });

  if (typeof window !== "undefined" && window) {
    window.ApexVenueHub = ApexVenueHub;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexVenueHub = ApexVenueHub;
  }
  if (root && typeof root === "object") {
    root.ApexVenueHub = ApexVenueHub;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexVenueHub;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
