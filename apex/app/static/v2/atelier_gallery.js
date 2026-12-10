/* APEX Atelier Obsidian x Liquid-Glass Design System & Full-Estate Art Direction (window.ApexAtelier), Wave 59, v26.10.2.
   One renderer per workspace: a full-bleed editorial hero stage on every major page (Home, Strategies, Trading, Risk, Capital,
   Go-Live) and a compact art banner on the rest (War Room, Markets, System, Intafaced, Neural, Investor, Admin), the AURIX Home split
   hero (live equity sparkline + 2x2 art-backed quick actions), the full-bleed bento deck, the NOVA system-scan radar and mission
   timeline, MARATHON radial gauges, the rail edition pill and the rail vault card.
   Wave 56: the page's full-viewport architectural environment (envFor: command, alpha, execution, aegis, treasury, orbital) that every
   liquid-glass pane refracts, a floating frosted-glass dock with structured stat pills inside every art card, and the Trading
   execution, Capital custody and Risk Aegis art decks.
   Zero external dependencies, zero network fetches, zero external URLs, esc() on every dynamic value, zero inline on*= handlers,
   deterministic markup (no random ids, so an unchanged page never redraws), viewer-safe links, and strictly firewalled out of the
   APEX TERMINAL (licensed) edition: every renderer, and envFor, returns "" there. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root && typeof root === "object") root.ApexAtelier = api;
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this), function () {
  "use strict";

  const VERSION = "26.10.2";

  // 30 self-hosted artworks served at /static/art/*.png: 7 widescreen heroes (16:9), 11 editorial cards (4:3), 6 full-viewport
  // architectural environments (16:9, Wave 56) and 6 high-depth glass and scene plates (4:3, Wave 56).
  const ART = Object.freeze({
    envCommand: "/static/art/bg-env-command.png",
    envAlpha: "/static/art/bg-env-alpha.png",
    envExecution: "/static/art/bg-env-execution.png",
    envAegis: "/static/art/bg-env-aegis.png",
    envTreasury: "/static/art/bg-env-treasury.png",
    envOrbital: "/static/art/bg-env-orbital.png",
    glassCaustics: "/static/art/art-glass-caustics-card.png",
    venueMesh: "/static/art/art-venue-liquidity-mesh.png",
    custodyMonolith: "/static/art/art-capital-custody-monolith.png",
    basisPrism: "/static/art/art-alpha-basis-prism.png",
    mevCore: "/static/art/art-mev-quantum-core.png",
    aegisChamber: "/static/art/art-risk-aegis-chamber.png",
    heroHome: "/static/art/hero-home-horizon.png",
    heroStrategies: "/static/art/hero-strategies-constellation.png",
    heroTrading: "/static/art/hero-trading-execution.png",
    heroRisk: "/static/art/hero-risk-aegis.png",
    heroCapital: "/static/art/hero-capital-vault.png",
    heroGoLive: "/static/art/hero-golive-launch.png",
    hero: "/static/art/hero-command-obsidian.png",
    basisCarry: "/static/art/card-basis-carry.png",
    topProfitVault: "/static/art/card-top-profit-vault.png",
    optionsVol: "/static/art/card-options-vol.png",
    goldMonolith: "/static/art/card-gold-mt5-monolith.png",
    mevReactor: "/static/art/card-mev-flashloan-reactor.png",
    defiClmm: "/static/art/card-defi-clmm.png",
    predictionWeather: "/static/art/card-prediction-weather.png",
    globalOrbit: "/static/art/card-global-venues-orbit.png",
    warRoomRadar: "/static/art/card-war-room-radar.png",
    neuralTerrain: "/static/art/card-neural-radar-terrain.png",
    intafacedMm: "/static/art/card-intafaced-mm.png",
  });

  const ART_ASSETS = Object.freeze(Object.values(ART));

  // Wave 56: the six full-viewport environments (atelier_os.css draws body[data-at-env="<key>"]::before from these files).
  const ENVS = Object.freeze({
    command: ART.envCommand,
    alpha: ART.envAlpha,
    execution: ART.envExecution,
    aegis: ART.envAegis,
    treasury: ART.envTreasury,
    orbital: ART.envOrbital,
  });

  const RANGES = Object.freeze(["1D", "1W", "1M", "1Y", "ALL"]);
  const RANGE_MS = Object.freeze({ "1D": 864e5, "1W": 7 * 864e5, "1M": 30 * 864e5, "1Y": 365 * 864e5 });
  const STATE = { range: "ALL", curve: [] };

  function esc(s) {
    return String(s === undefined || s === null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function isFiniteNum(v) {
    return typeof v === "number" && isFinite(v);
  }

  function safeRoute(href, fallback) {
    const fb = typeof fallback === "string" && fallback.startsWith("#/") ? fallback : "#/home";
    if (typeof href !== "string") return fb;
    const trimmed = href.trim();
    if (!/^#\/[A-Za-z0-9_./-]*$/.test(trimmed)) return fb;
    return trimmed;
  }

  function pad2(n) {
    const x = Math.max(0, Math.round(Number(n) || 0));
    return x < 10 ? "0" + x : String(x);
  }

  function clampPct(v) {
    return Math.max(0, Math.min(100, Number(v) || 0));
  }

  function fmtUsd(v, signed) {
    if (!isFiniteNum(v)) return "—";
    const a = Math.abs(v);
    const body = a.toLocaleString("en-US", { minimumFractionDigits: a < 1000 ? 2 : 0, maximumFractionDigits: a < 1000 ? 2 : 0 });
    const sign = v < 0 ? "−" : (signed && v > 0 ? "+" : "");
    return sign + "$" + body;
  }

  function fmtPct(v, d) {
    return isFiniteNum(v) ? (v * 100).toFixed(d === undefined ? 1 : d) + "%" : "—";
  }

  function pickCount() {
    for (let i = 0; i < arguments.length; i++) {
      const v = arguments[i];
      if (isFiniteNum(v) && v >= 0) return Math.round(v);
    }
    return null;
  }

  function extractMetrics(srcObj, opts) {
    const o = srcObj && typeof srcObj === "object" ? srcObj : {};
    const fe = o.frontier_engines_v22_1 && typeof o.frontier_engines_v22_1 === "object" ? o.frontier_engines_v22_1 : {};
    const iw = o.intel_workbench && typeof o.intel_workbench === "object" ? o.intel_workbench : {};
    const isum = (o.intel_summary && typeof o.intel_summary === "object")
      ? o.intel_summary
      : (iw.intel_summary && typeof iw.intel_summary === "object" ? iw.intel_summary : {});

    const lr = o.live_rail_promotion_matrix || fe.live_rail_promotion_matrix || isum.live_rail_promotion_matrix || {};
    const lrSum = lr && typeof lr.summary === "object" ? lr.summary : lr;
    const lrAvail = lr && (lr.available === true || typeof lr.summary === "object" || isFiniteNum(lr.active_strategies_count));

    const lake = o.lake_full_utilization_suite || fe.lake_full_utilization_suite || isum.lake_full_utilization_suite || {};
    const lakeSum = lake && typeof lake.summary === "object" ? lake.summary : lake;
    const lakeAvail = lake && (lake.available === true || typeof lake.summary === "object" || isFiniteNum(lake.wired_domains_count) || isFiniteNum(lake.domains_covered_count));

    const fwd = o.forward_books_universal_ledger || fe.forward_books_universal_ledger || isum.forward_books_universal_ledger || {};
    const fwdSum = fwd && typeof fwd.summary === "object" ? fwd.summary : fwd;
    const fwdAvail = fwd && (fwd.available === true || typeof fwd.summary === "object" || isFiniteNum(fwd.scored_books_count) || isFiniteNum(fwd.books_scored_total));

    const fleet = o.fleet_live_audit || fe.fleet_live_audit || iw.fleet_live_audit || isum.fleet_live_audit || {};
    const rhp = fleet && typeof fleet.rust_hot_path === "object" ? fleet.rust_hot_path : {};

    const fl = o.flashloan_mev_suite || iw.flashloan_mev_suite || isum.flashloan_mev_suite || {};
    const radar = o.opportunity_radar_v2 || iw.opportunity_radar_v2 || isum.opportunity_radar_v2 || {};

    // Wave 57 honesty: preserve real 0 and return null (never invent 74/20/86) when telemetry is missing;
    // keep strategy count strictly separate from Rust N-API kernel count.
    const activeStrategies = lrAvail
      ? pickCount(lrSum.active_strategies_count, lr.active_strategies_count)
      : pickCount(o.active_strategies_count);
    const rustKernelsActive = pickCount(rhp.active_rust_kernels_count, fe.active_rust_kernels_count, o.active_rust_kernels_count, o.fleet_bots_count);
    const rustKernelsTotal = pickCount(rhp.total_kernels_count, fe.total_kernels_count, o.total_kernels_count, o.fleet_bots_total);

    const liveRails = lrAvail
      ? pickCount(lrSum.live_rails_total_count, lrSum.live_rails_count, lr.live_rails_total_count, lr.live_rails_count)
      : pickCount(o.live_rails_total);

    const lakeWired = lakeAvail
      ? pickCount(lakeSum.wired_domains_count, lakeSum.domains_covered_count, lake.domains_covered_count)
      : null;
    const lakeRealDisk = lakeAvail
      ? pickCount(lakeSum.domains_with_real_disk_data_count, lake.domains_with_real_disk_data_count)
      : null;
    const lakeTotal = lakeAvail
      ? pickCount(lakeSum.total_domains_count, lakeSum.total_lake_domains_with_evga_baseline, lake.total_lake_domains_with_evga_baseline)
      : null;
    const lakePct = (lakeWired !== null && lakeTotal !== null && lakeTotal > 0)
      ? Math.min(100, Math.round((lakeWired / lakeTotal) * 100))
      : null;

    const fwdScored = fwdAvail
      ? pickCount(fwdSum.scored_books_count, fwdSum.books_scored_total, fwd.books_scored_total)
      : null;
    const fwdTotal = fwdAvail
      ? pickCount(fwdSum.total_active_books_count, fwdSum.active_books_total, fwd.active_books_total)
      : null;

    const vectorsCount = pickCount(fl.vectors_count);
    const gatesPassed = pickCount(fl.safety_gates_passed);
    const gatesTotal = pickCount(fl.safety_gates_total);

    const radarVectors = Array.isArray(radar.vectors)
      ? radar.vectors.length
      : pickCount(radar.vector_count);

    const opt = opts && typeof opts === "object" ? opts : {};
    return {
      activeStrategies,
      rustKernelsActive,
      rustKernelsTotal,
      liveRails,
      lakeWired,
      lakeRealDisk,
      lakeTotal,
      lakePct,
      fwdScored,
      fwdTotal,
      vectorsCount,
      gatesPassed,
      gatesTotal,
      radarVectors,
      mainnetArmed: Boolean(opt.mainnetArmed),
      mainnetStatusKnown: opt.mainnetStatusKnown !== false,
      viewer: Boolean(opt.viewer),
      edition: String(opt.edition || "prime").toLowerCase(),
    };
  }

  function isTerminal(opts) {
    return String((opts && opts.edition) || "prime").toLowerCase() === "terminal";
  }

  /* ------------------------------------------------------------------------------------------ small building blocks */
  const ICONS = Object.freeze({
    vault: '<path d="M4 7.5 12 3l8 4.5v9L12 21l-8-4.5Z"/><path d="M12 12v9M4 7.5l8 4.5 8-4.5"/>',
    bolt: '<path d="M13 2 4.5 13.5H11L10 22l8.5-11.5H12Z"/>',
    probe: '<circle cx="12" cy="12" r="2.4"/><path d="M7.8 7.8a6 6 0 0 0 0 8.4M16.2 7.8a6 6 0 0 1 0 8.4M5 5a10 10 0 0 0 0 14M19 5a10 10 0 0 1 0 14"/>',
    shield: '<path d="M12 2.5 4.5 5.5v6c0 4.9 3.2 8.8 7.5 10 4.3-1.2 7.5-5.1 7.5-10v-6Z"/><path d="m8.8 12 2.3 2.3 4.2-4.6"/>',
    investor: '<rect x="3.5" y="6" width="17" height="13" rx="2"/><path d="M8.5 6V4.5h7V6M3.5 11.5h17"/>',
    arrow: '<path d="M7 17 17 7M9 7h8v8"/>',
    lens: '<circle cx="12" cy="12" r="8.5"/><circle cx="12" cy="12" r="3.2"/><path d="M12 3.5v3M12 17.5v3M3.5 12h3M17.5 12h3"/>',
  });

  function svgIcon(name, cls) {
    return '<svg class="' + esc(cls || "at-ico") + '" viewBox="0 0 24 24" aria-hidden="true">' + (ICONS[name] || "") + "</svg>";
  }

  function artImg(src, alt, cls) {
    return '<img class="' + esc(cls) + '" src="' + esc(src) + '" alt="' + esc(alt) + '" decoding="async" loading="eager" draggable="false">';
  }

  function eyebrow(text, live) {
    return '<span class="at-eyebrow">' + (live ? '<span class="at-pulse-dot" aria-hidden="true"></span>' : "") + esc(text) + "</span>";
  }

  function display(main, accent, tag) {
    const t = tag || "h2";
    return "<" + t + ' class="at-display">' + esc(main) + (accent ? '<span class="at-display-accent">' + esc(accent) + "</span>" : "") + "</" + t + ">";
  }

  function btn(href, label, kind, fallback) {
    const h = safeRoute(href, fallback || "#/home");
    return '<a class="at-btn ' + (kind === "sage" ? "is-sage" : "is-glass") + '" href="' + esc(h) + '" data-at-route="' + esc(h) + '">'
      + esc(label) + (kind === "sage" ? ' <span aria-hidden="true">&#8599;</span>' : "") + "</a>";
  }

  function teleTile(num, lbl, sub, tone) {
    return '<div class="at-tele' + (tone ? " is-" + esc(tone) : "") + '">'
      + '<span class="at-tele-num">' + esc(num) + "</span>"
      + '<span class="at-tele-copy"><span class="at-tele-lbl">' + esc(lbl) + "</span>"
      + (sub ? '<span class="at-tele-sub">' + esc(sub) + "</span>" : "")
      + "</span></div>";
  }

  function chip(text, tone) {
    return '<span class="at-chip' + (tone ? " is-" + esc(tone) : "") + '">' + esc(text) + "</span>";
  }

  /* ------------------------------------------------------------------------------------------ SVG instruments */
  function renderRadarSvg(vectorCount) {
    const vc = esc(String(vectorCount || 10));
    return '<svg class="at-radar-svg" viewBox="0 0 220 144" role="img" aria-label="APEX live ' + vc + '-vector concentric opportunity radar">'
      + "<defs>"
      + '<radialGradient id="atRadarGlow" cx="50%" cy="50%" r="50%">'
      + '<stop offset="0%" stop-color="#b7f0b1" stop-opacity="0.30"/>'
      + '<stop offset="100%" stop-color="#b7f0b1" stop-opacity="0"/>'
      + "</radialGradient>"
      + '<linearGradient id="atSweepGrad" x1="0%" y1="0%" x2="100%" y2="100%">'
      + '<stop offset="0%" stop-color="#d6f8d2" stop-opacity="0.42"/>'
      + '<stop offset="100%" stop-color="#8ee89c" stop-opacity="0.02"/>'
      + "</linearGradient>"
      + "</defs>"
      + '<circle cx="110" cy="72" r="64" fill="url(#atRadarGlow)"/>'
      + '<circle cx="110" cy="72" r="64" fill="none" stroke="rgba(183,240,177,0.20)" stroke-width="0.8"/>'
      + '<circle cx="110" cy="72" r="48" fill="none" stroke="rgba(183,240,177,0.22)" stroke-width="0.8" stroke-dasharray="2 4"/>'
      + '<circle cx="110" cy="72" r="32" fill="none" stroke="rgba(183,240,177,0.28)" stroke-width="0.8"/>'
      + '<circle cx="110" cy="72" r="16" fill="none" stroke="rgba(183,240,177,0.36)" stroke-width="0.8"/>'
      + '<line x1="40" y1="72" x2="180" y2="72" stroke="rgba(214,248,210,0.10)" stroke-width="0.8"/>'
      + '<line x1="110" y1="6" x2="110" y2="138" stroke="rgba(214,248,210,0.10)" stroke-width="0.8"/>'
      + '<g class="at-radar-sweep">'
      + '<path d="M110 72 L110 8 A64 64 0 0 1 165 39 Z" fill="url(#atSweepGrad)"/>'
      + '<line x1="110" y1="72" x2="110" y2="8" stroke="#d6f8d2" stroke-width="1.2" stroke-opacity="0.78"/>'
      + "</g>"
      + '<circle class="at-radar-blip" cx="146" cy="46" r="2.8" fill="#d6f8d2"/>'
      + '<circle class="at-radar-blip" cx="80" cy="50" r="2.3" fill="#8ee89c"/>'
      + '<circle class="at-radar-blip" cx="138" cy="98" r="2.5" fill="#e3c896"/>'
      + '<circle class="at-radar-blip" cx="74" cy="94" r="2" fill="#b7f0b1"/>'
      + '<circle class="at-radar-blip" cx="122" cy="34" r="1.8" fill="#b7f0b1"/>'
      + '<circle cx="110" cy="72" r="3" fill="#f5f7f5"/>'
      + "</svg>";
  }

  function renderOrbitalRingSvg(pctVal) {
    const pct = isFiniteNum(pctVal) ? Math.max(0, Math.min(100, Math.round(pctVal))) : 0;
    const r = 13;
    const c = 2 * Math.PI * r;
    const offset = c * (1 - pct / 100);
    return '<svg class="at-orbit-ring" viewBox="0 0 34 34" aria-hidden="true">'
      + '<circle cx="17" cy="17" r="' + r + '" fill="none" stroke="rgba(214,248,210,0.14)" stroke-width="2.4"/>'
      + '<circle cx="17" cy="17" r="' + r + '" fill="none" stroke="#b7f0b1" stroke-width="2.4" stroke-linecap="round"'
      + ' stroke-dasharray="' + c.toFixed(2) + '" stroke-dashoffset="' + offset.toFixed(2) + '"'
      + ' transform="rotate(-90 17 17)"/>'
      + "</svg>";
  }

  // MARATHON radial gauge. pct null = no reading (an empty ring, never a made-up fill). tone: sage | gold | coral.
  function gaugeSvg(key, pct, tone) {
    const id = "atGauge-" + String(key).replace(/[^a-z0-9-]/gi, "");
    const r = 50;
    const c = 2 * Math.PI * r;
    const has = isFiniteNum(pct);
    const p = has ? clampPct(pct) : 0;
    const stops = tone === "coral" ? ["#ffb3a7", "#ff6b6b"] : tone === "gold" ? ["#f5e2ba", "#e3c896"] : ["#e2fbdc", "#8ee89c"];
    return '<svg class="at-gauge at-gauge--' + esc(tone || "sage") + '" viewBox="0 0 120 120" aria-hidden="true">'
      + '<defs><linearGradient id="' + esc(id) + '" x1="0%" y1="0%" x2="100%" y2="100%">'
      + '<stop offset="0%" stop-color="' + stops[0] + '"/><stop offset="100%" stop-color="' + stops[1] + '"/></linearGradient></defs>'
      + '<circle class="at-gauge-track" cx="60" cy="60" r="' + r + '" fill="none" stroke-width="7"/>'
      + '<circle class="at-gauge-tick" cx="60" cy="60" r="' + (r - 11) + '" fill="none" stroke-width="1" stroke-dasharray="1 5.2"/>'
      + (has && p > 0
        ? '<circle class="at-gauge-arc" cx="60" cy="60" r="' + r + '" fill="none" stroke="url(#' + esc(id) + ')" stroke-width="7" stroke-linecap="round"'
          + ' stroke-dasharray="' + c.toFixed(2) + '" stroke-dashoffset="' + (c * (1 - p / 100)).toFixed(2) + '" transform="rotate(-90 60 60)"/>'
        : "")
      + "</svg>";
  }

  function gaugeCard(g) {
    return '<div class="at-gauge-card" data-w55-gauge="' + esc(g.key) + '">'
      + '<div class="at-gauge-wrap">' + gaugeSvg(g.key, g.pct, g.tone)
      + '<div class="at-gauge-center"><span class="at-gauge-val">' + esc(g.value) + "</span>"
      + (g.unit ? '<span class="at-gauge-unit">' + esc(g.unit) + "</span>" : "") + "</div></div>"
      + '<div class="at-gauge-copy"><span class="at-gauge-lbl">' + esc(g.label) + "</span>"
      + '<span class="at-gauge-sub">' + esc(g.sub) + "</span></div>"
      + "</div>";
  }

  function normCurve(curve) {
    if (!Array.isArray(curve)) return [];
    const out = [];
    for (const p of curve) {
      if (!Array.isArray(p) || p.length < 2) continue;
      let t = Number(p[0]);
      const v = Number(p[1]);
      if (!isFinite(t) || !isFinite(v)) continue;
      if (t > 0 && t < 1e11) t *= 1000;                      // seconds -> ms
      out.push([t, v]);
    }
    out.sort(function (a, b) { return a[0] - b[0]; });
    return out;
  }

  function windowCurve(curve, range) {
    const pts = normCurve(curve);
    if (range === "ALL" || !RANGE_MS[range] || pts.length < 2) return pts;
    const end = pts[pts.length - 1][0];
    return pts.filter(function (p) { return p[0] >= end - RANGE_MS[range]; });
  }

  // Live luminous-sage sparkline of the account's own P&L curve. Fewer than 2 points in the window: a calm flat baseline and
  // an honest note, never an invented shape.
  function sparkSvg(curve, range) {
    const pts = windowCurve(curve, range);
    const W = 320, H = 96, PAD = 6;
    let body;
    if (pts.length < 2) {
      body = '<line x1="0" y1="' + (H / 2) + '" x2="' + W + '" y2="' + (H / 2) + '" class="at-spark-flat"/>';
      return '<svg class="at-spark-svg" viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="none" role="img" aria-label="No P&amp;L history in this window yet">' + body + "</svg>";
    }
    const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
    let lo = Infinity, hi = -Infinity;
    for (const p of pts) { if (p[1] < lo) lo = p[1]; if (p[1] > hi) hi = p[1]; }
    if (hi - lo < 1e-9) { hi += 1; lo -= 1; }
    const x = function (t) { return t1 > t0 ? ((t - t0) / (t1 - t0)) * W : 0; };
    const y = function (v) { return PAD + (1 - (v - lo) / (hi - lo)) * (H - 2 * PAD); };
    const line = pts.map(function (p, i) { return (i ? "L" : "M") + x(p[0]).toFixed(1) + " " + y(p[1]).toFixed(1); }).join(" ");
    const last = pts[pts.length - 1];
    const up = last[1] >= pts[0][1];
    body = "<defs>"
      + '<linearGradient id="atSparkFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#b7f0b1" stop-opacity="0.32"/><stop offset="100%" stop-color="#b7f0b1" stop-opacity="0"/></linearGradient>'
      + '<linearGradient id="atSparkLine" x1="0" y1="0" x2="1" y2="0"><stop offset="0%" stop-color="#8ee89c"/><stop offset="100%" stop-color="#e2fbdc"/></linearGradient>'
      + "</defs>"
      + '<path class="at-spark-area" d="' + line + " L" + W + " " + H + " L0 " + H + ' Z" fill="url(#atSparkFill)"/>'
      + '<path class="at-spark-line' + (up ? "" : " is-down") + '" d="' + line + '" fill="none" stroke="url(#atSparkLine)" stroke-width="2" vector-effect="non-scaling-stroke"/>';
    return '<svg class="at-spark-svg" viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="none" role="img" aria-label="P&amp;L curve, ' + esc(range) + '">' + body + "</svg>"
      + '<span class="at-spark-dot" style="--x:' + (x(last[0]) / W * 100).toFixed(2) + '%;--y:' + (y(last[1]) / H * 100).toFixed(2) + '%" aria-hidden="true"></span>';
  }

  /* ------------------------------------------------------------------------------------------ shell: pill nav, rail pill, vault */
  function renderTopPillNavHtml(routeObj, opts) {
    const R = routeObj && typeof routeObj === "object" ? routeObj : { sec: "home", tab: "launch" };
    const opt = opts && typeof opts === "object" ? opts : {};
    const edition = String(opt.edition || "prime").toLowerCase();
    const viewer = Boolean(opt.viewer);
    const link = function (it, fb) {
      return '<a class="at-pill-link' + (it.match ? " on" : "") + '" href="' + esc(safeRoute(it.href, fb)) + '"'
        + (it.match ? ' aria-current="page"' : "") + (it.title ? ' title="' + esc(it.title) + '"' : "") + ">"
        + '<span class="at-pill-dot" aria-hidden="true"></span>'
        + "<span>" + esc(it.label) + "</span></a>";
    };

    // The edition's own primary workspaces, as the shell hands them (app.js: edition studio nav + Go-Live for the owner).
    if (Array.isArray(opt.items) && opt.items.length) {
      const fb = edition === "terminal" ? "#/licensed" : "#/home";
      const brand = edition === "terminal" ? '<span class="at-pill-brand">TERMINAL</span>' : "";
      return brand + opt.items.slice(0, 7).map(function (it) {
        return link({ label: String(it.label || ""), href: it.href, match: Boolean(it.on), title: it.title }, fb);
      }).join("");
    }

    if (edition === "terminal") {
      const items = [
        { label: "Terminal", href: "#/licensed", match: R.sec === "licensed" && R.tab === "overview" },
        { label: "Charts", href: "#/terminal", match: R.sec === "terminal" },
        { label: "Algos", href: "#/licensed/algos", match: R.sec === "licensed" && R.tab === "algos" },
        { label: "Markets", href: "#/markets/moving", match: R.sec === "markets" || R.sec === "coin" },
        { label: "Research", href: "#/licensed/research", match: R.sec === "licensed" && R.tab === "research" },
      ];
      return '<span class="at-pill-brand">APEX TERMINAL</span>' + items.map(function (it) { return link(it, "#/licensed"); }).join("");
    }

    const items = [
      { label: "Home", href: "#/home", match: R.sec === "home" },
      { label: "Trading", href: "#/trade/positions", match: R.sec === "trade" || R.sec === "terminal" || R.sec === "markets" || R.sec === "coin" },
      { label: "Strategies", href: "#/strategies/stacks", match: R.sec === "strategies" },
      { label: "Risk", href: "#/risk/limits", match: R.sec === "risk" },
      { label: "Capital", href: viewer ? "#/treasury/licensing" : "#/treasury/venues", match: R.sec === "treasury" && R.tab !== "golive" },
    ];
    if (!viewer) items.push({ label: "Go-Live", href: "#/treasury/golive", match: R.sec === "treasury" && R.tab === "golive" });
    return items.map(function (it) { return link(it, "#/home"); }).join("");
  }

  // The rail's edition switch: one 36px three-segment liquid-glass pill. A view-only link sees PRIME and TERMINAL only;
  // a server-locked TERMINAL seat sees TERM only.
  function renderRailEditionPillHtml(activeId, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const viewer = Boolean(o.viewer);
    const lockedTerminal = String(o.editionLock || "").toLowerCase() === "terminal";
    const raw = String(activeId || "prime").toLowerCase();
    const active = lockedTerminal ? "terminal" : (viewer ? (raw === "prime" ? "prime" : "terminal") : (["prime", "intafaced", "terminal"].indexOf(raw) >= 0 ? raw : "prime"));
    const all = [
      { id: "prime", label: "PRIME", title: "APEX PRIME · full internal fund OS" },
      { id: "intafaced", label: "MM", title: "APEX INTAFACED · in-house MM & Intafaced desk" },
      { id: "terminal", label: "TERM", title: "APEX TERMINAL · commercial licensed terminal" },
    ];
    if (lockedTerminal) {
      return '<div class="at-rail-ed" role="group" aria-label="APEX edition (licensed seat)" data-at-edition-pill="1" data-edition="terminal" data-edition-locked="terminal" style="--at-ed-n:1">'
        + '<span class="at-rail-ed-opt is-on" data-edition="terminal" aria-current="true" title="APEX TERMINAL · commercial licensed terminal">TERM</span>'
        + "</div>";
    }
    const ids = viewer ? all.filter(function (e) { return e.id !== "intafaced"; }) : all;
    return '<div class="at-rail-ed" role="group" aria-label="APEX edition" data-at-edition-pill="1" data-edition="' + esc(active) + '" style="--at-ed-n:' + ids.length + '">'
      + ids.map(function (e) {
        const on = e.id === active;
        return '<button type="button" class="at-rail-ed-opt' + (on ? " is-on" : "") + '" data-edition="' + esc(e.id) + '" data-set-edition="' + esc(e.id) + '" aria-pressed="' + (on ? "true" : "false") + '" title="' + esc(e.title) + '">' + esc(e.label) + "</button>";
      }).join("")
      + "</div>";
  }

  // AURIX bottom-left miniature vault card. Owner: the Go-Live hub. View-only link: the investor room. Licensed edition: nothing.
  function renderRailVaultHtml(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    if (isTerminal(o)) return "";
    const viewer = Boolean(o.viewer);
    const armed = Boolean(o.mainnetArmed);
    const href = safeRoute(viewer ? "#/treasury/licensing" : "#/treasury/golive", "#/home");
    const kicker = viewer ? "APEX PRIME" : "HL MAINNET";
    const title = viewer ? "Investor Room" : (armed ? "HL Armed · 7 Rails Off" : "7 Fleet Rails Disarmed");
    const state = viewer ? "READ-ONLY" : (armed ? "HL ARMED · FLEET DISARMED" : "DISARMED");
    return '<a class="at-vault' + (armed && !viewer ? " is-armed" : "") + '" href="' + esc(href) + '" data-w55-rail-vault="1" aria-label="' + esc(kicker + " · " + title + " · " + state) + '">'
      + artImg(ART.custodyMonolith, "", "at-vault-art")
      + '<span class="at-vault-scrim" aria-hidden="true"></span>'
      + '<span class="at-vault-copy"><span class="at-vault-k">' + esc(kicker) + "</span>"
      + '<strong class="at-vault-t">' + esc(title) + "</strong>"
      + '<span class="at-vault-state"><span class="at-vault-dot" aria-hidden="true"></span>' + esc(state) + "</span></span>"
      + '<span class="at-vault-arrow" aria-hidden="true">' + svgIcon("arrow", "at-ico") + "</span>"
      + "</a>";
  }

  /* ------------------------------------------------------------------------------------------ hero stage */
  // One full-bleed editorial stage: art fills the stage and fades into obsidian; light architectural display type on the left;
  // a floating telemetry stack on the right. compact: a calm banner (no telemetry stack, chips instead).
  function stage(cfg) {
    const compact = Boolean(cfg.compact);
    const cls = "at-stage at-stage--" + esc(cfg.key) + (compact ? " is-compact" : "");
    const side = !compact && cfg.tiles && cfg.tiles.length
      ? '<div class="at-stage-side" aria-label="Live telemetry">' + cfg.tiles.join("") + "</div>"
      : "";
    const chips = cfg.chips && cfg.chips.length ? '<div class="at-chip-row">' + cfg.chips.join("") + "</div>" : "";
    const actions = cfg.actions && cfg.actions.length ? '<div class="at-actions">' + cfg.actions.join("") + "</div>" : "";
    return '<section class="' + cls + '" data-w55-stage="' + esc(cfg.key) + '"' + (cfg.attrs || "") + ' aria-label="' + esc(cfg.aria || cfg.eyebrow) + '">'
      + artImg(cfg.art, cfg.alt, "at-stage-art")
      + '<div class="at-stage-scrim" aria-hidden="true"></div>'
      + '<div class="at-stage-body">'
      +   '<div class="at-stage-copy">'
      +     eyebrow(cfg.eyebrow, cfg.live)
      +     display(cfg.title, cfg.accent)
      +     (cfg.lede ? '<p class="at-lede">' + esc(cfg.lede) + "</p>" : "")
      +     chips + actions + (cfg.extra || "")
      +   "</div>"
      +   side
      +   (cfg.foot ? '<div class="at-stage-foot">' + cfg.foot + "</div>" : "")
      + "</div>"
      + "</section>";
  }

  /* ------------------------------------------------------------------------------------------ Home */
  function renderEquityCardHtml(eqIn, opts) {
    const eq = eqIn && typeof eqIn === "object" ? eqIn : {};
    const range = RANGES.indexOf(STATE.range) >= 0 ? STATE.range : "ALL";
    STATE.curve = Array.isArray(eq.curve) ? eq.curve : [];
    const ok = Boolean(eq.ok);
    const hide = Boolean(eq.hide);
    const val = !ok ? "—" : hide ? "$••••" : fmtUsd(eq.equity);
    const pnl = isFiniteNum(eq.pnl) ? eq.pnl : null;
    const tone = pnl === null ? "" : pnl > 0 ? "up" : pnl < 0 ? "down" : "";
    const pnlTxt = pnl === null ? "—" : (hide ? (pnl >= 0 ? "+$••••" : "−$••••") : fmtUsd(pnl, true));
    const day = isFiniteNum(eq.day) ? eq.day : null;
    const label = String(eq.label || "Account");
    const status = !ok ? String(eq.status || "Not connected yet") : String(eq.since || "Since the count began");
    // Wave 56: the lens badge names the money being watched (the book when known); a hollow dot until the account answers.
    const lens = String(eq.src || eq.badge || "Account");
    return '<section class="at-equity" data-w55-equity="1" data-w56-glass="equity" aria-label="' + esc(label) + ' value and P&amp;L">'
      + '<div class="at-equity-head">' + eyebrow(label, ok)
      + '<span class="at-equity-src at-equity-lens' + (ok ? " is-live" : "") + '" data-w56-lens="1" title="' + esc(lens) + '">'
      + svgIcon("lens", "at-ico") + "<span>" + esc(lens) + "</span></span></div>"
      + (ok
        ? '<div class="at-equity-val' + (hide ? " is-hidden" : "") + '">' + esc(val) + "</div>"
          + '<div class="at-equity-delta">'
          +   '<span class="at-delta' + (tone ? " is-" + tone : "") + '">' + esc(pnlTxt) + "</span>"
          +   '<span class="at-equity-note">' + esc(status) + "</span>"
          +   (day !== null ? '<span class="at-equity-day">24 h ' + esc(hide ? "••••" : fmtUsd(day, true)) + "</span>" : "")
          + "</div>"
        : '<div class="at-equity-val is-empty">No reading yet</div>'
          + '<div class="at-equity-delta"><span class="at-equity-note">' + esc(status) + "</span></div>"
          + (eq.connectHref ? '<a class="at-equity-link" href="' + esc(safeRoute(eq.connectHref, "#/home")) + '">' + esc(String(eq.connectLabel || "Connect the account")) + " &#8250;</a>" : ""))
      + '<div class="at-spark at-spark-well" data-at-spark="1">' + sparkSvg(STATE.curve, range) + "</div>"
      + '<div class="at-range" role="group" aria-label="Curve window">'
      + RANGES.map(function (r) {
        return '<button type="button" class="at-range-opt" data-at-range="' + r + '" aria-pressed="' + (r === range ? "true" : "false") + '">' + r + "</button>";
      }).join("")
      + "</div>"
      + "</section>";
  }

  function renderQuickPadHtml(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const viewer = Boolean(o.viewer);
    const armed = Boolean(o.mainnetArmed);
    // Wave 56: every quick action carries its own atmospheric artwork behind a frosted smoked-glass veil, a thick-glass icon lens
    // and a micro status tag (the posture tag reads the same armed flag as the rest of the page; nothing is invented).
    const items = [
      { id: "top_profit", icon: "vault", label: "Top Profit", sub: "7 OOS winners", href: "#/strategies/stacks", art: ART.topProfitVault, tag: "Alpha" },
      { id: "mev_fleet", icon: "bolt", label: "MEV Fleet", sub: "$0 principal", href: "#/home/neural", art: ART.mevCore, tag: "Zero-cap" },
      viewer
        ? { id: "investor_room", icon: "investor", label: "Investor Room", sub: "Read-only pack", href: "#/treasury/licensing", art: ART.heroCapital, tag: "Read-only" }
        : { id: "mainnet_probe", icon: "probe", label: "Mainnet Probe", sub: armed ? "HL armed · 7 fleet rails disarmed" : "HL disarmed · 7 fleet rails disarmed", href: "#/treasury/golive", art: ART.globalOrbit,
          tag: armed ? "Armed" : "Disarmed", tone: armed ? "coral" : "" },
      { id: "risk_aegis", icon: "shield", label: "Risk Aegis", sub: "HALT · FLATTEN", href: "#/risk/limits", art: ART.aegisChamber, tag: "Fail-closed" },
    ];
    return '<nav class="at-quick" aria-label="Quick actions" data-w55-quick="1">'
      + items.map(function (it) {
        const h = safeRoute(it.href, "#/home");
        return '<a class="at-quick-btn' + (it.tone ? " is-" + esc(it.tone) : "") + '" href="' + esc(h) + '" data-at-route="' + esc(h) + '" data-w56-quick="' + esc(it.id) + '">'
          + artImg(it.art, "", "at-quick-art")
          + '<span class="at-quick-veil" aria-hidden="true"></span>'
          + '<span class="at-quick-top"><span class="at-quick-ico">' + svgIcon(it.icon, "at-ico") + "</span>"
          + '<span class="at-quick-tag"><span class="at-quick-tag-dot" aria-hidden="true"></span>' + esc(it.tag) + "</span></span>"
          + '<span class="at-quick-l">' + esc(it.label) + "</span>"
          + '<span class="at-quick-s">' + esc(it.sub) + "</span>"
          + "</a>";
      }).join("")
      + "</nav>";
  }

  function renderHeroHtml(srcObj, opts) {
    const m = extractMetrics(srcObj, opts);
    if (m.edition === "terminal") return "";
    const o = opts && typeof opts === "object" ? opts : {};
    const live = o.live && typeof o.live === "object" ? o.live : {};
    const titlePrefix = m.edition === "intafaced" ? "APEX INTAFACED" : "APEX PRIME";
    const secondary = m.viewer ? btn("#/treasury/licensing", "Investor Room", "glass") : btn("#/treasury/golive", "Live Launch Hub", "glass");
    const kpis = [
      [m.activeStrategies !== null ? String(m.activeStrategies) : "—", "Active Strategies"],
      [m.rustKernelsActive !== null && m.rustKernelsTotal !== null ? (m.rustKernelsActive + "/" + m.rustKernelsTotal) : (m.liveRails !== null ? pad2(m.liveRails) : "—"), m.rustKernelsActive !== null && m.rustKernelsTotal !== null ? "Rust Kernels" : "Fleet Rails (Off)"],
      [m.lakeWired !== null && m.lakeTotal !== null ? (m.lakeWired + "/" + m.lakeTotal) : "—", "Data Lake"],
      [m.fwdScored !== null && m.fwdTotal !== null ? (m.fwdScored + "/" + m.fwdTotal) : "—", "Forward Books"],
    ];
    const posture = !m.mainnetStatusKnown
      ? "HL STATUS UNVERIFIED · 7 FLEET RAILS DISARMED"
      : (m.mainnetArmed ? "HL MAINNET ARMED · 7 FLEET RAILS DISARMED" : "HL MAINNET DISARMED · ZERO TESTNET");
    const hero = stage({
      key: "home",
      attrs: ' data-w54-atelier-hero="1"',
      art: ART.heroHome,
      alt: "Obsidian monolith in a vertical sage light beam splitting a dark horizon",
      eyebrow: "System status · Paper + Live Mainnet only",
      live: true,
      title: titlePrefix,
      accent: "Rewriting institutional execution.",
      lede: "Multi-venue alpha, zero-principal Rust MEV and fail-closed risk governance — Paper ($0) and Live Mainnet micro-canary ($15–$50 an order) across all 7 real rails.",
      actions: [btn("#/strategies/stacks", "Explore Top Profit", "sage"), secondary],
      foot: '<div class="at-kpi-row">'
        + kpis.map(function (k) { return '<div class="at-kpi"><span class="at-kpi-num">' + esc(k[0]) + '</span><span class="at-kpi-lbl">' + esc(k[1]) + "</span></div>"; }).join("")
        + '<div class="at-kpi at-kpi--posture' + (m.mainnetArmed ? " is-armed" : "") + '"><span class="at-kpi-lbl">Posture</span><span class="at-kpi-state">' + esc(posture) + "</span></div>"
        + "</div>",
      aria: "APEX Prime command showcase",
    });
    return '<div class="at-home" data-w55-home="1">'
      + '<div class="at-home-hero">' + hero + "</div>"
      + '<div class="at-home-side">' + renderEquityCardHtml(live.equity, o) + renderQuickPadHtml(o) + "</div>"
      + "</div>";
  }

  // Wave 56: a metric line ("OOS SR +9.88 · 0.2% DD") becomes structured stat pills; the first one leads. The pills carry the same
  // facts as the line (space-separated for a screen reader), never new ones.
  function statPills(metric) {
    const parts = String(metric === undefined || metric === null ? "" : metric).split(" · ").map(function (s) { return s.trim(); }).filter(Boolean).slice(0, 4);
    return parts.map(function (p, i) { return '<span class="at-dock-pill' + (i === 0 ? " is-lead" : "") + '">' + esc(p) + "</span>"; }).join(" ");
  }

  // The floating liquid-glass dock: title, stat pills, optional micro chips and the glowing circular action arrow.
  function artDock(title, metric, chips) {
    return '<span class="at-art-dock" data-w56-dock="1">'
      +   '<span class="at-art-card-foot">'
      +     '<span class="at-art-card-title">' + esc(title) + "</span>"
      +     '<span class="at-art-card-metric at-dock-pills">' + statPills(metric) + "</span>"
      +     (chips && chips.length
        ? '<span class="at-dock-chips">' + chips.map(function (x, i) { return '<span class="at-dock-chip" style="--i:' + i + '">' + esc(x) + "</span>"; }).join(" ") + "</span>"
        : "")
      +   "</span>"
      +   '<span class="at-art-card-arrow" aria-hidden="true">' + svgIcon("arrow", "at-ico") + "</span>"
      + "</span>";
  }

  function artEyebrow(text) {
    return '<span class="at-art-card-eyebrow at-art-eyebrow-pill"><span class="at-pulse-dot" aria-hidden="true"></span>' + esc(text) + "</span>";
  }

  function artCard(c) {
    const h = safeRoute(c.href, "#/home");
    return '<a class="at-art-card' + (c.cls ? " " + c.cls : "") + '" href="' + esc(h) + '" data-at-route="' + esc(h) + '" data-w56-art-card="1"' + (c.attrs || "") + ">"
      + artImg(c.art, c.alt, "at-art-card-img")
      + '<span class="at-art-card-scrim" aria-hidden="true"></span>'
      + artEyebrow(c.badge)
      + (c.overlay || "")
      + artDock(c.title, c.metric, c.chips)
      + "</a>";
  }

  function renderTimelineHtml(m) {
    const rustVal = m.rustKernelsActive !== null && m.rustKernelsTotal !== null
      ? (m.rustKernelsActive + "/" + m.rustKernelsTotal)
      : "—";
    const stratVal = m.activeStrategies !== null ? String(m.activeStrategies) : "—";
    const railsVal = m.liveRails !== null ? ("0/" + pad2(m.liveRails)) : "—";
    const lakeVal = m.lakeWired !== null && m.lakeTotal !== null ? (m.lakeWired + "/" + m.lakeTotal) : "—";
    const fwdVal = m.fwdScored !== null && m.fwdTotal !== null ? (m.fwdScored + "/" + m.fwdTotal) : "—";
    const steps = [
      { k: "Rust kernels", v: rustVal, s: m.rustKernelsActive !== null ? "N-API kernels active · distinct from strategies" : "Telemetry unavailable · awaiting fleet audit", st: m.rustKernelsActive !== null && m.rustKernelsActive > 0 ? "done" : "next" },
      { k: "Strategies", v: stratVal, s: m.activeStrategies !== null ? "Mapped across built fleet rails" : "Telemetry unavailable · awaiting rail matrix", st: m.activeStrategies !== null && m.activeStrategies > 0 ? "done" : "next" },
      { k: "Fleet rails", v: railsVal, s: m.mainnetArmed ? "HL mainnet armed · 7 fleet rails disarmed/unwired" : "Built · disarmed · not wired to live entry point", st: "next" },
      { k: "Data lake", v: lakeVal, s: m.lakeWired !== null ? (m.lakeRealDisk !== null ? (m.lakeRealDisk + " with real disk data") : "Dual-sealed zero-copy domains") : "Telemetry unavailable", st: m.lakeWired !== null && m.lakeWired > 0 ? "done" : "next" },
      { k: "Forward books", v: fwdVal, s: m.fwdScored !== null ? "Causal scoring ledger" : "Telemetry unavailable", st: m.fwdScored !== null && m.fwdScored > 0 ? "done" : "next" },
      { k: "Micro-canary", v: "$15–$50", s: m.mainnetArmed ? "HL mainnet armed (fleet rails stay disarmed)" : "Waits on the owner's arm", st: m.mainnetArmed ? "done" : "next" },
    ];
    return '<section class="at-glass-card at-timeline" data-w55-timeline="1" aria-label="Mission timeline">'
      + '<div class="at-card-head">' + eyebrow("Mission timeline", false) + '<span class="at-card-cap">Execution pipeline</span></div>'
      + '<ol class="at-tl">'
      + steps.map(function (s) {
        return '<li class="at-tl-item is-' + esc(s.st) + '"><span class="at-tl-node" aria-hidden="true"></span>'
          + '<span class="at-tl-copy"><span class="at-tl-k">' + esc(s.k) + '</span><span class="at-tl-s">' + esc(s.s) + "</span></span>"
          + '<span class="at-tl-v">' + esc(s.v) + "</span></li>";
      }).join("")
      + "</ol></section>";
  }

  function renderBentoDeckHtml(srcObj, opts) {
    const m = extractMetrics(srcObj, opts);
    if (m.edition === "terminal") return "";
    const goLiveHref = m.viewer ? "#/treasury/venues" : "#/treasury/golive";
    const radarLabel = m.radarVectors !== null ? ("System scan · " + m.radarVectors + " vectors") : "System scan · telemetry pending";
    const radarCard = '<a class="at-glass-card at-radar-card" href="#/home/neural" data-at-route="#/home/neural" data-w54-bento-card="system_radar">'
      + '<span class="at-card-head">' + eyebrow(radarLabel, m.radarVectors !== null) + "</span>"
      + '<span class="at-radar-stage">' + renderRadarSvg(m.radarVectors || 0) + "</span>"
      + '<span class="at-radar-foot"><span class="at-art-card-title">Live Opportunity Radar</span><span class="at-art-card-metric">V1–V6 evaluators · fail-closed telemetry</span></span>'
      + "</a>";
    const rustBotsTxt = m.rustKernelsActive !== null ? (m.rustKernelsActive + " Rust bots") : "Rust telemetry —";
    const mevVecTxt = m.vectorsCount !== null ? (m.vectorsCount + " vectors") : "vectors —";
    const mevGateTxt = m.gatesPassed !== null && m.gatesTotal !== null ? (m.gatesPassed + "/" + m.gatesTotal + " gates") : "gates —";
    const railsMetric = (m.liveRails !== null ? (pad2(m.liveRails) + " built rails · disarmed") : "Fleet rails · telemetry unavailable")
      + " · HL " + (!m.mainnetStatusKnown ? "unverified" : (m.mainnetArmed ? "armed" : "disarmed"));
    const lakeMetric = (m.lakeWired !== null && m.lakeTotal !== null ? (m.lakeWired + "/" + m.lakeTotal + " lake domains") : "Lake telemetry unavailable")
      + " · " + (m.fwdScored !== null && m.fwdTotal !== null ? (m.fwdScored + "/" + m.fwdTotal + " causal books") : "Books telemetry unavailable");
    const cards = [
      artCard({ cls: "is-tall", attrs: ' data-w54-bento-card="top_profit_vault"', href: "#/strategies/stacks", art: ART.envTreasury,
        alt: "Basalt vault gallery of thick crystal arches bathed in champagne-gold and pale-sage light shafts", badge: "01 · Alpha vault", title: "Top-Profit Vault",
        metric: "7 OOS winners · built & disarmed" }),
      artCard({ attrs: ' data-w54-bento-card="mev_reactor"', href: "#/home/neural", art: ART.mevCore,
        alt: "Brushed-titanium photonic reactor core of nested crystal-glass rings with a sage laser prism", badge: "02 · Zero principal", title: "Zero-Cap MEV Reactor",
        metric: rustBotsTxt + " · " + mevVecTxt + " · " + mevGateTxt }),
      radarCard,
      artCard({ attrs: ' data-w54-bento-card="mainnet_orbit"', href: goLiveHref, art: ART.globalOrbit,
        alt: "Geodesic obsidian globe surrounded by seven luminous sage orbital venue rings", badge: "03 · 7-rail orbit", title: "7-Rail Fleet Orbit",
        metric: railsMetric }),
      artCard({ cls: "is-gold", attrs: ' data-w54-bento-card="gold_mt5"', href: "#/trade/positions", art: ART.custodyMonolith,
        alt: "Obsidian and champagne-gold custody monolith framed by crystal-glass security arches", badge: "04 · Gold & FX bridge", title: "Gold & Macro Monolith",
        metric: "IC Markets MT5 · built · disarmed · unwired" }),
      artCard({ cls: "is-wide", attrs: ' data-w54-bento-card="frontier_horizon"', href: "#/home/neural", art: ART.neuralTerrain,
        alt: "Dark obsidian alpine ridge beneath a luminous pale sage horizon", badge: "05 · Frontier horizon", title: "Data Lake & Frontier Horizon",
        metric: lakeMetric,
        overlay: '<span class="at-orbit-overlay">' + renderOrbitalRingSvg(m.lakePct) + '<span class="at-orbit-meta"><strong>' + esc(m.lakePct !== null ? (m.lakePct + "%") : "—") + "</strong><span>" + esc(m.lakePct !== null ? "Lake wired" : "Unavailable") + "</span></span></span>" }),
      renderTimelineHtml(m),
    ];
    return '<section class="at-deck-section" data-w54-atelier-bento="1" aria-label="APEX atelier command pillars">'
      + '<div class="at-section-head"><span class="at-section-k">Command architecture</span><span class="at-section-cap">Six live pillars · open any card to inspect its telemetry</span></div>'
      + '<div class="at-deck">' + cards.join("") + "</div>"
      + "</section>";
  }

  /* ------------------------------------------------------------------------------------------ Strategies */
  function renderStrategyShowcaseHtml(m) {
    const viewer = m.viewer;
    const lakeTitle = (m.lakeWired !== null && m.lakeTotal !== null ? (m.lakeWired + "/" + m.lakeTotal + " Data Lake") : "Data Lake")
      + " & " + (m.fwdScored !== null && m.fwdTotal !== null ? (m.fwdScored + "/" + m.fwdTotal + " Books") : "Forward Books");
    const lakeMetric = m.lakePct !== null ? (m.lakePct + "% lake wired · causal proofs") : "Telemetry unavailable · awaiting seal";
    const cards = [
      { id: "basis_carry", art: ART.basisPrism, alt: "Twin faceted crystal monoliths over mirror water joined by a glowing sage equilibrium beam", badge: "#1 · Spot/perp carry", title: "Spot/Perp Basis Carry", metric: "OOS SR +9.88 · 0.2% DD", href: "#/strategies/stacks" },
      { id: "weekend_fade_vault", art: ART.venueMesh, alt: "Suspended smoked-glass orderbook terraces with pale-sage optical-fiber veins", badge: "#2 · HIP-3 weekend fade", title: "Weekend Fade & Alpha Vault", metric: "OOS SR +2.61 · 26.7% CAGR", href: "#/strategies/forward" },
      { id: "bvol_vrp", art: ART.glassCaustics, alt: "Curved smoked-crystal liquid-glass waves with pale-sage refraction caustics", badge: "#3 · BVOL VRP", title: "BVOL Variance Risk Premium", metric: "OOS SR +1.91 · hedged wing", href: "#/markets/options" },
      { id: "gold_mt5", art: ART.custodyMonolith, alt: "Obsidian and champagne-gold custody monolith framed by crystal-glass arches", badge: "#4 · Gold / IC Markets MT5", title: "Gold PAXG & MT5 Bridge", metric: "OOS SR +1.58 · live bridge EA", href: viewer ? "#/strategies/stacks" : "#/treasury/golive", gold: true },
      { id: "mev_flashloan", art: ART.mevCore, alt: "Nested crystal-glass photonic reactor core with champagne micro-calipers", badge: "Tier I · Zero-cap MEV", title: "Zero-Cap MEV & 6 Flashloans", metric: (m.rustKernelsActive !== null ? (m.rustKernelsActive + " Rust bots") : "Rust telemetry —") + " · $0 principal", href: "#/home/neural" },
      { id: "defi_clmm", art: ART.defiClmm, alt: "Interlocking glass, mercury and titanium rings", badge: "DeFi yield · active CLMM", title: "Delta-Hedged CLMM & Yield", metric: "HF ≥ 1.50 · Pendle / Aave / Meteora", href: "#/strategies/arsenal" },
      { id: "prediction_weather", art: ART.predictionWeather, alt: "Monochrome orbital cyclone eye", badge: "Polymarket · Kalshi", title: "Prediction & Weather Markets", metric: "Brier / ECE calibrated", href: "#/markets/outcomes" },
      { id: "data_lake_books", art: ART.neuralTerrain, alt: "Lunar crescent rising over an obsidian ridge", badge: "Data lake", title: lakeTitle, metric: lakeMetric, href: "#/home/neural" },
    ];
    return '<section class="at-showcase" data-w55-showcase="strategies" aria-label="Top-profit desk domains">'
      + '<div class="at-section-head"><span class="at-section-k">Top-profit desk domains</span><span class="at-section-cap">Out-of-sample leaders across eight desks · open a card for its book</span></div>'
      + '<div class="at-showcase-grid">'
      + cards.map(function (c) {
        return artCard({ cls: c.gold ? "is-gold" : "", attrs: ' data-w55-strategy-card="' + esc(c.id) + '"', href: c.href, art: c.art, alt: c.alt, badge: c.badge, title: c.title, metric: c.metric });
      }).join("")
      + "</div></section>";
  }

  /* ------------------------------------------------------------------------------------------ Risk & Go-Live instruments */
  function riskBreakerState(riskIn) {
    const r = riskIn && typeof riskIn === "object" ? riskIn : {};
    const hasErr = Boolean(r.statusErr);
    const explicitUnknown = r.statusKnown === false;
    const hasBool = typeof r.halt === "boolean" || typeof r.flatten === "boolean";
    if (hasErr) return { known: false, unavailable: true, halted: false, flatten: false };
    if (explicitUnknown || !hasBool) return { known: false, unavailable: false, halted: false, flatten: false };
    return { known: true, unavailable: false, halted: Boolean(r.halt) || Boolean(r.flatten), flatten: Boolean(r.flatten) };
  }

  function renderRiskGaugesHtml(riskIn) {
    const r = riskIn && typeof riskIn === "object" ? riskIn : {};
    const dd = isFiniteNum(r.dd) ? Math.abs(r.dd) : null;
    const ddLim = isFiniteNum(r.ddLimit) && r.ddLimit > 0 ? Math.abs(r.ddLimit) : null;
    const ddPct = dd !== null && ddLim !== null ? (dd / ddLim) * 100 : null;
    const mg = isFiniteNum(r.margin) ? r.margin : null;
    const mgLim = isFiniteNum(r.marginLimit) && r.marginLimit > 0 ? r.marginLimit : null;
    const mgPct = mg !== null && mgLim !== null ? (mg / mgLim) * 100 : null;
    const brk = riskBreakerState(r);
    const toneOf = function (p) { return p === null ? "sage" : p >= 85 ? "coral" : p >= 60 ? "gold" : "sage"; };
    const ksGauge = !brk.known
      ? { key: "killswitch", pct: null, tone: brk.unavailable ? "coral" : "gold", value: brk.unavailable ? "UNAVAIL" : "UNVERIFIED", unit: "",
          label: "Kill switch", sub: brk.unavailable ? "Status read failed · emergency HALT stays open" : "Status unverified · emergency HALT stays open" }
      : { key: "killswitch", pct: 100, tone: brk.halted ? "coral" : "sage", value: brk.halted ? (brk.flatten ? "FLAT" : "HALT") : "READY", unit: "",
          label: "Kill switch", sub: brk.halted ? "In force · reductions still go" : "HALT / FLATTEN never blocked" };
    const gauges = [
      { key: "drawdown", pct: ddPct, tone: toneOf(ddPct), value: dd !== null ? fmtPct(dd) : "—", unit: ddLim !== null ? "of " + fmtPct(ddLim, 0) : "",
        label: "Drawdown", sub: dd === null ? "No reading yet · fail-closed" : ddLim === null ? "Limit not served as a number" : Math.round(ddPct) + "% of the stop used" },
      { key: "margin", pct: mgPct, tone: toneOf(mgPct), value: mg !== null ? fmtPct(mg, 0) : "—", unit: mgLim !== null ? "of " + fmtPct(mgLim, 0) : "",
        label: "Margin use", sub: mg === null ? "No reading yet · fail-closed" : "Cap " + (mgLim !== null ? fmtPct(mgLim, 0) : "rule") + " of margin" },
      ksGauge,
    ];
    return '<section class="at-gauges" data-w55-gauges="risk" aria-label="Risk gauges">' + gauges.map(gaugeCard).join("") + "</section>";
  }

  function renderGoLiveInstrumentsHtml(m, glIn) {
    const g = glIn && typeof glIn === "object" ? glIn : {};
    const green = isFiniteNum(g.green) ? g.green : null;
    const total = isFiniteNum(g.total) && g.total > 0 ? g.total : null;
    const engPct = green !== null && total !== null ? (green / total) * 100 : null;
    const armed = m.mainnetArmed;
    const rails = ["HL + HIP-3", "CEX", "Deribit", "IC Markets MT5", "Prediction", "DeFi", "MEV relays"];
    const goHref = m.viewer ? "#/treasury/venues" : "#/treasury/venues";
    const orbitTitle = (m.liveRails !== null ? (pad2(m.liveRails) + " built rails · disarmed") : "7 fleet rails · disarmed")
      + " · HL mainnet " + (!m.mainnetStatusKnown ? "unverified" : (armed ? "armed" : "disarmed"));
    const orbit = '<a class="at-art-card at-orbit-card" href="' + esc(goHref) + '" data-at-route="' + esc(goHref) + '" data-w55-orbit="1" data-w56-art-card="1">'
      + artImg(ART.globalOrbit, "Seven-ring geodesic obsidian sphere", "at-art-card-img")
      + '<span class="at-art-card-scrim" aria-hidden="true"></span>'
      + artEyebrow("7-rail fleet · unwired · disarmed")
      + '<span class="at-art-dock" data-w56-dock="1"><span class="at-art-card-foot"><span class="at-art-card-title">' + esc(orbitTitle) + "</span>"
      + '<span class="at-rail-chips">' + rails.map(function (r, i) { return '<span class="at-rail-chip" style="--i:' + i + '">' + esc(r) + "</span>"; }).join("") + "</span></span>"
      + '<span class="at-art-card-arrow" aria-hidden="true">' + svgIcon("arrow", "at-ico") + "</span></span>"
      + "</a>";
    const railsCountLabel = m.liveRails !== null ? ("0/" + pad2(m.liveRails)) : "—";
    const gauges = [
      { key: "engineering", pct: engPct, tone: engPct !== null && engPct >= 90 ? "sage" : "gold", value: engPct !== null ? Math.round(engPct) + "%" : "—", unit: green !== null && total !== null ? green + "/" + total + " green" : "",
        label: "Engineering", sub: engPct === null ? "Checklist not read yet" : "Go-live checklist" },
      { key: "rails", pct: m.liveRails !== null ? (armed ? 14 : 0) : null, tone: armed ? "coral" : "sage", value: armed ? ("HL / " + (m.liveRails !== null ? pad2(m.liveRails) : "07")) : railsCountLabel, unit: "",
        label: armed ? "HL armed · fleet disarmed" : "Fleet rails disarmed", sub: armed ? "Only HL mainnet armed · 7 fleet rails unwired" : "Built · disarmed · not wired to live entry point" },
      { key: "testnet", pct: 0, tone: "sage", value: "0", unit: "",
        label: "Testnet detours", sub: "Paper ($0) + Live Mainnet only" },
    ];
    return '<div class="at-launch-row" data-w55-launch="1">' + orbit
      + '<section class="at-gauges at-gauges--stack" data-w55-gauges="golive" aria-label="Readiness rings">' + gauges.map(gaugeCard).join("") + "</section>"
      + "</div>";
  }

  /* ------------------------------------------------------------------------------------------ Wave 56 art decks */
  function deckSection(kind, head, cap, cards) {
    return '<section class="at-w56-deck at-w56-deck--' + esc(kind) + '" data-w56-deck="' + esc(kind) + '" aria-label="' + esc(head) + '">'
      + '<div class="at-section-head"><span class="at-section-k">' + esc(head) + '</span><span class="at-section-cap">' + esc(cap) + "</span></div>"
      + '<div class="at-w56-deck-grid">' + cards.join("") + "</div>"
      + "</section>";
  }

  // Trading: the execution intelligence deck between the hero and the positions page.
  function renderTradingDeckHtml(m) {
    const hlTxt = !m.mainnetStatusKnown ? "HL unverified" : (m.mainnetArmed ? "HL armed" : "HL disarmed");
    const railMetric = (m.liveRails !== null ? (pad2(m.liveRails) + " fleet rails disarmed") : "Fleet rails · telemetry unavailable") + " · " + hlTxt;
    return deckSection("trading", "Execution intelligence", "Depth, routing and the guards every order passes", [
      artCard({ attrs: ' data-w56-deck-card="venue_mesh"', href: "#/terminal", art: ART.venueMesh,
        alt: "Suspended smoked-glass orderbook terraces with pale-sage optical-fiber veins", badge: "Orderbook depth", title: "Venue Liquidity Mesh",
        metric: "Depth ladder · Spread · Public books" }),
      artCard({ attrs: ' data-w56-deck-card="rail_routing"', href: m.viewer ? "#/treasury/venues" : "#/treasury/golive", art: ART.globalOrbit,
        alt: "Geodesic obsidian globe circled by seven luminous sage venue rings", badge: (m.liveRails !== null ? pad2(m.liveRails) : "07") + "-rail fleet", title: (m.liveRails !== null ? pad2(m.liveRails) : "07") + "-Rail Fleet Routing",
        metric: railMetric,
        chips: ["HL", "CEX", "Deribit", "MT5", "Prediction", "DeFi", "MEV"] }),
      artCard({ attrs: ' data-w56-deck-card="pretrade_guards"', href: "#/risk/limits", art: ART.aegisChamber,
        alt: "Concentric beveled optical-glass and titanium gyroscope rings in a sunlit obsidian dome", badge: "Fail-closed", title: "Fail-Closed Pre-Trade Guards",
        metric: "Deterministic cloid · $15–$50 canary · HALT / FLATTEN" }),
    ]);
  }

  // Capital: the custody and treasury deck under the hero. A view-only link is never pointed at the owner's desk page.
  function renderCapitalDeckHtml(m, cIn) {
    const c = cIn && typeof cIn === "object" ? cIn : {};
    const hasVenues = isFiniteNum(c.venues);
    const venuesTxt = hasVenues ? pad2(c.venues) + " venues watched · " + (isFiniteNum(c.venuesOk) ? pad2(c.venuesOk) : "—") + " answering · Read-only" : "Connectivity check pending · Read-only";
    return deckSection("capital", "Custody & treasury", "Three planes kept apart · APEX never holds a customer's funds", [
      artCard({ cls: "is-gold", attrs: ' data-w56-deck-card="custody_vault"', href: "#/treasury/balances", art: ART.custodyMonolith,
        alt: "Obsidian and champagne-gold custody monolith framed by crystal-glass security arches", badge: "Custody", title: "Institutional Custody Vault",
        metric: "3-plane isolation · Zero customer funds" }),
      artCard({ attrs: ' data-w56-deck-card="venue_connectivity"', href: "#/markets/arb", art: ART.venueMesh,
        alt: "Smoked-glass orderbook terraces suspended in a basalt hall", badge: "Venue health", title: "Live Venue Connectivity",
        metric: venuesTxt }),
      artCard({ attrs: ' data-w56-deck-card="intafaced_plane"', href: m.viewer ? "#/treasury/licensing" : "#/treasury/desk", art: ART.intafacedMm,
        alt: "Dark optical beam split by an obsidian prism", badge: "Three planes", title: "Intafaced Three-Plane Desk",
        metric: "Separate builder-fee plane · Strict boundary" }),
    ]);
  }

  // Risk: the Aegis defence deck under the three radial gauges.
  function renderRiskDeckHtml(m, rIn) {
    const brk = riskBreakerState(rIn);
    const badge = !brk.known
      ? (brk.unavailable ? "Breakers unavailable" : "Breakers unverified")
      : (brk.halted ? "Breaker in force" : "Breakers ready");
    return deckSection("risk", "Aegis defence", "Breakers that always let a reduction through", [
      artCard({ attrs: ' data-w56-deck-card="aegis_breakers"', href: m.viewer ? "#/trade/positions" : "#/system/control", art: ART.aegisChamber,
        alt: "Concentric beveled optical-glass and titanium gyroscope rings in a sunlit obsidian dome", badge: badge, title: "Aegis Circuit Breakers",
        metric: !brk.known ? "Telemetry unverified · emergency HALT stays open" : "Exchange stops · Drawdown halt · Unblockable FLATTEN" }),
      artCard({ attrs: ' data-w56-deck-card="war_room"', href: "#/risk/warroom", art: ART.warRoomRadar,
        alt: "Luminous contour topography", badge: "Forensics", title: "War Room Forensics",
        metric: "10 launch gates · 3-model council · Read-only telemetry" }),
    ]);
  }

  /* ------------------------------------------------------------------------------------------ the route -> stage map */
  // Which stage a page carries: full on each workspace's primary page, a compact banner elsewhere, none on the pro chart tool,
  // the coin page and every licensed page.
  function stageFor(routeObj, opts) {
    if (isTerminal(opts)) return null;
    const R = routeObj && typeof routeObj === "object" ? routeObj : {};
    const sec = String(R.sec || ""), tab = R.tab === null || R.tab === undefined ? "" : String(R.tab);
    if (sec === "home") {
      if (tab === "neural") return { key: "neural", compact: true };
      if (tab === "cockpit" || tab === "accounts") return { key: "command", compact: true };
      return { key: "home", compact: false };
    }
    if (sec === "trade") return { key: "trading", compact: tab !== "" && tab !== "positions" };
    if (sec === "markets") return { key: "markets", compact: true };
    if (sec === "strategies") return { key: "strategies", compact: tab !== "" && tab !== "stacks" };
    if (sec === "risk") return tab === "warroom" ? { key: "warroom", compact: true } : { key: "risk", compact: false };
    if (sec === "treasury") {
      if (tab === "golive") return { key: "golive", compact: false };
      if (tab === "licensing") return { key: "investor", compact: true };
      if (tab === "desk") return { key: "intafaced", compact: true };
      return { key: "capital", compact: tab !== "" && tab !== "venues" };
    }
    if (sec === "system") return { key: "system", compact: true };
    if (sec === "admin") return { key: "admin", compact: true };
    if (sec === "intafaced") return { key: "intafaced", compact: true };
    return null;
  }

  // Wave 56: the full-viewport architectural environment a page sits in (body[data-at-env]). Every page of a workspace shares one,
  // so moving between its tabs never swaps the room. The licensed TERMINAL edition gets none ("" — its own clean obsidian ground),
  // and so does the licensed page itself under any edition.
  function envFor(routeObj, opts) {
    if (isTerminal(opts)) return "";
    const R = routeObj && typeof routeObj === "object" ? routeObj : {};
    const sec = String(R.sec || ""), tab = R.tab === null || R.tab === undefined ? "" : String(R.tab);
    if (sec === "licensed") return "";
    if (sec === "strategies" || sec === "markets") return "alpha";
    if (sec === "trade" || sec === "terminal" || sec === "coin") return "execution";
    if (sec === "risk") return "aegis";
    if (sec === "treasury") return tab === "golive" ? "orbital" : "treasury";
    if (sec === "intafaced") return "treasury";
    return "command";                                         // home (every tab), neural, system, admin and anything new
  }

  function renderStageHtml(key, srcObj, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    if (isTerminal(o)) return "";
    const m = extractMetrics(srcObj, o);
    const live = o.live && typeof o.live === "object" ? o.live : {};
    const compact = Boolean(o.compact);
    const viewer = m.viewer;
    const armedTxt = m.mainnetArmed ? "Mainnet armed" : "Mainnet disarmed";

    if (key === "home") return renderHeroHtml(srcObj, o) + renderBentoDeckHtml(srcObj, o);

    if (key === "strategies") {
      const stratNum = m.activeStrategies !== null ? String(m.activeStrategies) : "—";
      const rustSub = m.rustKernelsActive !== null && m.rustKernelsTotal !== null
        ? (m.rustKernelsActive + "/" + m.rustKernelsTotal + " Rust N-API kernels")
        : "Separate from Rust kernels";
      const s = stage({
        key: "strategies", compact, art: ART.heroStrategies, alt: "Smoked-glass orbital constellation of strategy nodes",
        eyebrow: "Strategies · alpha architecture", live: true, title: "Alpha", accent: "architecture.",
        lede: compact ? "" : "Multi-venue alpha strategies, twelve master engines and seven out-of-sample winners — causally verified on paper and disarmed until wired and owner-armed.",
        tiles: [
          teleTile(stratNum, "Active strategies", rustSub),
          teleTile("07", "Top-profit OOS winners", "Cherry-picked out of sample"),
          teleTile("12", "Master engines", "Unified alpha stack"),
          teleTile("0", "Testnet detours", "Paper + live mainnet only"),
        ],
        chips: compact ? [chip((m.activeStrategies !== null ? m.activeStrategies + " strategies" : "Strategies —")), chip("07 OOS winners"), chip("12 engines")] : [],
        actions: compact ? [] : [btn("#/strategies/stacks", "Alpha engines", "sage"), btn("#/strategies/predictions", "Live signals", "glass")],
      });
      return s + (compact ? "" : renderStrategyShowcaseHtml(m));
    }

    if (key === "trading") {
      const t = live.trading && typeof live.trading === "object" ? live.trading : {};
      const pos = isFiniteNum(t.positions) ? String(t.positions) : "—";
      const gross = isFiniteNum(t.gross) ? t.gross.toFixed(2) + "x" : "—";
      const deck = compact ? "" : renderTradingDeckHtml(m);
      return stage({
        key: "trading", compact, art: ART.heroTrading, alt: "Brutalist obsidian monolith canyon with a sage light aperture",
        eyebrow: "Trading · execution canyon", live: true, title: "Execution,", accent: "without theatre.",
        lede: compact ? "" : "Positions, fills and execution costs for the money you are watching. This app inspects execution; it never submits a manual order.",
        tiles: [
          teleTile(pos, "Open positions", String(t.lens || "")),
          teleTile(gross, "Gross exposure", "Long + short vs account"),
          teleTile(!m.mainnetStatusKnown ? "UNVERIFIED" : (m.mainnetArmed ? "HL ARMED" : "SAFE"), "HL mainnet posture", !m.mainnetStatusKnown ? "Status unavailable" : (m.mainnetArmed ? "HL armed · 7 fleet rails disarmed" : "Mainnet disarmed"), m.mainnetArmed ? "coral" : (!m.mainnetStatusKnown ? "gold" : "")),
        ],
        chips: compact ? [chip(String(t.lens || "Lens")), chip(pos + " positions"), chip(gross + " gross")] : [],
      }) + deck;
    }

    if (key === "risk") {
      const r = live.risk && typeof live.risk === "object" ? live.risk : {};
      const brk = riskBreakerState(r);
      const ksTile = !brk.known
        ? teleTile(brk.unavailable ? "UNAVAIL" : "UNVERIFIED", "Kill switch", brk.unavailable ? "Status read failed · HALT open" : "Status unverified · HALT open", brk.unavailable ? "coral" : "gold")
        : teleTile(brk.halted ? "ON" : "READY", "Kill switch", "Reductions never blocked", brk.halted ? "coral" : "");
      const s = stage({
        key: "risk", compact, art: ART.heroRisk, alt: "Concentric smoked-glass Aegis shield rings",
        eyebrow: "Risk · Aegis", live: true, title: "Fail-closed", accent: "by design.",
        lede: compact ? "" : "Drawdown stops, exchange stops, liquidation distance and unblockable HALT / FLATTEN breakers for every live and paper book.",
        tiles: [
          teleTile(isFiniteNum(r.dd) ? fmtPct(Math.abs(r.dd)) : "—", "Drawdown", isFiniteNum(r.ddLimit) ? "Stop at " + fmtPct(Math.abs(r.ddLimit), 0) : "Limit as a rule"),
          teleTile(isFiniteNum(r.gx) ? r.gx.toFixed(2) + "x" : "—", "Gross leverage", String(r.lens || "")),
          ksTile,
        ],
      });
      return s + (compact ? "" : renderRiskGaugesHtml(r) + renderRiskDeckHtml(m, r));
    }

    if (key === "capital") {
      const c = live.capital && typeof live.capital === "object" ? live.capital : {};
      const vn = isFiniteNum(c.venues) ? pad2(c.venues) : "—";
      const vok = isFiniteNum(c.venuesOk) ? pad2(c.venuesOk) : "—";
      return stage({
        key: "capital", compact, art: ART.heroCapital, alt: "Monumental basalt treasury lit by a gold and sage volumetric shaft",
        eyebrow: "Capital · treasury", live: true, title: "Capital,", accent: "kept in custody.",
        lede: compact ? "" : "Venues, custody and the allocation waterfall. Three planes stay isolated: APEX never holds a customer's funds.",
        tiles: [
          teleTile(vn, "Venues watched", "Connectivity check"),
          teleTile(vok, "Answering now", "Status green"),
          teleTile(m.liveRails !== null ? pad2(m.liveRails) : "—", "Fleet rails (disarmed)", m.mainnetArmed ? "HL armed · fleet disarmed" : armedTxt),
        ],
        chips: compact ? [chip(vn + " venues"), chip(vok + " green"), chip(armedTxt)] : [],
        actions: compact || viewer ? [] : [btn("#/treasury/golive", "Go-Live hub", "sage"), btn("#/treasury/balances", "Balances", "glass")],
      }) + (compact ? "" : renderCapitalDeckHtml(m, c));
    }

    if (key === "golive") {
      const g = live.golive && typeof live.golive === "object" ? live.golive : {};
      const gs = isFiniteNum(g.green) && isFiniteNum(g.total) ? g.green + "/" + g.total : "—";
      const s = stage({
        key: "golive", compact, art: ART.heroGoLive, alt: "Planetary eclipse corona with a lone satellite",
        eyebrow: "Go-Live · launch hub", live: true, title: "Ready when", accent: "you arm it.",
        lede: "Every rail ships disarmed. Only Hyperliquid mainnet has a wired live entry point; the 7-rail fleet stays built and disarmed.",
        tiles: [
          teleTile(gs, "Checklist green", "New-account setup"),
          teleTile(m.liveRails !== null ? ("0/" + pad2(m.liveRails)) : "—", "Fleet rails armed", m.mainnetArmed ? "HL armed · 7 fleet disarmed" : "Built · disarmed · unwired"),
          teleTile("0", "Testnet", "No testnet detours"),
        ],
      });
      return s + renderGoLiveInstrumentsHtml(m, g);
    }

    const BANNERS = {
      warroom: { art: ART.warRoomRadar, alt: "Luminous contour topography", eyebrow: "Risk · war room", title: "War room,", accent: "read-only forensics.",
        chips: [chip("10 launch gates"), chip("3-model council"), chip(armedTxt)] },
      markets: { art: ART.optionsVol, alt: "Fluid smoked-glass volatility surface", eyebrow: "Markets · what is moving", title: "Markets", accent: "in motion.",
        chips: [chip("Public market data"), chip("Movers · arb · options"), chip("Live mids")] },
      system: { art: ART.hero, alt: "Obsidian orbital command horizon", eyebrow: "System · operations", title: "System", accent: "in steady state.",
        chips: [chip("Services · jobs"), chip("Logs · control log"), chip("Security audit 7/7")] },
      admin: { art: ART.basisCarry, alt: "Two obsidian monoliths held in equilibrium by a sage light seam", eyebrow: "Internal ops · super-admin", title: "Governance", accent: "console.",
        chips: [chip("Licensees"), chip("Audit chain"), chip("Owner only")] },
      intafaced: { art: ART.intafacedMm, alt: "Dark optical beam split by an obsidian prism", eyebrow: "Intafaced · MM command", title: "Market making,", accent: "three planes apart.",
        chips: [chip("Quote · skew · hedge"), chip("3-plane isolated"), chip("No customer funds")] },
      neural: { art: ART.mevReactor, alt: "Faceted obsidian crystalline reactor with internal pale sage prism beams", eyebrow: "Neural command", title: "Neural", accent: "command.",
        chips: [chip(m.lakeWired !== null && m.lakeTotal !== null ? (m.lakeWired + "/" + m.lakeTotal + " lake") : "Lake —"), chip(m.fwdScored !== null && m.fwdTotal !== null ? (m.fwdScored + "/" + m.fwdTotal + " books") : "Books —"), chip("F01–F08 frontiers")] },
      command: { art: ART.hero, alt: "Obsidian orbital command horizon", eyebrow: "Home · cockpit", title: "Fund", accent: "cockpit.",
        chips: [chip("All accounts"), chip("Paper + live mainnet"), chip(armedTxt)] },
      investor: { art: ART.goldMonolith, alt: "Obsidian ribbon with a champagne gold seam", eyebrow: "Capital · investor room", title: "Investor", accent: "room.",
        chips: [chip("Read-only pack"), chip("Track record"), chip("Tear sheet")] },
    };
    const b = BANNERS[key];
    if (!b) return "";
    return stage({ key, compact: true, art: b.art, alt: b.alt, eyebrow: b.eyebrow, live: true, title: b.title, accent: b.accent, chips: b.chips });
  }

  // Wave 54 compatibility: the compact atelier ribbons are now the full stages of their pages.
  function renderAtelierRibbonHtml(contextKey, srcObj, opts) {
    if (isTerminal(opts)) return "";
    if (contextKey === "strategies") return renderStageHtml("strategies", srcObj, opts);
    if (contextKey === "golive") return renderStageHtml("golive", srcObj, opts);
    return "";
  }

  /* ------------------------------------------------------------------------------------------ behaviour */
  function wire(container) {
    if (!container || typeof container.addEventListener !== "function") return;
    if (container.__atWired) return;
    container.__atWired = true;
    container.addEventListener("click", function (ev) {
      const t = ev && ev.target && typeof ev.target.closest === "function" ? ev.target : null;
      if (!t) return;
      const rb = t.closest("[data-at-range]");
      if (rb) {
        ev.preventDefault();
        const r = String(rb.getAttribute("data-at-range") || "");
        if (RANGES.indexOf(r) < 0) return;
        STATE.range = r;
        const card = rb.closest("[data-w55-equity]");
        if (card) {
          const sp = card.querySelector("[data-at-spark]");
          if (sp) sp.innerHTML = sparkSvg(STATE.curve, r);
          Array.prototype.forEach.call(card.querySelectorAll("[data-at-range]"), function (b) {
            b.setAttribute("aria-pressed", b.getAttribute("data-at-range") === r ? "true" : "false");
          });
        }
        return;
      }
      const el = t.closest("[data-at-route]");
      if (!el) return;
      const dest = safeRoute(el.getAttribute("data-at-route"), "");
      if (dest && typeof location !== "undefined" && el.tagName !== "A") {
        ev.preventDefault();
        location.hash = dest;
      }
    });
  }

  return Object.freeze({
    VERSION,
    version: VERSION,
    ART,
    ART_ASSETS,
    ENVS,
    RANGES,
    stageFor,
    envFor,
    renderStageHtml,
    renderTopPillNavHtml,
    renderRailEditionPillHtml,
    renderRailVaultHtml,
    renderHeroHtml,
    renderEquityCardHtml,
    renderQuickPadHtml,
    renderBentoDeckHtml,
    renderStrategyShowcaseHtml,
    renderRiskGaugesHtml,
    renderGoLiveInstrumentsHtml,
    renderTradingDeckHtml,
    renderCapitalDeckHtml,
    renderRiskDeckHtml,
    renderAtelierRibbonHtml,
    sparkSvg,
    wire,
  });
});
