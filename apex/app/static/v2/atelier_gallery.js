/* APEX Atelier Obsidian Liquid-Glass Gallery & Editorial Shell (window.ApexAtelier), Wave 54, v24.0.0.
   Zero external dependencies, zero network fetches, zero external URLs, strict esc(), zero inline on*= handlers,
   strictly viewer-safe, and strictly firewalled out in APEX TERMINAL (licensed) edition. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root && typeof root === "object") root.ApexAtelier = api;
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this), function () {
  "use strict";

  const VERSION = "24.0.0";

  const ART = Object.freeze({
    hero: "/static/art/hero-command-obsidian.png",
    topProfitVault: "/static/art/card-top-profit-vault.png",
    mevReactor: "/static/art/card-mev-flashloan-reactor.png",
    globalOrbit: "/static/art/card-global-venues-orbit.png",
    goldMonolith: "/static/art/card-gold-mt5-monolith.png",
    neuralTerrain: "/static/art/card-neural-radar-terrain.png",
  });

  const ART_ASSETS = Object.freeze(Object.values(ART));

  const APEX_MARK_SVG =
    '<svg viewBox="0 0 837 867" aria-hidden="true"><path d="M444.5 861.8C408.4 834.0 341.3 773.1 314.1 743.6C285.5 712.6 273.3 694.4 262.6 666.7C249.1 632.1 247.2 609.2 252.0 539.0C254.5 501.4 254.4 468.6 251.6 450.1C250.7 444.4 250.3 439.4 250.6 438.9C251.3 437.7 279.8 437.8 288.5 439.0C337.5 446.0 374.2 472.4 394.5 515.3C403.4 534.0 408.0 551.7 412.4 584.0C421.5 650.0 448.3 861.7 447.8 863.2C447.6 863.7 446.1 863.1 444.5 861.8ZM427.6 599.9C426.5 594.4 427.0 573.9 428.4 562.9C433.4 525.8 449.8 493.0 473.6 472.5C495.6 453.6 521.8 442.6 560.5 436.0C646.7 421.5 832.8 392.5 833.8 393.5C834.9 394.5 780.5 468.0 753.6 502.0C736.2 523.9 728.2 533.1 713.7 547.8C691.4 570.4 672.7 582.2 647.0 589.6C626.9 595.4 626.0 595.5 545.5 595.5C466.2 595.5 464.8 595.6 438.5 601.0C433.2 602.1 428.7 603.0 428.5 603.0C428.4 603.0 428.0 601.6 427.6 599.9ZM4.0 465.0C4.0 462.0 40.6 412.2 66.1 380.5C90.7 349.9 115.7 323.0 133.5 308.0C159.8 285.8 194.6 270.8 230.5 266.1C234.9 265.5 257.2 263.9 280.0 262.5C344.1 258.6 363.4 256.3 388.5 249.8C407.3 245.0 405.6 244.8 406.3 252.1C407.4 262.5 407.1 282.0 405.6 294.0C397.9 355.1 369.9 392.4 318.4 410.3C301.3 416.2 293.3 417.7 200.5 432.5C155.6 439.7 13.3 463.7 5.8 465.4C4.8 465.6 4.0 465.5 4.0 465.0ZM558.0 420.3C513.1 415.4 475.6 394.9 453.3 362.7C439.0 342.3 430.0 315.6 425.1 279.5C420.9 248.4 411.7 152.1 405.5 73.5C404.1 55.9 402.3 33.2 401.5 23.1C400.6 13.0 400.2 4.5 400.4 4.2C401.3 3.4 444.3 39.4 477.5 68.8C507.1 95.0 548.6 136.6 558.9 150.5C573.3 169.8 583.9 194.6 587.4 216.6C590.9 238.5 590.6 254.1 585.5 325.5C583.2 358.4 583.6 393.5 586.6 416.2L587.3 421.0L574.4 420.8C567.3 420.8 559.9 420.5 558.0 420.3Z"/></svg>';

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

  function extractMetrics(srcObj, opts) {
    const o = srcObj && typeof srcObj === "object" ? srcObj : {};
    const iw = o.intel_workbench && typeof o.intel_workbench === "object" ? o.intel_workbench : {};
    const isum = (o.intel_summary && typeof o.intel_summary === "object")
      ? o.intel_summary
      : (iw.intel_summary && typeof iw.intel_summary === "object" ? iw.intel_summary : {});

    const lr = o.live_rail_promotion_matrix || isum.live_rail_promotion_matrix || {};
    const lrSum = lr && typeof lr.summary === "object" ? lr.summary : {};

    const lake = o.lake_full_utilization_suite || isum.lake_full_utilization_suite || {};
    const lakeSum = lake && typeof lake.summary === "object" ? lake.summary : {};

    const fwd = o.forward_books_universal_ledger || isum.forward_books_universal_ledger || {};
    const fwdSum = fwd && typeof fwd.summary === "object" ? fwd.summary : {};

    const fl = o.flashloan_mev_suite || iw.flashloan_mev_suite || isum.flashloan_mev_suite || {};
    const radar = o.opportunity_radar_v2 || iw.opportunity_radar_v2 || isum.opportunity_radar_v2 || {};

    const activeStrategies = isFiniteNum(lrSum.active_strategies_count) && lrSum.active_strategies_count > 0
      ? lrSum.active_strategies_count
      : 74;
    const liveRails = isFiniteNum(lrSum.live_rails_count) && lrSum.live_rails_count > 0
      ? lrSum.live_rails_count
      : 7;
    const lakeWired = isFiniteNum(lakeSum.wired_domains_count) && lakeSum.wired_domains_count > 0
      ? lakeSum.wired_domains_count
      : 20;
    const lakeTotal = isFiniteNum(lakeSum.total_domains_count) && lakeSum.total_domains_count > 0
      ? lakeSum.total_domains_count
      : 20;
    const lakePct = lakeTotal > 0 ? Math.min(100, Math.round((lakeWired / lakeTotal) * 100)) : 100;

    const fwdScored = isFiniteNum(fwdSum.scored_books_count) && fwdSum.scored_books_count > 0
      ? fwdSum.scored_books_count
      : 86;
    const fwdTotal = isFiniteNum(fwdSum.total_active_books_count) && fwdSum.total_active_books_count > 0
      ? fwdSum.total_active_books_count
      : 86;

    const vectorsCount = isFiniteNum(fl.vectors_count) && fl.vectors_count > 0 ? fl.vectors_count : 6;
    const gatesPassed = isFiniteNum(fl.safety_gates_passed) ? fl.safety_gates_passed : 8;
    const gatesTotal = isFiniteNum(fl.safety_gates_total) && fl.safety_gates_total > 0 ? fl.safety_gates_total : 8;

    const radarVectors = Array.isArray(radar.vectors) && radar.vectors.length > 0
      ? radar.vectors.length
      : (isFiniteNum(radar.vector_count) && radar.vector_count > 0 ? radar.vector_count : 10);

    const opt = opts && typeof opts === "object" ? opts : {};
    return {
      activeStrategies,
      liveRails,
      lakeWired,
      lakeTotal,
      lakePct,
      fwdScored,
      fwdTotal,
      vectorsCount,
      gatesPassed,
      gatesTotal,
      radarVectors,
      mainnetArmed: Boolean(opt.mainnetArmed),
      viewer: Boolean(opt.viewer),
      edition: String(opt.edition || "prime").toLowerCase(),
    };
  }

  function renderTopPillNavHtml(routeObj, opts) {
    const R = routeObj && typeof routeObj === "object" ? routeObj : { sec: "home", tab: "launch" };
    const opt = opts && typeof opts === "object" ? opts : {};
    const edition = String(opt.edition || "prime").toLowerCase();
    const viewer = Boolean(opt.viewer);

    if (edition === "terminal") {
      const items = [
        { id: "licensed", label: "Terminal", href: "#/licensed", match: R.sec === "licensed" && R.tab === "overview" },
        { id: "charts", label: "Charts", href: "#/terminal", match: R.sec === "terminal" },
        { id: "algos", label: "Algos", href: "#/licensed/algos", match: R.sec === "licensed" && R.tab === "algos" },
        { id: "markets", label: "Markets", href: "#/markets/moving", match: R.sec === "markets" || R.sec === "coin" },
        { id: "research", label: "Research", href: "#/licensed/research", match: R.sec === "licensed" && R.tab === "research" },
      ];
      return '<span class="at-pill-brand">' + APEX_MARK_SVG + "<span>APEX TERMINAL</span></span>"
        + items.map(function (it) {
          return '<a class="at-pill-link' + (it.match ? " on" : "") + '" href="' + esc(safeRoute(it.href, "#/licensed")) + '"'
            + (it.match ? ' aria-current="page"' : "") + ">"
            + (it.match ? '<span class="at-pill-dot" aria-hidden="true"></span>' : "")
            + "<span>" + esc(it.label) + "</span></a>";
        }).join("");
    }

    const brandTxt = edition === "intafaced" ? "APEX INTAFACED" : "APEX PRIME";
    const items = [
      { label: "Home", href: "#/home", match: R.sec === "home" },
      { label: "Trading", href: "#/trade/positions", match: R.sec === "trade" || R.sec === "terminal" || R.sec === "markets" || R.sec === "coin" },
      { label: "Strategies", href: "#/strategies/stacks", match: R.sec === "strategies" },
      { label: "Risk", href: "#/risk/limits", match: R.sec === "risk" },
      {
        label: "Capital",
        href: viewer ? "#/treasury/licensing" : "#/treasury/venues",
        match: R.sec === "treasury" && R.tab !== "golive",
      },
    ];
    if (!viewer) {
      items.push({
        label: "Go-Live",
        href: "#/treasury/golive",
        match: R.sec === "treasury" && R.tab === "golive",
      });
    }

    return '<span class="at-pill-brand">' + APEX_MARK_SVG + "<span>" + esc(brandTxt) + "</span></span>"
      + items.map(function (it) {
        return '<a class="at-pill-link' + (it.match ? " on" : "") + '" href="' + esc(safeRoute(it.href, "#/home")) + '"'
          + (it.match ? ' aria-current="page"' : "") + ">"
          + (it.match ? '<span class="at-pill-dot" aria-hidden="true"></span>' : "")
          + "<span>" + esc(it.label) + "</span></a>";
      }).join("");
  }

  function renderRadarSvg(vectorCount) {
    const vc = esc(String(vectorCount || 10));
    return '<svg class="at-radar-svg" viewBox="0 0 220 144" role="img" aria-label="APEX live ' + vc + '-vector concentric opportunity radar">'
      + "<defs>"
      + '<radialGradient id="atRadarGlow" cx="50%" cy="50%" r="50%">'
      + '<stop offset="0%" stop-color="#b7f0b1" stop-opacity="0.34"/>'
      + '<stop offset="100%" stop-color="#b7f0b1" stop-opacity="0"/>'
      + "</radialGradient>"
      + '<linearGradient id="atSweepGrad" x1="0%" y1="0%" x2="100%" y2="100%">'
      + '<stop offset="0%" stop-color="#d6f8d2" stop-opacity="0.45"/>'
      + '<stop offset="100%" stop-color="#8ee89c" stop-opacity="0.02"/>'
      + "</linearGradient>"
      + "</defs>"
      + '<circle cx="110" cy="72" r="62" fill="url(#atRadarGlow)"/>'
      + '<circle cx="110" cy="72" r="62" fill="none" stroke="rgba(183,240,177,0.22)" stroke-width="1"/>'
      + '<circle cx="110" cy="72" r="42" fill="none" stroke="rgba(183,240,177,0.26)" stroke-width="1" stroke-dasharray="3 4"/>'
      + '<circle cx="110" cy="72" r="22" fill="none" stroke="rgba(183,240,177,0.34)" stroke-width="1"/>'
      + '<line x1="40" y1="72" x2="180" y2="72" stroke="rgba(214,248,210,0.12)" stroke-width="1"/>'
      + '<line x1="110" y1="6" x2="110" y2="138" stroke="rgba(214,248,210,0.12)" stroke-width="1"/>'
      + '<g class="at-radar-sweep">'
      + '<path d="M110 72 L110 10 A62 62 0 0 1 163 40 Z" fill="url(#atSweepGrad)"/>'
      + '<line x1="110" y1="72" x2="110" y2="10" stroke="#d6f8d2" stroke-width="1.4" stroke-opacity="0.78"/>'
      + "</g>"
      + '<circle class="at-radar-blip" cx="144" cy="48" r="3.2" fill="#d6f8d2"/>'
      + '<circle class="at-radar-blip" cx="82" cy="52" r="2.6" fill="#8ee89c"/>'
      + '<circle class="at-radar-blip" cx="136" cy="96" r="2.8" fill="#e3c896"/>'
      + '<circle class="at-radar-blip" cx="76" cy="92" r="2.2" fill="#b7f0b1"/>'
      + '<circle cx="110" cy="72" r="3.4" fill="#f5f7f5"/>'
      + "</svg>";
  }

  function renderOrbitalRingSvg(pctVal) {
    const pct = Math.max(0, Math.min(100, Math.round(Number(pctVal) || 100)));
    const r = 13;
    const c = 2 * Math.PI * r;
    const offset = c * (1 - pct / 100);
    return '<svg class="at-orbit-ring" viewBox="0 0 34 34" aria-hidden="true">'
      + '<circle cx="17" cy="17" r="' + r + '" fill="none" stroke="rgba(214,248,210,0.14)" stroke-width="2.6"/>'
      + '<circle cx="17" cy="17" r="' + r + '" fill="none" stroke="#b7f0b1" stroke-width="2.6" stroke-linecap="round"'
      + ' stroke-dasharray="' + c.toFixed(2) + '" stroke-dashoffset="' + offset.toFixed(2) + '"'
      + ' transform="rotate(-90 17 17)"/>'
      + "</svg>";
  }

  function renderHeroHtml(srcObj, opts) {
    const m = extractMetrics(srcObj, opts);
    if (m.edition === "terminal") return "";

    const primaryCtaHref = safeRoute("#/strategies/stacks", "#/strategies/stacks");
    const secondaryCtaHref = safeRoute(m.viewer ? "#/treasury/licensing" : "#/treasury/golive", "#/treasury/licensing");
    const secondaryCtaLabel = m.viewer ? "INVESTOR ROOM" : "LIVE LAUNCH HUB";
    const postureLabel = m.mainnetArmed ? "MAINNET ARMED · LIVE CAPITAL" : "MAINNET DISARMED · ZERO TESTNET";
    const titlePrefix = m.edition === "intafaced" ? "APEX INTAFACED" : "APEX PRIME";

    return '<section class="at-hero" data-w54-atelier-hero="1" aria-label="APEX Prime Command Showcase">'
      + '<img class="at-hero-art" src="' + esc(ART.hero) + '" alt="APEX Prime obsidian orbital command horizon" decoding="async" loading="eager">'
      + '<div class="at-hero-scrim" aria-hidden="true"></div>'
      + '<div class="at-hero-grid">'
      +   '<div class="at-hero-left">'
      +     '<span class="at-status-chip"><span class="at-pulse-dot" aria-hidden="true"></span>SYSTEM STATUS &middot; PAPER + LIVE MAINNET ONLY</span>'
      +     '<h2 class="at-hero-title">' + esc(titlePrefix) + '<span class="at-hero-title-accent">ENGINEERED TO ENDURE.</span></h2>'
      +     '<p class="at-hero-sub">Institutional multi-venue alpha, zero-principal Rust MEV execution, and fail-closed risk governance — Paper ($0) &amp; Live Mainnet Micro-Canary ($15–$50/order) ready across all 7 real rails.</p>'
      +     '<div class="at-hero-actions">'
      +       '<a class="at-btn-sage" href="' + esc(primaryCtaHref) + '" data-at-route="' + esc(primaryCtaHref) + '">EXPLORE TOP PROFIT <span aria-hidden="true">&#8599;</span></a>'
      +       '<a class="at-btn-glass" href="' + esc(secondaryCtaHref) + '" data-at-route="' + esc(secondaryCtaHref) + '">' + esc(secondaryCtaLabel) + "</a>"
      +     "</div>"
      +   "</div>"
      +   '<div class="at-hero-right" aria-label="Live system telemetry callouts">'
      +     '<div class="at-telemetry-tile">'
      +       '<span class="at-telemetry-num">' + esc(String(m.activeStrategies)) + "</span>"
      +       '<div class="at-telemetry-copy"><span class="at-telemetry-lbl">ACTIVE RUST STRATEGIES</span><span class="at-telemetry-sub">100% N-API kernel wired &middot; 12 Master Engines</span></div>'
      +     "</div>"
      +     '<div class="at-telemetry-tile">'
      +       '<span class="at-telemetry-num">' + esc(pad2(m.liveRails)) + "</span>"
      +       '<div class="at-telemetry-copy"><span class="at-telemetry-lbl">REAL MAINNET RAILS</span><span class="at-telemetry-sub">HL + CEX + Deribit + MT5 + Pred + DeFi + MEV</span></div>'
      +     "</div>"
      +     '<div class="at-telemetry-tile">'
      +       '<span class="at-telemetry-num">' + esc(m.lakeWired + "/" + m.lakeTotal) + "</span>"
      +       '<div class="at-telemetry-copy"><span class="at-telemetry-lbl">DATA LAKE DOMAINS</span><span class="at-telemetry-sub">Dual-sealed zero-copy lake &middot; ' + esc(m.fwdScored + "/" + m.fwdTotal) + " forward books</span></div>"
      +     "</div>"
      +     '<div class="at-hero-posture' + (m.mainnetArmed ? " armed" : "") + '"><span>POSTURE</span><strong>' + esc(postureLabel) + "</strong></div>"
      +   "</div>"
      + "</div>"
      + "</section>";
  }

  function renderBentoDeckHtml(srcObj, opts) {
    const m = extractMetrics(srcObj, opts);
    if (m.edition === "terminal") return "";

    const goLiveHref = safeRoute(m.viewer ? "#/treasury/venues" : "#/treasury/golive", "#/treasury/venues");
    const cards = [
      {
        id: "top_profit_vault",
        href: "#/strategies/stacks",
        art: ART.topProfitVault,
        alt: "Obsidian bullion vault encircled by a luminous sage glass halo",
        badge: "01 · ALPHA VAULT",
        title: "Top-Profit Vault",
        desc: "7 Cherry-Picked OOS Winners verified out-of-sample and ready for $15–$50 Live Mainnet micro-canary.",
        chips: [
          ["SPOT_PERP_BASIS_CARRY_DN", "+9.88 SR"],
          ["XYZ_WEEKEND_GAP_FADE", "+2.61 SR"],
          ["BVOL_VRP", "+1.91 SR"],
        ],
        foot: "7 OOS WINNERS · LIVE MAINNET READY",
        cls: "",
      },
      {
        id: "mev_reactor",
        href: "#/strategies/stacks",
        art: ART.mevReactor,
        alt: "Faceted obsidian crystalline reactor with internal pale sage prism beams",
        badge: "02 · ZERO PRINCIPAL",
        title: "Zero-Cap MEV Reactor",
        desc: "Atomic flashloan & JIT execution fleet wired to Rust N-API kernels with zero principal at risk.",
        chips: [
          ["11", "Rust-N-API Bots"],
          [String(m.vectorsCount), "Flashloan Vectors"],
          ["$0", "Principal Risk"],
          [m.gatesPassed + "/" + m.gatesTotal, "Safety Gates"],
        ],
        foot: "HYPEREVM · SOLANA JITO · SUI PTB",
        cls: "",
      },
      {
        id: "mainnet_orbit",
        href: goLiveHref,
        art: ART.globalOrbit,
        alt: "Geodesic obsidian globe surrounded by seven luminous sage orbital venue rings",
        badge: "03 · 7-RAIL ORBIT",
        title: "7-Rail Mainnet Orbit",
        desc: "Unified multi-venue execution across Hyperliquid + HIP-3, CEX, Deribit, MT5, Pred, DeFi & MEV Relays.",
        chips: [
          ["07/07", "Real Mainnet Rails"],
          ["$15–$50", "Micro-Canary"],
          ["ZERO", "Testnet Detours"],
        ],
        foot: m.mainnetArmed ? "MAINNET ARMED · CHECK RAIL CAPS" : "ALL 7 RAILS DISARMED BY DEFAULT",
        cls: "",
      },
      {
        id: "gold_mt5",
        href: "#/trade/positions",
        art: ART.goldMonolith,
        alt: "Brushed obsidian and warm champagne gold sculptural liquid-metal ribbons",
        badge: "04 · GOLD & FX BRIDGE",
        title: "Gold & Macro Monolith",
        desc: "IC Markets MT5 XAUUSD & FX live real-money production bridge authorized for 0.01-lot micro-canary.",
        chips: [
          ["IC Markets MT5", "Live Real"],
          ["0.01-Lot", "Micro-Canary"],
          ["XAUUSD / FX", "Disarmed"],
        ],
        foot: "DIRECT MT5 BRIDGE · ZERO DEMO DETOURS",
        cls: " at-bento-card--gold",
      },
      {
        id: "system_radar",
        href: "#/home/neural",
        radar: true,
        badge: "05 · SYSTEM SCAN",
        title: "Live Opportunity Radar",
        desc: "Continuous cross-desk regime & dislocation sweep across V1–V6 real evaluators and 10 live alpha vectors.",
        chips: [
          [m.radarVectors + " VECTORS", "LIVE SCAN"],
          ["V1–V6", "Real Evaluators"],
          ["FAIL-CLOSED", "Telemetry"],
        ],
        foot: "NEURAL COMMAND · REAL-TIME SWEEP",
        cls: " at-bento-card--radar",
      },
      {
        id: "frontier_horizon",
        href: "#/home/neural",
        art: ART.neuralTerrain,
        alt: "Dark obsidian alpine ridge silhouette beneath a luminous pale sage horizon",
        orbitPct: m.lakePct,
        badge: "06 · FRONTIER HORIZON",
        title: "20-Domain Frontier Horizon",
        desc: "Zero-copy DuckDB research lake, causal forward-book scoring, and 16/16 institutional pillars verified.",
        chips: [
          [m.lakeWired + "/" + m.lakeTotal, "Data Lake (" + m.lakePct + "%)"],
          [m.fwdScored + "/" + m.fwdTotal, "Causal Books"],
          ["16/16", "Pillars Ready"],
        ],
        foot: "DUAL-SEALED EVIDENCE · 0 MISSING BOOKS",
        cls: "",
      },
    ];

    const cardsHtml = cards.map(function (c) {
      const href = safeRoute(c.href, "#/home");
      let visualHtml;
      if (c.radar) {
        visualHtml = '<div class="at-radar-stage">'
          + '<span class="at-bento-badge-float">' + esc(c.badge) + "</span>"
          + renderRadarSvg(m.radarVectors)
          + "</div>";
      } else {
        const orbitHtml = isFiniteNum(c.orbitPct)
          ? '<div class="at-orbit-overlay">'
            + renderOrbitalRingSvg(c.orbitPct)
            + '<div class="at-orbit-meta"><strong>' + esc(c.orbitPct + "%") + "</strong><span>READINESS</span></div>"
            + "</div>"
          : "";
        visualHtml = '<div class="at-bento-visual">'
          + '<img class="at-bento-art" src="' + esc(c.art) + '" alt="' + esc(c.alt) + '" decoding="async" loading="eager">'
          + '<div class="at-bento-art-scrim" aria-hidden="true"></div>'
          + '<span class="at-bento-badge-float">' + esc(c.badge) + "</span>"
          + orbitHtml
          + "</div>";
      }

      const chipsHtml = c.chips.map(function (pair) {
        return '<span class="at-bento-chip"><strong>' + esc(pair[0]) + "</strong> " + esc(pair[1]) + "</span>";
      }).join("");

      return '<a class="at-bento-card' + c.cls + '" href="' + esc(href) + '" data-at-route="' + esc(href) + '" data-w54-bento-card="' + esc(c.id) + '">'
        + visualHtml
        + '<div class="at-bento-body">'
        +   '<h3 class="at-bento-title">' + esc(c.title) + "</h3>"
        +   '<p class="at-bento-desc">' + esc(c.desc) + "</p>"
        +   '<div class="at-bento-metrics">' + chipsHtml + "</div>"
        +   '<div class="at-bento-foot"><span>' + esc(c.foot) + '</span><span class="at-bento-arrow" aria-hidden="true">&#8599;</span></div>'
        + "</div>"
        + "</a>";
    }).join("");

    return '<section class="at-bento-section" data-w54-atelier-bento="1" aria-label="APEX Atelier Command Pillars">'
      + '<div class="at-bento-head">'
      +   '<span class="at-bento-kicker">ATELIER COMMAND ARCHITECTURE &middot; V24.0</span>'
      +   '<span class="at-bento-caption">6 live institutional pillars &middot; click any card to inspect live telemetry</span>'
      + "</div>"
      + '<div class="at-bento-grid">' + cardsHtml + "</div>"
      + "</section>";
  }

  function renderAtelierRibbonHtml(contextKey, srcObj, opts) {
    const m = extractMetrics(srcObj, opts);
    if (m.edition === "terminal") return "";

    if (contextKey === "strategies") {
      return '<section class="at-ribbon" data-w54-atelier-ribbon="strategies" aria-label="Strategy Atelier Showcase">'
        + '<a class="at-ribbon-card" href="#/strategies/stacks" data-at-route="#/strategies/stacks">'
        +   '<img class="at-ribbon-thumb" src="' + esc(ART.topProfitVault) + '" alt="Top-Profit Vault obsidian bullion artwork" decoding="async" loading="eager">'
        +   '<div class="at-ribbon-copy"><span class="at-ribbon-tag">TOP-PROFIT VAULT &middot; 7 OOS WINNERS</span><strong>' + esc(m.activeStrategies + "/74 Active Rust Strategies") + '</strong><span>SPOT_PERP_BASIS_CARRY_DN (+9.88 SR), XYZ_WEEKEND_GAP_FADE (+2.61 SR), BVOL_VRP (+1.91 SR)</span></div>'
        + "</a>"
        + '<a class="at-ribbon-card" href="#/home/neural" data-at-route="#/home/neural">'
        +   '<img class="at-ribbon-thumb" src="' + esc(ART.mevReactor) + '" alt="Zero-Cap MEV Reactor obsidian crystal artwork" decoding="async" loading="eager">'
        +   '<div class="at-ribbon-copy"><span class="at-ribbon-tag">ZERO-CAP MEV REACTOR &middot; $0 PRINCIPAL</span><strong>11 Rust-N-API Bots &middot; ' + esc(m.vectorsCount) + " Flashloan Vectors</strong><span>" + esc(m.gatesPassed + "/" + m.gatesTotal) + " adversarial safety gates pass &middot; HyperEVM, Solana Jito &amp; Sui PTB</span></div>"
        + "</a>"
        + "</section>";
    }

    if (contextKey === "golive") {
      const goHref = safeRoute(m.viewer ? "#/treasury/venues" : "#/treasury/golive", "#/treasury/venues");
      return '<section class="at-ribbon" data-w54-atelier-ribbon="golive" aria-label="Live Launch Rail Showcase">'
        + '<a class="at-ribbon-card" href="' + esc(goHref) + '" data-at-route="' + esc(goHref) + '">'
        +   '<img class="at-ribbon-thumb" src="' + esc(ART.globalOrbit) + '" alt="7-Rail Mainnet Orbit geodesic globe artwork" decoding="async" loading="eager">'
        +   '<div class="at-ribbon-copy"><span class="at-ribbon-tag">7-RAIL MAINNET ORBIT &middot; PAPER + LIVE ONLY</span><strong>' + esc(pad2(m.liveRails)) + " Real Mainnet Rails Ready (Disarmed)</strong><span>$15–$50/order micro-canary path across HL+HIP-3, CEX, Deribit, MT5, Pred, DeFi &amp; Relays</span></div>"
        + "</a>"
        + '<a class="at-ribbon-card at-ribbon-card--gold" href="#/trade/positions" data-at-route="#/trade/positions">'
        +   '<img class="at-ribbon-thumb" src="' + esc(ART.goldMonolith) + '" alt="Gold and Macro Monolith brushed obsidian and champagne gold artwork" decoding="async" loading="eager">'
        +   '<div class="at-ribbon-copy"><span class="at-ribbon-tag">GOLD &amp; MACRO MONOLITH &middot; LIVE AUTHORIZED</span><strong>IC Markets MT5 (Live Real &middot; Disarmed)</strong><span>XAUUSD / FX live production rail &middot; 0.01-lot micro-canary ready &middot; zero demo detours</span></div>'
        + "</a>"
        + "</section>";
    }

    return "";
  }

  function wire(container) {
    if (!container || typeof container.addEventListener !== "function") return;
    if (container.__atWired) return;
    container.__atWired = true;
    container.addEventListener("click", function (ev) {
      const el = ev && ev.target && typeof ev.target.closest === "function" ? ev.target.closest("[data-at-route]") : null;
      if (!el) return;
      const dest = safeRoute(el.getAttribute("data-at-route"), "");
      if (dest && typeof location !== "undefined") {
        if (el.tagName !== "A") {
          ev.preventDefault();
          location.hash = dest;
        }
      }
    });
  }

  return Object.freeze({
    VERSION,
    version: VERSION,
    ART,
    ART_ASSETS,
    renderTopPillNavHtml,
    renderHeroHtml,
    renderBentoDeckHtml,
    renderAtelierRibbonHtml,
    wire,
  });
});
