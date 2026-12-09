/* APEX Frontier Command OS: 3-Edition Studio (window.ApexEditionStudio), Wave 39-B, v26.10.2.

   Three editions of one OS:
     prime      APEX PRIME      full internal fund & asset-management OS (every desk, engine, control)
     intafaced  APEX INTAFACED  in-house market-making + native Intafaced desk next to the 14 venues
     terminal   APEX TERMINAL   commercial licensed terminal: execution algos, cost tooling, pro charts;
                                strict IP firewall (no proprietary alpha, no private books, no live controls)

   Invariants:
     - Pure renderer: no network calls, no storage, no timers. Works in browsers and in a Node VM.
     - CSP 'self': no remote hosts, no inline scripts, no inline DOM event handlers, no dynamic code.
       Interaction is delegated through data-* attributes (bindInteractiveControls).
     - Every interpolated string passes through esc(); every href passes the #/ route allowlist.
     - This module renders NO data-act controls at all, so no edition and no viewer can reach a
       money action from here. Planners and calculators are client-side models; they say so on screen.
     - Honest provenance: live figures carry LIVE labels, model inputs carry MODEL labels, missing
       snapshots render an empty state, never a made-up number.
     - Wave 40-E licensed IP firewall: the APEX TERMINAL workspace reads a public-market view of the payload
       only (R1 USD rate map, public mids, 24h movers, public funding and mark context). Our own fills,
       implementation shortfall, maker ratio, funding-carry verdicts, pod-stack netting and SOR plan never
       reach it, and no internal file path appears in its empty states. */
(function (root) {
  "use strict";

  const VERSION = "26.10.2";
  const SAFE_HASH_ROUTE_RE = /^#\/[a-z0-9/_-]*$/i;
  const SLUG_RE = /^[a-z0-9_-]{1,32}$/;
  const EDITION_IDS = Object.freeze(["prime", "intafaced", "terminal"]);
  const MOUNT_REGISTRY = typeof WeakMap === "function" ? new WeakMap() : null;

  /* ------------------------------------------------------------------ pure helpers */
  function deepFreeze(obj) {
    if (obj && typeof obj === "object" && !Object.isFrozen(obj)) {
      Object.keys(obj).forEach(function (k) { deepFreeze(obj[k]); });
      Object.freeze(obj);
    }
    return obj;
  }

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

  function toNum(v, fallback) {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") return fallback;
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function isNum(v) {
    return toNum(v, null) !== null;
  }

  function clamp(n, lo, hi) {
    return Math.min(hi, Math.max(lo, n));
  }

  function round(n, d) {
    const f = Math.pow(10, d);
    return Math.round(n * f) / f;
  }

  function groupInt(intStr) {
    return intStr.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  }

  function fmtFixed(v, d) {
    const n = toNum(v, null);
    if (n === null) return "–";
    const neg = n < 0;
    const s = Math.abs(n).toFixed(d);
    const parts = s.split(".");
    return (neg && Number(s) !== 0 ? "-" : "") + groupInt(parts[0]) + (parts.length > 1 ? "." + parts[1] : "");
  }

  function fmtSigned(v, d) {
    const n = toNum(v, null);
    if (n === null) return "–";
    const s = fmtFixed(n, d);
    return n > 0 && Number(Math.abs(n).toFixed(d)) !== 0 ? "+" + s : s;
  }

  function fmtBp(v, d) {
    const n = toNum(v, null);
    return n === null ? "–" : fmtFixed(n, d === undefined ? 2 : d) + " bp";
  }

  function fmtPct(v, d) {
    const n = toNum(v, null);
    return n === null ? "–" : fmtFixed(n, d === undefined ? 1 : d) + "%";
  }

  function fmtUsd(v, d) {
    const n = toNum(v, null);
    if (n === null) return "–";
    return (n < 0 ? "-$" : "$") + fmtFixed(Math.abs(n), d === undefined ? 0 : d);
  }

  function fmtUsdCompact(v) {
    const n = toNum(v, null);
    if (n === null) return "–";
    const a = Math.abs(n);
    const sign = n < 0 ? "-$" : "$";
    if (a >= 1e9) return sign + trimZeros((a / 1e9).toFixed(2)) + "B";
    if (a >= 1e6) return sign + trimZeros((a / 1e6).toFixed(2)) + "M";
    if (a >= 1e3) return sign + trimZeros((a / 1e3).toFixed(1)) + "k";
    return sign + a.toFixed(0);
  }

  function trimZeros(s) {
    return s.indexOf(".") >= 0 ? s.replace(/\.?0+$/, "") : s;
  }

  function fmtPx(v) {
    const n = toNum(v, null);
    if (n === null || n <= 0) return "–";
    if (n >= 10000) return fmtFixed(n, 0);
    if (n >= 1000) return fmtFixed(n, 1);
    if (n >= 100) return fmtFixed(n, 2);
    if (n >= 10) return fmtFixed(n, 3);
    return fmtFixed(n, 4);
  }

  function safeRoute(raw, fallback) {
    const s = String(raw === null || raw === undefined ? "" : raw).trim();
    if (SAFE_HASH_ROUTE_RE.test(s)) return s;
    return fallback && SAFE_HASH_ROUTE_RE.test(fallback) ? fallback : "#/home";
  }

  function cleanSlug(v) {
    const s = String(v === null || v === undefined ? "" : v).trim().toLowerCase();
    return SLUG_RE.test(s) ? s : "";
  }

  function cleanText(v, max) {
    const s = String(v === null || v === undefined ? "" : v).replace(/[\u0000-\u001f\u007f]/g, " ").trim();
    return s.length > max ? s.slice(0, max - 1) + "…" : s;
  }

  /* Resolve a snapshot from any of the payload shapes the shell hands us (overview, intel workbench,
     intel summary, master desks board). Returns the first object found, else null. */
  function pickSnap(payload, key) {
    const p = isObj(payload) ? payload : {};
    const iw = isObj(p.intel_workbench) ? p.intel_workbench : {};
    const iwSum = isObj(iw.intel_summary) ? iw.intel_summary : {};
    const sum = isObj(p.intel_summary) ? p.intel_summary : {};
    const ov = isObj(p.overview) ? p.overview : {};
    const md = isObj(p.master_desks_board) ? p.master_desks_board : (isObj(iwSum.master_desks_board) ? iwSum.master_desks_board : (isObj(iw.master_desks_board) ? iw.master_desks_board : {}));
    const pools = [p, iw, iwSum, sum, ov, md];
    for (let i = 0; i < pools.length; i++) {
      if (isObj(pools[i][key])) return pools[i][key];
    }
    return null;
  }

  function streamOf(payload) {
    const p = isObj(payload) ? payload : {};
    if (isObj(p.stream)) return p.stream;
    if (isObj(p.streamSnap)) return p.streamSnap;
    if (isObj(p.mids)) return p;
    return {};
  }

  function liveMids(payload) {
    const s = streamOf(payload);
    const m = isObj(s.mids) ? s.mids : null;
    if (!m) return {};
    if (isObj(m.mainnet)) return m.mainnet;
    return m;
  }

  function pill(text, tone) {
    return '<span class="fos-pill' + (tone ? " is-" + esc(tone) : "") + '">' + esc(text) + "</span>";
  }

  function link(label, href) {
    return '<a class="fos-btn is-quiet" href="' + esc(safeRoute(href)) + '">' + esc(label) + " →</a>";
  }

  /* ------------------------------------------------------------------ 1. Edition registry */
  const EDITIONS = deepFreeze({
    prime: {
      id: "prime",
      name: "APEX PRIME",
      short: "PRIME",
      index: "01",
      accent: "#ff6a2b",
      accentName: "Ember",
      tagline: "Full internal fund OS",
      purpose: "Everything we run in-house to manage assets: every desk, engine, book and control.",
      scopeLabel: "INTERNAL · FULL STACK",
      viewerScopeLabel: "INVESTOR · READ-ONLY",
      shield: "FULL ACCESS",
      viewerShield: "READ-ONLY",
      ipFirewall: false,
      ownerOnly: false,
      viewerAllowed: true,
      defaultRoute: "#/home",
      viewerDefaultRoute: "#/home",
      includes: ["All internal desks", "Full module estate", "138-strategy library", "Neural Command", "War Room", "Risk", "Capital & Go-Live", "System & Super-Admin"],
    },
    intafaced: {
      id: "intafaced",
      name: "APEX INTAFACED",
      short: "INTAFACED",
      index: "02",
      accent: "#22e6d6",
      accentName: "Electric Cyan",
      tagline: "In-house MM & Intafaced desk",
      purpose: "Quote, hedge and guard our own market-making book on Intafaced, alongside the 14 execution venues.",
      scopeLabel: "MM DESK · 3-PLANE DESIGN",
      viewerScopeLabel: "MM DESK · OWNER ONLY",
      shield: "3-PLANE",
      viewerShield: "OWNER ONLY",
      ipFirewall: false,
      ownerOnly: true,
      viewerAllowed: false,
      defaultRoute: "#/intafaced",
      viewerDefaultRoute: "#/licensed",
      includes: ["MM quote planner", "Inventory skew", "14-venue hedge network", "Toxic-flow guards", "Launch rules"],
    },
    terminal: {
      id: "terminal",
      name: "APEX TERMINAL",
      short: "TERMINAL",
      index: "03",
      accent: "#f5b544",
      accentName: "Sovereign Gold",
      tagline: "Commercial licensed terminal",
      purpose: "Execution algos, cost-saving tooling and pro charting for clients, with zero proprietary alpha.",
      scopeLabel: "LICENSED · IP FIREWALL",
      viewerScopeLabel: "LICENSED · IP FIREWALL",
      shield: "IP FIREWALL",
      viewerShield: "IP FIREWALL",
      ipFirewall: true,
      ownerOnly: false,
      viewerAllowed: true,
      defaultRoute: "#/licensed",
      viewerDefaultRoute: "#/licensed",
      includes: ["6 execution algos", "TCA & toxicity guard", "Cost & netting toolkit", "Pro charts & L2 depth", "Markets & rates"],
      firewallHides: [
        "Proprietary alpha engines and the strategy library",
        "Private paper, testnet and mainnet execution books",
        "Live trading controls (HALT, FLATTEN, ARM)",
        "Go-Live admin and arming",
        "System logs, phones and jobs",
        "Super-Admin console",
      ],
    },
  });

  /* ------------------------------------------------------------------ 2. Edition navigation (5 workspaces max) */
  const NAV = deepFreeze({
    prime: {
      owner: [
        { id: "home", label: "Home", href: "#/home", icon: "home", q: "Fund pulse, go-live and alerts" },
        { id: "trading", label: "Trading", href: "#/trade/positions", icon: "trade", q: "Positions, performance and the pro terminal" },
        { id: "strategies", label: "Strategies", href: "#/strategies/stacks", icon: "strategies", q: "Strategy library, desks and live signals" },
        { id: "risk", label: "Risk", href: "#/risk/limits", icon: "risk", q: "Limits, stops, kill switches and War Room" },
        { id: "capital", label: "Capital", href: "#/treasury/venues", icon: "treasury", q: "Venues, custody and go-live" },
      ],
      viewer: [
        { id: "home", label: "Home", href: "#/home", icon: "home", q: "Fund pulse (read-only)" },
        { id: "strategies", label: "Strategies", href: "#/strategies/stacks", icon: "strategies", q: "Strategy library (read-only)" },
        { id: "risk", label: "Risk", href: "#/risk/limits", icon: "risk", q: "Limits and risk posture (read-only)" },
        { id: "investor", label: "Investor Room", href: "#/treasury/licensing", icon: "treasury", q: "Investor room and documents" },
        { id: "guide", label: "Guide", href: "#/system/guide", icon: "system", q: "How to read every page" },
      ],
      quickOwner: [
        { id: "neural", label: "Neural Command", href: "#/home/neural" },
        { id: "terminal", label: "Pro Terminal", href: "#/terminal" },
        { id: "markets", label: "Markets", href: "#/markets/moving" },
        { id: "warroom", label: "War Room", href: "#/risk/warroom" },
        { id: "golive", label: "Go-Live", href: "#/treasury/golive" },
        { id: "system", label: "System", href: "#/system/status" },
        { id: "admin", label: "Super-Admin", href: "#/admin" },
        { id: "intafaced", label: "Intafaced MM Desk", href: "#/intafaced" },
        { id: "licensed", label: "Licensed Terminal", href: "#/licensed" },
      ],
      quickViewer: [
        { id: "terminal", label: "Pro Terminal", href: "#/terminal" },
        { id: "markets", label: "Markets", href: "#/markets/moving" },
        { id: "options", label: "Options", href: "#/markets/options" },
      ],
    },
    intafaced: {
      owner: [
        { id: "mm", label: "MM Command", href: "#/intafaced", icon: "neural", q: "Quote planner, skew, hedge network, guards" },
        { id: "terminal", label: "Pro Terminal", href: "#/terminal", icon: "terminal", q: "Candles, overlays and L2 depth" },
        { id: "venues", label: "14-Venue & Arb", href: "#/markets/arb", icon: "markets", q: "Cross-venue spreads and hedge routes" },
        { id: "risk", label: "Risk & Guardrails", href: "#/risk/limits", icon: "risk", q: "Limits, stops and toxic-flow guards" },
        { id: "capital", label: "Capital & Desk", href: "#/treasury/desk", icon: "treasury", q: "Intafaced desk and capital rails" },
      ],
      quickOwner: [
        { id: "venues_custody", label: "Venues & Custody", href: "#/treasury/venues" },
        { id: "golive", label: "Go-Live", href: "#/treasury/golive" },
        { id: "home", label: "Fund Home", href: "#/home" },
      ],
    },
    terminal: {
      all: [
        { id: "hub", label: "Terminal Hub", href: "#/licensed", icon: "home", q: "Market pulse, algos, savings, launchpad" },
        { id: "charts", label: "Pro Charts & Depth", href: "#/terminal", icon: "terminal", q: "Candles, EMA/VWAP/BB and L2 depth" },
        { id: "algos", label: "Execution Algos & TCA", href: "#/licensed/algos", icon: "trade", q: "TWAP, VWAP, IS, POV, Iceberg, SOR" },
        { id: "markets", label: "Markets & Rates", href: "#/markets/moving", icon: "markets", q: "Movers, volatility and USD rates" },
        { id: "research", label: "Data & Research", href: "#/strategies/research", icon: "strategies", q: "Read-only market intelligence" },
      ],
      quick: [
        { id: "options", label: "Options & Vol Surface", href: "#/markets/options" },
        { id: "outcomes", label: "Prediction & Weather Markets", href: "#/markets/outcomes" },
        { id: "costs", label: "Cost & Netting Toolkit", href: "#/licensed/costs" },
      ],
    },
  });

  /* Licensed edition: only these route roots exist. Everything else is behind the IP firewall. */
  const TERMINAL_ALLOWED_ROUTES = deepFreeze(["#/licensed", "#/terminal", "#/markets/moving", "#/markets/options", "#/markets/outcomes", "#/strategies/research", "#/system/guide"]);
  /* Read-only viewers never reach owner pages, in any edition. */
  const VIEWER_DENIED_ROUTES = deepFreeze(["#/admin", "#/intafaced", "#/treasury/golive", "#/treasury/desk", "#/home/launch", "#/system/status", "#/system/jobs", "#/system/phones", "#/system/logs", "#/system/control", "#/system/docs"]);

  function normalizeEdition(rawId, opts) {
    const viewer = !!(opts && opts.viewer);
    const id = String(rawId === null || rawId === undefined ? "" : rawId).trim().toLowerCase();
    if (viewer) return id === "prime" ? "prime" : "terminal";
    return EDITION_IDS.indexOf(id) >= 0 ? id : "prime";
  }

  function getEdition(editionId, opts) {
    return EDITIONS[normalizeEdition(editionId, opts)];
  }

  function routeMatches(path, prefix) {
    return path === prefix || path.indexOf(prefix + "/") === 0;
  }

  function isRouteAllowed(editionId, hash, opts) {
    const viewer = !!(opts && opts.viewer);
    const ed = normalizeEdition(editionId, { viewer: viewer });
    const raw = String(hash === null || hash === undefined ? "" : hash).trim();
    if (!SAFE_HASH_ROUTE_RE.test(raw)) return false;
    const path = raw.length > 2 ? raw.replace(/\/+$/, "") : raw;
    if (ed === "terminal") {
      return TERMINAL_ALLOWED_ROUTES.some(function (p) { return routeMatches(path, p); });
    }
    if (viewer) {
      return !VIEWER_DENIED_ROUTES.some(function (p) { return routeMatches(path, p); });
    }
    return true;
  }

  function resolveRoute(editionId, hash, opts) {
    const viewer = !!(opts && opts.viewer);
    const ed = getEdition(editionId, { viewer: viewer });
    if (isRouteAllowed(ed.id, hash, { viewer: viewer })) return String(hash).trim();
    return viewer ? ed.viewerDefaultRoute : ed.defaultRoute;
  }

  function cloneItems(items, ed, viewer) {
    return arr(items)
      .filter(function (it) { return isRouteAllowed(ed, it.href, { viewer: viewer }); })
      .map(function (it) {
        return { id: it.id, label: it.label, href: safeRoute(it.href), icon: it.icon || "", q: it.q || "" };
      });
  }

  function getEditionNav(editionId, opts) {
    const viewer = !!(opts && opts.viewer);
    const ed = getEdition(editionId, { viewer: viewer });
    let primary;
    let quick;
    if (ed.id === "prime") {
      primary = cloneItems(viewer ? NAV.prime.viewer : NAV.prime.owner, ed.id, viewer);
      quick = cloneItems(viewer ? NAV.prime.quickViewer : NAV.prime.quickOwner, ed.id, viewer);
    } else if (ed.id === "intafaced") {
      primary = cloneItems(NAV.intafaced.owner, ed.id, viewer);
      quick = cloneItems(NAV.intafaced.quickOwner, ed.id, viewer);
    } else {
      primary = cloneItems(NAV.terminal.all, ed.id, viewer);
      quick = cloneItems(NAV.terminal.quick, ed.id, viewer);
    }
    primary = primary.slice(0, 5);
    return {
      edition: ed.id,
      name: ed.name,
      viewer: viewer,
      ipFirewall: ed.ipFirewall,
      defaultRoute: viewer ? ed.viewerDefaultRoute : ed.defaultRoute,
      primary: primary,
      mobile: primary.slice(0, 5),
      quickJump: quick,
      commandPalette: ed.id === "prime" && !viewer ? "ALL_ROUTES" : "EDITION_ROUTES",
    };
  }

  /* ------------------------------------------------------------------ 3. Edition switcher */
  function renderEditionSwitcherHtml(activeId, opts) {
    const o = isObj(opts) ? opts : {};
    const viewer = !!o.viewer;
    const active = normalizeEdition(activeId, { viewer: viewer });
    const ids = viewer ? ["prime", "terminal"] : EDITION_IDS.slice();
    if (o.compact) {
      const ed = EDITIONS[active];
      return (
        '<div class="fos-ed-compact" data-fos-edition-switch="1" data-fos-compact="1" data-edition="' + esc(active) + '" role="group" aria-label="APEX edition">' +
        ids.map(function (id) {
          const e = EDITIONS[id];
          const on = id === active;
          return (
            '<button type="button" class="fos-ed-opt' + (on ? " is-on" : "") + '" data-edition="' + esc(id) + '" data-set-edition="' + esc(id) + '" aria-pressed="' + (on ? "true" : "false") + '" title="' + esc(e.name + " · " + e.tagline) + '">' +
            '<span class="fos-ed-aura" aria-hidden="true"></span>' +
            '<span class="fos-ed-name">' + esc(e.short) + "</span>" +
            "</button>"
          );
        }).join("") +
        '<span class="fos-pill is-accent" data-fos-edition-badge="1">' + esc(viewer ? ed.viewerShield : ed.shield) + "</span>" +
        "</div>"
      );
    }
    return (
      '<nav class="fos-ed-switch" data-fos-edition-switch="1" data-edition="' + esc(active) + '" aria-label="APEX edition">' +
      '<div class="fos-ed-head"><span class="fos-k">Edition</span>' + (viewer ? pill("READ-ONLY", "") : "") + "</div>" +
      ids.map(function (id) {
        const e = EDITIONS[id];
        const on = id === active;
        return (
          '<button type="button" class="fos-ed-opt' + (on ? " is-on" : "") + '" data-edition="' + esc(id) + '" data-set-edition="' + esc(id) + '" aria-pressed="' + (on ? "true" : "false") + '">' +
          '<span class="fos-ed-aura" aria-hidden="true"></span>' +
          '<span class="fos-ed-name">' + esc(e.name) + "</span>" +
          (on ? '<span class="fos-ed-shield">' + esc(viewer ? e.viewerShield : e.shield) + "</span>" : "") +
          '<span class="fos-ed-sub">' + esc(e.tagline) + "</span>" +
          "</button>"
        );
      }).join("") +
      "</nav>"
    );
  }

  /* ------------------------------------------------------------------ 4. Page context ribbon */
  const PAGE_GUIDES = deepFreeze({
    home: { what: "Fund pulse: account status, readiness, live alerts and heartbeat on one screen.", action: ["Open Go-Live", "#/treasury/golive"], viewerAction: ["Open Investor Room", "#/treasury/licensing"] },
    "home/launch": { what: "Launch checklist: what stands between the fund and its first live order.", action: ["Open Go-Live", "#/treasury/golive"] },
    "home/overview": { what: "Research lab: forward tests, studies and the evidence behind each sleeve.", action: ["Open strategies", "#/strategies/stacks"] },
    "home/neural": { what: "Neural Command: the 10-desk live matrix, cross-desk couplings and engine locks.", action: ["Open Risk", "#/risk/limits"] },
    "home/cockpit": { what: "Cockpit: the fund's instruments in one dense view for operators.", action: ["Open Risk", "#/risk/limits"] },
    "home/accounts": { what: "Every account side by side: equity, exposure and freshness.", action: ["Open positions", "#/trade/positions"], viewerAction: ["Open Investor Room", "#/treasury/licensing"] },
    terminal: { what: "Pro terminal: multi-timeframe candles, EMA, VWAP and Bollinger overlays, L2 depth.", action: ["Live movers", "#/markets/moving"] },
    "trade/positions": { what: "What we hold now, restated at the live mid, account by account.", action: ["Open limits", "#/risk/limits"] },
    "trade/performance": { what: "Returns, drawdown and attribution for each book.", action: ["Open positions", "#/trade/positions"] },
    "trade/closed": { what: "Closed trades with fees, slippage and realised result.", action: ["Open performance", "#/trade/performance"] },
    "trade/testnet": { what: "The testnet account: gear, refusals and fills on the test venue.", action: ["Open limits", "#/risk/limits"] },
    "trade/models": { what: "Model books: paper sleeves scored against their rules.", action: ["Open strategies", "#/strategies/stacks"] },
    "markets/moving": { what: "Live 24h movers and volatility across the public tape.", action: ["Open charts", "#/terminal"] },
    "markets/arb": { what: "Cross-venue spreads, funding gaps and hedge routes across the 14 venues.", action: ["Open Risk", "#/risk/limits"] },
    "markets/memes": { what: "Meme-coin flow and listings, watched, never traded blind.", action: ["Live movers", "#/markets/moving"] },
    "markets/options": { what: "Options: vol surface, skew and dealer gamma exposure.", action: ["Open charts", "#/terminal"] },
    "markets/outcomes": { what: "Prediction and weather markets: prices, spreads and settlement dates.", action: ["Live movers", "#/markets/moving"] },
    "strategies/stacks": { what: "Alpha engines: which stacks run, their shares and their evidence.", action: ["Live signals", "#/strategies/predictions"] },
    "strategies/predictions": { what: "Live signals as they print, with their source and time.", action: ["Open alpha engines", "#/strategies/stacks"] },
    "strategies/arsenal": { what: "The full strategy library, searchable by desk, venue and status.", action: ["Open alpha engines", "#/strategies/stacks"] },
    "strategies/research": { what: "Read-only market intelligence and the research registry.", action: ["Open charts", "#/terminal"] },
    "risk/limits": { what: "Limits, exchange stops and kill switches for every money path.", action: ["Open War Room", "#/risk/warroom"] },
    "risk/warroom": { what: "War Room: crisis drills, stress scenarios and the response playbook.", action: ["Open limits", "#/risk/limits"] },
    "treasury/golive": { what: "Go-Live: engineering readiness versus the owner-only account steps.", action: ["Open venues", "#/treasury/venues"] },
    "treasury/venues": { what: "Venues and custody: connection state, probes and keys per venue.", action: ["Open Go-Live", "#/treasury/golive"], viewerAction: ["Open Investor Room", "#/treasury/licensing"] },
    "treasury/licensing": { what: "Investor room: documents, terms and the licensed edition.", action: ["Open Guide", "#/system/guide"] },
    "treasury/balances": { what: "Balances per venue and wallet, as last read.", action: ["Open venues", "#/treasury/venues"] },
    "treasury/portfolio": { what: "Portfolio across books, with exposure by asset.", action: ["Open Risk", "#/risk/limits"] },
    "treasury/desk": { what: "Intafaced desk: capital rails for the market-making book.", action: ["Open MM Command", "#/intafaced"] },
    "system/status": { what: "Is everything running: services, loops and their last heartbeat.", action: ["Open jobs", "#/system/jobs"] },
    "system/guide": { what: "How to read each page, in plain words.", action: ["Back to Home", "#/home"] },
    admin: { what: "Super-Admin: licensees, entitlements and the audit chain.", action: ["Open System", "#/system/status"] },
    intafaced: { what: "MM Command: quote planner, inventory skew, hedge network and toxic-flow guards.", action: ["Open hedge venues", "#/markets/arb"] },
    licensed: { what: "Terminal hub: market pulse, execution algos, cost savings and the charting launchpad.", action: ["Plan an execution", "#/licensed/algos"] },
    "licensed/algos": { what: "Execution algos and TCA: plan a parent order and see its cost before you trade.", action: ["Open charts", "#/terminal"] },
    "licensed/costs": { what: "Cost and netting toolkit: rates, fee compression and execution quality.", action: ["Plan an execution", "#/licensed/algos"] },
  });

  function renderPageGuideBannerHtml(sec, tab, editionId, opts) {
    const viewer = !!(opts && opts.viewer);
    const ed = getEdition(editionId, { viewer: viewer });
    const s = cleanSlug(sec) || "home";
    const t = cleanSlug(tab);
    const key = t ? s + "/" + t : s;
    const route = "#/" + key;
    const guide = PAGE_GUIDES[key] || PAGE_GUIDES[s] || null;
    const navHome = getEditionNav(ed.id, { viewer: viewer }).primary[0];
    const homeRoute = viewer ? ed.viewerDefaultRoute : ed.defaultRoute;
    let what;
    let action;
    const inScope = isRouteAllowed(ed.id, route, { viewer: viewer });
    if (!inScope) {
      what = ed.ipFirewall
        ? "Behind the IP firewall: this workspace is not part of the licensed edition."
        : "Owner-only workspace: not available on a read-only link.";
      action = ["Back to " + (navHome ? navHome.label : "Home"), homeRoute];
    } else if (guide) {
      what = guide.what;
      action = viewer && guide.viewerAction ? guide.viewerAction : guide.action;
      if (!isRouteAllowed(ed.id, action[1], { viewer: viewer })) action = ["Back to " + (navHome ? navHome.label : "Home"), homeRoute];
    } else {
      what = "Workspace: " + s + (t ? " / " + t : "") + ".";
      action = ["Back to " + (navHome ? navHome.label : "Home"), homeRoute];
    }
    return (
      '<div class="fos-ribbon" data-fos-page-ribbon="1" data-edition="' + esc(ed.id) + '" data-fos-page="' + esc(key) + '" data-fos-in-scope="' + (inScope ? "1" : "0") + '" role="note">' +
      '<span class="fos-idx">' + esc(ed.index) + " //</span>" +
      '<span class="fos-ribbon-what">' + esc(what) + "</span>" +
      '<span class="fos-ribbon-scope">' + pill(ed.name, "accent") + pill(viewer ? ed.viewerScopeLabel : ed.scopeLabel, "") + "</span>" +
      '<a class="fos-ribbon-cta" href="' + esc(safeRoute(action[1], homeRoute)) + '">' + esc(action[0]) + " →</a>" +
      "</div>"
    );
  }

  /* ------------------------------------------------------------------ 5. PRIME Home lens bar */
  const PRIME_LENSES = deepFreeze([
    { id: "pulse", index: "01", label: "Executive Pulse", sub: "NAV & account status · Pre-Account Dual Meter · Alert Triage · Live Heartbeat", blocks: ["account_status", "pre_account_dual_meter", "alert_triage", "live_heartbeat"] },
    { id: "golive", index: "02", label: "Go-Live & 14 Venues", sub: "Stage 1 Zero-Cap 4 Chains · 14-Venue Global Connector · Pre-Funding Readiness", blocks: ["zero_cap_4chain", "multi_venue_connector", "pre_funding_readiness"] },
    { id: "alpha", index: "03", label: "Alpha & Performance", sub: "Cherry-Pick P2 OOS · 167-Strategy Leaderboard · Resurrection Lab · 138-Strategy Organizer", blocks: ["cherry_pick", "perf_ledger", "resurrection", "strategy_organizer"] },
    { id: "desks", index: "04", label: "Neural & 10 Desks", sub: "10-Desk Live Matrix · 15 Cross-Desk Couplings · 13/13 Rust & 18/18 MEV Lock · 16-Pillar Coverage", blocks: ["desk_matrix", "couplings", "engine_locks", "pillar_coverage"] },
    { id: "all", index: "", label: "Full Stack", sub: "Every lens together, for power users and deep audit", blocks: ["*"] },
  ]);
  const LENS_IDS = PRIME_LENSES.map(function (l) { return l.id; });

  function normalizeLens(v) {
    const s = String(v === null || v === undefined ? "" : v).trim().toLowerCase();
    return LENS_IDS.indexOf(s) >= 0 ? s : "pulse";
  }

  function lensBlocks(lensId) {
    const id = normalizeLens(lensId);
    if (id === "all") return PRIME_LENSES.filter(function (l) { return l.id !== "all"; }).reduce(function (acc, l) { return acc.concat(l.blocks); }, []);
    return PRIME_LENSES.filter(function (l) { return l.id === id; })[0].blocks.slice();
  }

  function renderPrimeLensBarHtml(activeLens, counts) {
    const active = normalizeLens(activeLens);
    const c = isObj(counts) ? counts : {};
    return (
      '<div class="fos-lens-bar" data-fos-home-lenses="1" data-edition="prime" role="tablist" aria-label="Home lenses">' +
      PRIME_LENSES.map(function (l) {
        const on = l.id === active;
        const raw = c[l.id];
        const badge = raw === null || raw === undefined || raw === "" ? "" : cleanText(raw, 24);
        return (
          '<button type="button" class="fos-lens' + (on ? " is-on" : "") + '" role="tab" aria-selected="' + (on ? "true" : "false") + '" data-fos-lens="' + esc(l.id) + '">' +
          '<span class="fos-lens-label"><span>' + (l.index ? '<span class="fos-idx">' + esc(l.index) + " ·</span> " : "") + esc(l.label) + "</span>" +
          (badge ? '<span class="fos-lens-count">' + esc(badge) + "</span>" : "") +
          "</span>" +
          '<span class="fos-lens-sub">' + esc(l.sub) + "</span>" +
          "</button>"
        );
      }).join("") +
      "</div>"
    );
  }

  /* ------------------------------------------------------------------ 6. Locked Intafaced facts (AGENTS.md, locked 2026-11-23) */
  const INTAFACED_SPEC = deepFreeze({
    perp_builder_fee: "0.025%",
    perp_taker_all_in: "0.070%",
    spot_builder_fee: "0.10%",
    default_slippage: "2%",
    sl_reduce_only_slippage: "10%",
    one_click_cap: "$10,000",
    margin_warning: "80%",
    fx_markup: "0%",
    referrals: "20% / 10%",
    launch: "Self-custody HL routed launch",
    host: "beta.intafaced.com",
    perp_builder_bp: 2.5,
    perp_taker_all_in_bp: 7.0,
    spot_builder_bp: 10.0,
  });

  /* Hyperliquid base-tier perp fees (docs/GROUND_TRUTH.md; venue_profiles.py: unverified base tier). */
  const HL_BASE = deepFreeze({ taker_bp: 4.5, maker_bp: 1.5 });

  const ISOLATION_TEXT = "3-PLANE DESIGN · APEX Unified-Mode MM Account ≠ Intafaced Standard-Mode Builder Address · Zero Individual Customer Order Read · Zero Custody of Customer Funds";

  /* ------------------------------------------------------------------ 7. MM quote planner (Avellaneda-Stoikov, bps from mid) */
  const MM_SYMBOLS = deepFreeze({
    BTC: { sigma_bps: 45 },
    ETH: { sigma_bps: 60 },
    SOL: { sigma_bps: 90 },
    HYPE: { sigma_bps: 120 },
  });
  const MM_SYMBOL_IDS = Object.keys(MM_SYMBOLS);
  const MM_LIMITS = deepFreeze({
    half_spread_bps: { min: 0.5, max: 50, step: 0.5, def: 4 },
    skew_pct: { min: -100, max: 100, step: 5, def: 0 },
    size_usd: { min: 1000, max: 100000, step: 1000, def: 10000 },
    gamma: { min: 0.01, max: 1, step: 0.01, def: 0.1 },
  });

  function normalizeMmState(raw) {
    const r = isObj(raw) ? raw : {};
    const sym = String(r.symbol || "").trim().toUpperCase();
    const out = { symbol: MM_SYMBOL_IDS.indexOf(sym) >= 0 ? sym : "BTC" };
    Object.keys(MM_LIMITS).forEach(function (k) {
      const lim = MM_LIMITS[k];
      out[k] = clamp(toNum(r[k], lim.def), lim.min, lim.max);
    });
    return out;
  }

  function mmMidFor(payload, symbol) {
    const mids = liveMids(payload);
    const live = toNum(mids[symbol], null);
    if (live !== null && live > 0) return { mid: live, provenance: "LIVE PUBLIC MID", source: "Hyperliquid mainnet public stream", live: true };
    const mm = pickSnap(payload, "mm_quoting");
    const rows = mm && mm.available ? arr(mm.markets) : [];
    for (let i = 0; i < rows.length; i++) {
      const row = rows[i];
      if (!isObj(row)) continue;
      const rs = String(row.symbol || row.coin || "").toUpperCase().replace(/-PERP$|USDT?$|-USD$/, "");
      const m = toNum(row.mid !== undefined ? row.mid : row.mid_px, null);
      if (rs === symbol && m !== null && m > 0) return { mid: m, provenance: "SNAPSHOT MID", source: "state/mm_quoting.json", live: false };
    }
    return { mid: null, provenance: "NO LIVE MID", source: "Quotes shown in bp from mid until a live mid arrives", live: false };
  }

  function computeMmQuote(raw, payload) {
    const st = normalizeMmState(raw);
    const sigma = MM_SYMBOLS[st.symbol].sigma_bps;
    const q = st.skew_pct / 100;
    const invPremium = (st.gamma * sigma * sigma) / 200;
    const half = st.half_spread_bps + invPremium;
    const rawShift = (-q * st.gamma * sigma * sigma) / 100;
    const maxShift = Math.max(0, half - 0.5);
    const shift = clamp(rawShift, -maxShift, maxShift);
    const bidBps = shift - half;
    const askBps = shift + half;
    const makerBp = HL_BASE.maker_bp;
    const spreadBps = 2 * half;
    const netCapture = spreadBps - 2 * makerBp;
    const tolerance = half - makerBp;
    const bidSize = st.size_usd * (1 - 0.5 * q);
    const askSize = st.size_usd * (1 + 0.5 * q);
    const roundTripUsd = (Math.min(bidSize, askSize) * netCapture) / 1e4;
    const midInfo = mmMidFor(payload, st.symbol);
    const mid = midInfo.mid;
    return {
      state: st,
      sigma_bps: sigma,
      inventory_q: round(q, 4),
      inventory_premium_bps: round(invPremium, 4),
      half_spread_total_bps: round(half, 4),
      reservation_shift_bps: round(shift, 4),
      skew_capped: Math.abs(rawShift) > maxShift + 1e-12,
      bid_bps: round(bidBps, 4),
      ask_bps: round(askBps, 4),
      spread_bps: round(spreadBps, 4),
      maker_fee_bps: makerBp,
      taker_all_in_bps: INTAFACED_SPEC.perp_taker_all_in_bp,
      net_capture_bps: round(netCapture, 4),
      breakeven_adverse_bps: round(tolerance, 4),
      bid_size_usd: round(bidSize, 2),
      ask_size_usd: round(askSize, 2),
      round_trip_usd: round(roundTripUsd, 2),
      mid: mid,
      mid_provenance: midInfo.provenance,
      mid_source: midInfo.source,
      mid_live: midInfo.live,
      bid_px: mid ? mid * (1 + bidBps / 1e4) : null,
      ask_px: mid ? mid * (1 + askBps / 1e4) : null,
      reservation_px: mid ? mid * (1 + shift / 1e4) : null,
      edge_state: netCapture <= 0 ? "NEGATIVE" : tolerance < 1 ? "THIN" : "POSITIVE",
    };
  }

  function renderMmLadderSvg(m) {
    const W = 560;
    const H = 172;
    const padL = 12;
    const padR = 12;
    const top = 18;
    const base = 132;
    const span = Math.max(10, Math.max(Math.abs(m.bid_bps), Math.abs(m.ask_bps)) * 1.55 + 2);
    const plotW = W - padL - padR;
    const x = function (bps) { return padL + ((bps + span) / (2 * span)) * plotW; };
    const step = Math.max(0.75, m.half_spread_total_bps * 0.45);
    const levels = [1, 0.68, 0.42];
    const maxSize = Math.max(m.bid_size_usd, m.ask_size_usd, 1);
    const barW = Math.max(6, Math.min(22, (plotW / (2 * span)) * step * 0.6));
    let bars = "";
    levels.forEach(function (f, i) {
      const bx = x(m.bid_bps - i * step);
      const ax = x(m.ask_bps + i * step);
      const bh = ((m.bid_size_usd * f) / maxSize) * (base - top - 14);
      const ah = ((m.ask_size_usd * f) / maxSize) * (base - top - 14);
      bars += '<rect class="fos-svg-bid" x="' + fmtSvg(bx - barW / 2) + '" y="' + fmtSvg(base - bh) + '" width="' + fmtSvg(barW) + '" height="' + fmtSvg(bh) + '"></rect>';
      bars += '<rect class="fos-svg-ask" x="' + fmtSvg(ax - barW / 2) + '" y="' + fmtSvg(base - ah) + '" width="' + fmtSvg(barW) + '" height="' + fmtSvg(ah) + '"></rect>';
    });
    const ticks = [-span, -span / 2, 0, span / 2, span];
    const tickSvg = ticks.map(function (t) {
      const tx = x(t);
      return '<line class="fos-svg-grid" x1="' + fmtSvg(tx) + '" y1="' + base + '" x2="' + fmtSvg(tx) + '" y2="' + (base + 4) + '"></line>' +
        '<text x="' + fmtSvg(tx) + '" y="' + (base + 16) + '" text-anchor="middle" class="fos-svg-k">' + esc(fmtSigned(t, span >= 20 ? 0 : 1)) + "</text>";
    }).join("");
    const mx = x(0);
    const rx = x(m.reservation_shift_bps);
    return (
      '<svg viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc("Two-sided quote ladder: bid " + fmtFixed(m.bid_bps, 2) + " bp, ask " + fmtSigned(m.ask_bps, 2) + " bp from mid") + '" data-fos-mm-ladder="1" preserveAspectRatio="xMidYMid meet">' +
      '<line class="fos-svg-grid" x1="' + padL + '" y1="' + base + '" x2="' + (W - padR) + '" y2="' + base + '"></line>' +
      tickSvg +
      bars +
      '<line class="fos-svg-mid" x1="' + fmtSvg(mx) + '" y1="' + top + '" x2="' + fmtSvg(mx) + '" y2="' + base + '"></line>' +
      '<line class="fos-svg-res" x1="' + fmtSvg(rx) + '" y1="' + (top - 4) + '" x2="' + fmtSvg(rx) + '" y2="' + base + '"></line>' +
      '<text x="' + fmtSvg(mx) + '" y="' + (top - 6) + '" text-anchor="middle" class="fos-svg-k">MID</text>' +
      '<text x="' + fmtSvg(rx) + '" y="' + (top + 8) + '" text-anchor="' + (rx >= mx ? "start" : "end") + '" class="is-accent" dx="' + (rx >= mx ? 4 : -4) + '">RES ' + esc(fmtSigned(m.reservation_shift_bps, 2)) + "</text>" +
      '<text x="' + fmtSvg(x(m.bid_bps)) + '" y="' + (base + 30) + '" text-anchor="middle">BID ' + esc(fmtFixed(m.bid_bps, 2)) + "</text>" +
      '<text x="' + fmtSvg(x(m.ask_bps)) + '" y="' + (base + 30) + '" text-anchor="middle">ASK ' + esc(fmtSigned(m.ask_bps, 2)) + "</text>" +
      "</svg>"
    );
  }

  function fmtSvg(n) {
    return Number.isFinite(n) ? String(round(n, 2)) : "0";
  }

  function stat(label, value, tone, sub) {
    return (
      '<div class="fos-stat">' +
      '<span class="fos-k">' + esc(label) + "</span>" +
      '<span class="fos-num' + (tone ? " is-" + esc(tone) : "") + '">' + esc(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + esc(sub) + "</span>" : "") +
      "</div>"
    );
  }

  function renderMmOutputHtml(m) {
    const edgeTone = m.edge_state === "NEGATIVE" ? "crit" : m.edge_state === "THIN" ? "warn" : "ok";
    const hasMid = m.mid !== null && m.mid !== undefined;
    return (
      '<div class="fos-stats">' +
      stat("Bid", hasMid ? fmtPx(m.bid_px) : fmtFixed(m.bid_bps, 2) + " bp", "ok", hasMid ? fmtFixed(m.bid_bps, 2) + " bp · " + fmtUsdCompact(m.bid_size_usd) : fmtUsdCompact(m.bid_size_usd)) +
      stat("Ask", hasMid ? fmtPx(m.ask_px) : fmtSigned(m.ask_bps, 2) + " bp", "crit", hasMid ? fmtSigned(m.ask_bps, 2) + " bp · " + fmtUsdCompact(m.ask_size_usd) : fmtUsdCompact(m.ask_size_usd)) +
      stat("Reservation shift", fmtSigned(m.reservation_shift_bps, 2) + " bp", "", hasMid ? "Res px " + fmtPx(m.reservation_px) : (m.skew_capped ? "Capped to stay post-only" : "Inventory-driven")) +
      stat("Quoted spread", fmtFixed(m.spread_bps, 2) + " bp", "", "incl. " + fmtFixed(m.inventory_premium_bps, 2) + " bp inventory premium") +
      stat("Net capture / round trip", fmtFixed(m.net_capture_bps, 2) + " bp", edgeTone, "after 2 × " + fmtFixed(m.maker_fee_bps, 1) + " bp maker") +
      stat("Adverse-selection room", fmtFixed(m.breakeven_adverse_bps, 2) + " bp", edgeTone, "per fill, before the spread is gone") +
      stat("Taker all-in (Intafaced)", fmtFixed(m.taker_all_in_bps, 1) + " bp", "", INTAFACED_SPEC.perp_taker_all_in + " = HL 0.045% + 0.025% builder") +
      stat("Model round trip", fmtUsd(m.round_trip_usd, 2), edgeTone, "MODEL · not P&L") +
      "</div>" +
      '<div class="fos-viz">' + renderMmLadderSvg(m) + "</div>" +
      '<p class="fos-prov">' + esc(m.mid_provenance + " · " + m.mid_source + " · σ " + m.sigma_bps + " bp/√h (model) · maker " + fmtFixed(m.maker_fee_bps, 1) + " bp HL base tier (unverified)" + (m.skew_capped ? " · SKEW CAPPED" : "")) + "</p>"
    );
  }

  function rangeCtrl(group, key, label, lim, value, readout) {
    return (
      '<label class="fos-ctrl">' +
      '<span class="fos-ctrl-row"><span class="fos-k">' + esc(label) + '</span><span class="fos-readout" data-fos-readout="' + esc(group + ":" + key) + '">' + esc(readout) + "</span></span>" +
      '<input type="range" class="fos-range" data-' + esc(group) + '-control="' + esc(key) + '" min="' + esc(lim.min) + '" max="' + esc(lim.max) + '" step="' + esc(lim.step) + '" value="' + esc(value) + '" aria-label="' + esc(label) + '">' +
      "</label>"
    );
  }

  function mmReadout(key, v) {
    if (key === "half_spread_bps") return fmtFixed(v, 1) + " bp";
    if (key === "skew_pct") return fmtSigned(v, 0) + "%";
    if (key === "size_usd") return fmtUsdCompact(v);
    return fmtFixed(v, 2);
  }

  function renderMmPlannerHtml(payload, mmRaw) {
    const m = computeMmQuote(mmRaw, payload);
    const st = m.state;
    const symButtons = MM_SYMBOL_IDS.map(function (s) {
      const on = s === st.symbol;
      return '<button type="button" class="' + (on ? "is-on" : "") + '" data-mm-control="symbol" data-value="' + esc(s) + '" aria-pressed="' + (on ? "true" : "false") + '">' + esc(s) + "</button>";
    }).join("");
    return (
      '<section class="fos-plate" data-fos-mm-planner="1" aria-label="Market-making quote planner">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">03 //</span> Avellaneda-Stoikov Quote &amp; Inventory Skew</h3>' +
      '<span class="fos-sim-label">INTERACTIVE MM QUOTE PLANNER · ZERO LIVE ORDERS SENT</span></div>' +
      '<div class="fos-mm">' +
      '<div class="fos-ctrls">' +
      '<div class="fos-ctrl"><span class="fos-k">Symbol</span><div class="fos-seg" role="group" aria-label="Symbol" data-fos-group="mm:symbol">' + symButtons + "</div></div>" +
      rangeCtrl("mm", "half_spread_bps", "Base half-spread", MM_LIMITS.half_spread_bps, st.half_spread_bps, mmReadout("half_spread_bps", st.half_spread_bps)) +
      rangeCtrl("mm", "skew_pct", "Inventory skew", MM_LIMITS.skew_pct, st.skew_pct, mmReadout("skew_pct", st.skew_pct)) +
      rangeCtrl("mm", "size_usd", "Order size", MM_LIMITS.size_usd, st.size_usd, mmReadout("size_usd", st.size_usd)) +
      rangeCtrl("mm", "gamma", "Risk aversion γ", MM_LIMITS.gamma, st.gamma, mmReadout("gamma", st.gamma)) +
      "</div>" +
      '<div class="fos-out" data-fos-mm-output="1" aria-live="polite">' + renderMmOutputHtml(m) + "</div>" +
      "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 8. Edition 2 workspace: APEX INTAFACED */
  const VENUE_ROLES = deepFreeze({
    hyperliquid: "Primary Hedge · Routing Rail",
    bybit_v5: "Primary Hedge",
    okx_v5: "Primary Hedge",
    binance_usdm: "Primary Hedge",
    coinbase_adv: "Primary Hedge",
    evm_flash_mev: "Zero-Cap Arb",
    solana_jito_kamino: "Zero-Cap Arb",
    sui_atomic_ptb: "Zero-Cap Arb",
    hyperevm_atomic: "Zero-Cap Arb",
    deribit: "Options Hedge",
    ibkr: "Macro Hedge",
    upbit: "Regional Premium",
    polymarket_kalshi: "Event Data",
    defi_yield_rails: "Treasury Yield",
  });

  const FALLBACK_VENUES = deepFreeze([
    { venue_id: "evm_flash_mev", display_name: "EVM atomic flash MEV", tier: 1 },
    { venue_id: "solana_jito_kamino", display_name: "Solana atomic (Jito, Kamino, marginfi)", tier: 1 },
    { venue_id: "sui_atomic_ptb", display_name: "Sui atomic PTB", tier: 1 },
    { venue_id: "hyperevm_atomic", display_name: "HyperEVM atomic", tier: 1 },
    { venue_id: "bybit_v5", display_name: "Bybit V5", tier: 2 },
    { venue_id: "okx_v5", display_name: "OKX V5", tier: 2 },
    { venue_id: "hyperliquid", display_name: "Hyperliquid", tier: 2 },
    { venue_id: "binance_usdm", display_name: "Binance USD-M", tier: 2 },
    { venue_id: "coinbase_adv", display_name: "Coinbase Advanced & Intl", tier: 2 },
    { venue_id: "deribit", display_name: "Deribit", tier: 3 },
    { venue_id: "ibkr", display_name: "Interactive Brokers", tier: 3 },
    { venue_id: "upbit", display_name: "Upbit", tier: 3 },
    { venue_id: "polymarket_kalshi", display_name: "Polymarket & Kalshi", tier: 3 },
    { venue_id: "defi_yield_rails", display_name: "DeFi yield rails", tier: 3 },
  ]);

  function probeTone(p) {
    const s = String(p || "").toUpperCase();
    if (s === "PASS") return "ok";
    if (s === "FAIL" || s === "ERROR") return "crit";
    if (s.indexOf("REFUSED") === 0 || s.indexOf("BLOCK") >= 0) return "crit";
    if (s === "PARTIAL" || s === "DEGRADED") return "warn";
    return "";
  }

  function kpi(idx, label, value, tone, sub, prov) {
    return (
      '<div class="fos-kpi' + (tone ? " is-" + esc(tone) : "") + '">' +
      '<span class="fos-k">' + (idx ? '<span class="fos-idx">' + esc(idx) + "</span> " : "") + esc(label) + "</span>" +
      '<span class="fos-num fos-num-hero fos-kpi-v">' + esc(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + esc(sub) + "</span>" : "") +
      (prov ? '<span class="fos-prov">' + esc(prov) + "</span>" : "") +
      "</div>"
    );
  }

  function connectorSummary(payload) {
    const mv = pickSnap(payload, "multi_venue_golive_connector");
    const sum = mv && isObj(mv.summary) ? mv.summary : null;
    const venues = mv ? arr(mv.venues).filter(isObj) : [];
    return { snap: mv, summary: sum, venues: venues };
  }

  function nettingPct(payload) {
    const pd = pickSnap(payload, "composable_pod_stack");
    if (!pd || pd.available !== true) return { pct: null, snap: pd };
    const cmp = isObj(pd.comparison) ? pd.comparison : {};
    return { pct: toNum(cmp.fee_spread_reduction_pct, null), snap: pd };
  }

  function renderIntafacedKpis(payload) {
    const mm = pickSnap(payload, "mm_quoting");
    const mmOk = !!(mm && mm.available);
    const mmTone = mmOk ? (String(mm.status).toUpperCase() === "CRIT" ? "crit" : String(mm.status).toUpperCase() === "WARN" ? "warn" : "ok") : "muted";
    const mmVal = mmOk ? fmtBp(mm.net_edge_bps, 2) : "Standby";
    const mmSub = mmOk
      ? String(toNum(mm.quoted_markets, 0)) + "/" + String(toNum(mm.market_count, 0)) + " markets quoted · flow " + cleanText(mm.toxicity_regime || "UNKNOWN", 32)
      : "Awaiting state/mm_quoting.json";
    const cs = connectorSummary(payload);
    const s = cs.summary;
    const venuesActive = s ? toNum(s.active_venues_count, cs.venues.length) : null;
    const epPass = s ? toNum(s.public_api_endpoints_passed, null) : null;
    const epTotal = s ? toNum(s.public_api_endpoints_total, null) : null;
    const hedgeVal = s ? String(venuesActive) + "/14 venues" : "Standby";
    const hedgeSub = s && epTotal !== null && epTotal > 0 ? String(epPass === null ? 0 : epPass) + "/" + String(epTotal) + " public endpoints PASS" : (s ? "Public probes not run yet" : "Awaiting state/multi_venue_golive_connector.json");
    const hedgeTone = s ? (epTotal && epPass === epTotal ? "ok" : "warn") : "muted";
    const net = nettingPct(payload);
    const netVal = net.pct !== null ? "-" + fmtFixed(Math.abs(net.pct), 1) + "%" : "Standby";
    return (
      '<div class="fos-kpis" data-fos-intafaced-kpis="1">' +
      kpi("01", "MM spread & quoting", mmVal, mmTone, mmSub, mmOk ? "LIVE SNAPSHOT · net MM edge" : "") +
      kpi("02", "Native fee spec", INTAFACED_SPEC.perp_builder_fee + " perp", "", INTAFACED_SPEC.perp_taker_all_in + " all-in taker · " + INTAFACED_SPEC.spot_builder_fee + " spot", "LOCKED SPEC") +
      kpi("03", "Cross-venue hedge network", hedgeVal, hedgeTone, hedgeSub, s ? "LIVE SNAPSHOT · connector" : "") +
      kpi("04", "Center Book netting", netVal, net.pct !== null ? "ok" : "muted", net.pct !== null ? "fee & spread drag vs standalone pods" : "Awaiting state/composable_pod_stack.json", net.pct !== null ? "SNAPSHOT · composable pod stack" : "") +
      "</div>"
    );
  }

  function renderIntafacedRulesHtml() {
    const rules = [
      ["Perp builder fee", INTAFACED_SPEC.perp_builder_fee, INTAFACED_SPEC.perp_taker_all_in + " all-in taker"],
      ["Spot builder fee", INTAFACED_SPEC.spot_builder_fee, "per spot fill"],
      ["Default slippage", INTAFACED_SPEC.default_slippage, INTAFACED_SPEC.sl_reduce_only_slippage + " for SL / reduce-only"],
      ["One-click cap", INTAFACED_SPEC.one_click_cap, "default per order"],
      ["Margin warning", INTAFACED_SPEC.margin_warning, "of margin used"],
      ["Transfer / card FX markup", INTAFACED_SPEC.fx_markup, "no markup"],
      ["Referrals", INTAFACED_SPEC.referrals, "lifetime, volume-capped"],
      ["Launch rail", "Self-custody", "HL routed · " + INTAFACED_SPEC.host],
      ["Risk limits", "Questionnaire", "from the trader questionnaire, never Blueprint"],
      ["Screening", "4 lists", "OpenSanctions + blocked regions"],
      ["Copy trading v1", "Fee share", "trading-fee share only"],
    ];
    return (
      '<section class="fos-plate" data-fos-intafaced-rules="1" aria-label="Intafaced launch rules">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">04 //</span> Launch Rules &amp; Guardrails</h3>' + pill("LOCKED 2026-11-23", "accent") + "</div>" +
      '<ul class="fos-rules">' +
      rules.map(function (r) {
        return '<li><span class="fos-k">' + esc(r[0]) + '</span><span class="fos-num fos-num-md">' + esc(r[1]) + '</span><span class="fos-sub">' + esc(r[2]) + "</span></li>";
      }).join("") +
      "</ul>" +
      '<p class="fos-prov">Product and money rules belong to the Intafaced product owner; APEX reads them, never changes them.</p>' +
      "</section>"
    );
  }

  function renderHedgeMatrixHtml(payload) {
    const cs = connectorSummary(payload);
    const live = cs.venues.length > 0;
    const rows = live ? cs.venues.filter(function (v) { return String(v.status || "ACTIVE").toUpperCase() === "ACTIVE"; }) : FALLBACK_VENUES.slice();
    const native =
      '<tr class="is-native"><td><b>Intafaced Exchange</b><div class="fos-sub">' + esc(INTAFACED_SPEC.host + " · " + INTAFACED_SPEC.launch) + "</div></td>" +
      "<td>" + pill("NATIVE", "accent") + "</td><td>Native Venue</td><td>" + pill("BUILDER ROUTE", "accent") + "</td></tr>";
    const body = rows.map(function (v) {
      const id = cleanSlug(v.venue_id);
      const tier = toNum(v.tier, null);
      const probe = live ? cleanText(v.public_api_probe || "NOT_PROBED", 32) : "AWAITING SNAPSHOT";
      return (
        "<tr><td><b>" + esc(cleanText(v.display_name || id || "Venue", 80)) + "</b>" + (id ? '<div class="fos-sub fos-mono">' + esc(id) + "</div>" : "") + "</td>" +
        "<td>" + pill(tier !== null ? "TIER " + String(tier) : "TIER –", tier === 1 ? "info" : "") + "</td>" +
        "<td>" + esc(VENUE_ROLES[id] || "Liquidity") + "</td>" +
        "<td>" + pill(probe.replace(/_/g, " "), probeTone(probe)) + "</td></tr>"
      );
    }).join("");
    return (
      '<section class="fos-plate" data-fos-hedge-matrix="1" aria-label="Parallel 14-venue hedge and liquidity matrix">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">05 //</span> Parallel 14-Venue Hedge &amp; Liquidity Matrix</h3>' +
      pill(live ? "LIVE SNAPSHOT" : "CONNECTOR STANDBY", live ? "ok" : "") + "</div>" +
      '<div class="fos-scroll"><table class="fos-table"><thead><tr><th>Venue</th><th>Tier</th><th>Role</th><th>Public probe</th></tr></thead><tbody>' +
      native + body +
      "</tbody></table></div>" +
      '<div class="fos-jump">' + link("Pro Terminal", "#/terminal") + link("Venue Arb", "#/markets/arb") + link("Risk Limits", "#/risk/limits") + link("Treasury Desk", "#/treasury/desk") + "</div>" +
      '<p class="fos-prov">' + esc(live ? "state/multi_venue_golive_connector.json · probes are public market-data endpoints only · zero orders" : "Run the multi-venue connector refresh to load probes; venue names shown without status.") + "</p>" +
      "</section>"
    );
  }

  function renderToxicStripHtml(payload) {
    const lq = pickSnap(payload, "liq_squeeze");
    const rg = pickSnap(payload, "regime");
    const tca = pickSnap(payload, "tca");
    const sla = pickSnap(payload, "venue_sla");
    const cells = [];
    if (lq && lq.available) {
      const cas = toNum(lq.long_cascade_count, 0) + toNum(lq.imminent_squeeze_count, 0);
      cells.push(["O2 · Cascade veto", cas > 0 ? "VETO ARMED" : "CLEAR", cas > 0 ? "warn" : "ok", String(cas) + " cascade / squeeze signals"]);
    } else {
      cells.push(["O2 · Cascade veto", "STANDBY", "", "Awaiting liquidation radar snapshot"]);
    }
    if (rg && rg.available) {
      const fc = rg.fail_closed === true;
      const vr = toNum(rg.vol_ratio, null);
      const hot = vr !== null && vr > 1.5;
      cells.push(["O4 · Vol regime guard", fc ? "FAIL-CLOSED" : hot ? "GUARD ACTIVE" : "NORMAL", fc ? "crit" : hot ? "warn" : "ok", cleanText(rg.regime || "regime", 32) + (vr !== null ? " · vol ratio " + fmtFixed(vr, 2) : "")]);
    } else {
      cells.push(["O4 · Vol regime guard", "STANDBY", "", "Awaiting regime detector snapshot"]);
    }
    const mk = tca && tca.available ? toNum(tca.avg_markout_30s_bp, null) : null;
    if (mk !== null) {
      cells.push(["TCA · 30s markout", fmtSigned(mk, 2) + " bp", mk < -5 ? "crit" : mk < -2.5 ? "warn" : "ok", "toxic below -5 bp"]);
    } else {
      cells.push(["TCA · 30s markout", "STANDBY", "", "toxic below -5 bp · awaiting TCA report"]);
    }
    const head = sla && sla.available ? toNum(sla.min_rate_limit_headroom_pct !== undefined ? sla.min_rate_limit_headroom_pct : sla.rate_limit_headroom_pct, null) : null;
    if (head !== null) {
      cells.push(["Rate-limit headroom", fmtPct(head, 0), head < 20 ? "crit" : head < 40 ? "warn" : "ok", "weakest venue budget"]);
    } else {
      cells.push(["Rate-limit headroom", "STANDBY", "", "Awaiting venue SLA telemetry"]);
    }
    return (
      '<section class="fos-plate" data-fos-toxic-strip="1" aria-label="Toxic-flow and MM protection">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">06 //</span> Toxic-Flow &amp; MM Protection</h3>' + pill("GUARDS", "") + "</div>" +
      '<div class="fos-toxic">' +
      cells.map(function (c) {
        return '<div><span class="fos-k">' + esc(c[0]) + '</span><span class="fos-num fos-num-md' + (c[2] ? " is-" + esc(c[2]) : "") + '">' + esc(c[1]) + '</span><span class="fos-sub">' + esc(c[3]) + "</span></div>";
      }).join("") +
      "</div>" +
      "</section>"
    );
  }

  /* Wave 41-F: Edition 2 live binding to the sealed Wave 41-E desk snapshot (payload.frontier_engines_v22_1.intafaced_mm_desk). app.js
     hands this roll-up over only for APEX PRIME / APEX INTAFACED; the licensed edition never receives it. Absent, the desk says so. */
  /* W66: isolation pill state from what the sealed desk check returned, never from constants. FAILED only when a check
     actually failed (BREACH, any FAIL, customer funds held or customer order inputs read); VERIFIED only when the payload
     says ISOLATED with three_plane_isolated true; everything else (NOT_CHECKED, missing, unknown) is NOT CHECKED. */
  const ISO_CHECK_VALUES = deepFreeze({ PASS: "ok", FAIL: "crit", NOT_CHECKED: "warn" });

  function isolationOf(desk) {
    const d = isObj(desk) ? desk : {};
    const status = String(d.isolation_status || "").toUpperCase();
    const raw = isObj(d.isolation_checks) ? d.isolation_checks : {};
    const checks = Object.keys(raw).slice(0, 12).filter(function (k) {
      return Object.prototype.hasOwnProperty.call(ISO_CHECK_VALUES, raw[k]);
    }).map(function (k) { return { name: cleanText(k, 40), value: raw[k] }; });
    const failed = status === "BREACH" || checks.some(function (c) { return c.value === "FAIL"; }) ||
      d.apex_holds_customer_funds === true || toNum(d.customer_order_inputs, 0) > 0;
    const verified = !failed && d.three_plane_isolated === true && status === "ISOLATED" &&
      checks.every(function (c) { return c.value === "PASS"; });
    return { state: failed ? "FAILED" : verified ? "VERIFIED" : "NOT_CHECKED", checks: checks };
  }

  function isolationPill(iso, failedText) {
    if (iso.state === "FAILED") return pill(failedText || "ISOLATION CHECK FAILED", "crit");
    if (iso.state === "VERIFIED") return pill("THREE-PLANE ISOLATED · VERIFIED", "ok");
    return pill("ISOLATION NOT CHECKED", "warn");
  }

  function isolationChecksHtml(iso) {
    if (!iso.checks.length) return "";
    return '<div class="fos-badges" data-fos-iso-checks="1" aria-label="Isolation checks">' + iso.checks.map(function (c) {
      return pill(c.name.replace(/_/g, " ").toUpperCase() + " · " + c.value.replace(/_/g, " "), ISO_CHECK_VALUES[c.value]);
    }).join("") + "</div>";
  }

  function mmDeskOf(payload) {
    const fe = isObj(payload) && isObj(payload.frontier_engines_v22_1) ? payload.frontier_engines_v22_1 : null;
    const mm = fe && isObj(fe.intafaced_mm_desk) ? fe.intafaced_mm_desk : null;
    return mm && mm.status === "verified" ? mm : null;
  }

  function renderIntafacedLiveTelemetryHtml(payload) {
    const fe = isObj(payload) && isObj(payload.frontier_engines_v22_1) ? payload.frontier_engines_v22_1 : null;
    const raw = fe && isObj(fe.intafaced_mm_desk) ? fe.intafaced_mm_desk : null;
    const mm = mmDeskOf(payload);
    if (!mm) {
      const st = raw && raw.status === "tampered" ? "SNAPSHOT FAILED ITS SEAL · HIDDEN" : "AWAITING SEALED DESK SNAPSHOT";
      return (
        '<section class="fos-plate" data-fos-mm-live="0" aria-label="Intafaced MM desk telemetry">' +
        '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">03 //</span> MM Desk Telemetry · Wave 41-E</h3>' +
        pill(st, raw && raw.status === "tampered" ? "crit" : "") + "</div>" +
        '<div class="fos-empty">Run the full refresh (Stage 38 writes the sealed Intafaced MM desk snapshot). Until then the planner below is a model on this device.</div>' +
        "</section>"
      );
    }
    const route = isObj(mm.hedge_router) ? mm.hedge_router : {};
    const yld = isObj(mm.r1_margin_yield) ? mm.r1_margin_yield : {};
    const fees = isObj(mm.fees) ? mm.fees : {};
    const quotes = arr(mm.quotes).filter(isObj).slice(0, 6);
    const iso = isolationOf(mm);
    const drift = String(route.drift_status || "").toUpperCase();
    const mt5 = String(route.mt5_status || "").toUpperCase();
    const actions = quotes.filter(function (q) { return String(q.action || "NONE").toUpperCase() !== "NONE"; }).length;
    const carry = toNum(yld.net_carry_bps_on_idle, null);
    const rows = quotes.map(function (q) {
      return (
        "<tr><td><b>" + esc(cleanText(q.symbol, 16)) + "</b></td>" +
        "<td>" + pill(cleanText(q.scenario || "CALM", 32).replace(/_/g, " "), String(q.scenario || "CALM").toUpperCase() === "CALM" ? "ok" : "warn") + "</td>" +
        "<td>" + pill(cleanText(q.action || "NONE", 24).replace(/_/g, " "), String(q.action || "NONE").toUpperCase() === "NONE" ? "" : "warn") + "</td>" +
        '<td class="n">' + esc(q.bid_distance_bp === null || q.bid_distance_bp === undefined ? "pulled" : String(q.bid_distance_bp) + " bp") + "</td>" +
        '<td class="n">' + esc(q.ask_distance_bp === null || q.ask_distance_bp === undefined ? "pulled" : String(q.ask_distance_bp) + " bp") + "</td></tr>"
      );
    }).join("");
    return (
      '<section class="fos-plate" data-fos-mm-live="1" aria-label="Intafaced MM desk telemetry">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">03 //</span> MM Desk Telemetry · Wave 41-E</h3>' +
      pill("SEALED SNAPSHOT · " + (mm.is_live_data === true ? "LIVE DATA" : "OFFLINE FIXTURE"), mm.is_live_data === true ? "ok" : "") + "</div>" +
      '<div class="fos-badges" data-fos-mm-badges="1" data-fos-iso-state="' + esc(iso.state) + '">' +
      isolationPill(iso) +
      pill(drift === "PERMANENTLY_BLOCKED" ? "DRIFT HARD-BLOCKED" : "DRIFT STATUS UNKNOWN", drift === "PERMANENTLY_BLOCKED" ? "ok" : "crit") +
      pill(mt5 === "DEMO_ONLY" ? "MT5 DEMO_ONLY" : "MT5 STATUS UNKNOWN", mt5 === "DEMO_ONLY" ? "ok" : "warn") +
      pill("PAPER SHADOW · ZERO LIVE ORDERS", "accent") +
      "</div>" +
      isolationChecksHtml(iso) +
      '<div class="fos-kpis" data-fos-mm-live-kpis="1">' +
      kpi("A", "Adaptive toxic-flow quotes", String(quotes.length) + " books", quotes.length ? "ok" : "muted",
          String(actions) + " defensive actions (widen / pull)", "SEALED · Wave 41-E") +
      kpi("B", "14-venue hedge router", String(toNum(route.active_venue_count, 0)) + " active · " + String(toNum(route.guard_count, 0)) + " guards",
          toNum(route.active_venue_count, 0) >= 14 ? "ok" : "warn", String(toNum(route.hedge_candidates, 0)) + " hedge candidates · dry-run plan only", "SEALED · routing") +
      kpi("C", "R1 idle margin yield", carry === null ? "–" : fmtFixed(carry, 2) + " bp", carry !== null && carry > 0 ? "ok" : "muted",
          yld.rate_map_supplied === true ? "net carry on idle margin (plan only)" : "no R1 rate map supplied: no yield claimed", "SEALED · R1") +
      kpi("D", "Locked fee spec", (fees.perp_builder_fee_bp ? String(fees.perp_builder_fee_bp) + " bp perp" : INTAFACED_SPEC.perp_builder_fee + " perp"), "",
          (fees.all_in_taker_bp ? String(fees.all_in_taker_bp) + " bp all-in taker" : INTAFACED_SPEC.perp_taker_all_in + " all-in taker"), "LOCKED 2026-11-23") +
      "</div>" +
      '<div class="fos-scroll"><table class="fos-table" data-fos-mm-quotes="1"><thead><tr><th>Book</th><th>Scenario</th><th>Action</th><th>Bid distance</th><th>Ask distance</th></tr></thead><tbody>' +
      rows + "</tbody></table></div>" +
      '<p class="fos-prov">Quotes are scenario fixtures run through the toxic-flow engine; nothing is sent. APEX (unified mode) and the builder-fee address (standard mode) are separate planes by design; venue entity linkage is only read at arm time.</p>' +
      "</section>"
    );
  }

  function renderIntafacedDeskHtml(payload, opts) {
    const o = isObj(opts) ? opts : {};
    if (o.viewer) {
      return (
        '<section class="fos-root" data-fos-intafaced-desk="1" data-edition="intafaced" data-fos-restricted="1">' +
        '<div class="fos-console"><h2 class="fos-h1">APEX INTAFACED</h2>' +
        '<div class="fos-empty">The market-making desk is an owner workspace. A read-only link sees the licensed edition instead.</div>' +
        link("Open the licensed terminal", "#/licensed") +
        "</div></section>"
      );
    }
    const mm = pickSnap(payload, "mm_quoting");
    const desk = mmDeskOf(payload);
    const iso = isolationOf(desk);
    const breach = !!(mm && mm.available && mm.three_plane_isolated === false) || iso.state === "FAILED";
    return (
      '<section class="fos-root" data-fos-intafaced-desk="1" data-edition="intafaced" aria-label="APEX INTAFACED market-making desk">' +
      '<div class="fos-isolation' + (breach ? " is-breach" : "") + '" data-fos-isolation="1" role="note">' +
      '<span class="fos-shield-glyph" aria-hidden="true">◆</span>' +
      "<span>" + esc(ISOLATION_TEXT) + "</span>" +
      (breach ? pill("ISOLATION CHECK FAILED · QUOTING MUST STAY OFF", "crit") : isolationPill(iso)) +
      "</div>" +
      '<div class="fos-console">' +
      '<div class="fos-head"><h2 class="fos-h1"><span class="fos-idx">02 //</span> APEX INTAFACED · MM Command</h2>' + pill("In-house MM + 14 venues", "accent") + "</div>" +
      renderIntafacedKpis(payload) +
      "</div>" +
      renderIntafacedLiveTelemetryHtml(payload) +
      renderMmPlannerHtml(payload, o.mm) +
      '<div class="fos-grid-2">' + renderIntafacedRulesHtml() + renderToxicStripHtml(payload) + "</div>" +
      renderHedgeMatrixHtml(payload) +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 9. Execution algo planner (licensed, model) */
  const ALGOS = deepFreeze([
    { id: "twap", code: "TWAP", name: "Time-Weighted Average Price", impact: 1.0, maker: 0.55, desc: "Even slices across the horizon." },
    { id: "vwap", code: "VWAP", name: "Volume-Weighted Average Price", impact: 0.92, maker: 0.55, desc: "Slices follow the intraday volume curve." },
    { id: "is", code: "IS", name: "Implementation Shortfall", impact: 0.88, maker: 0.35, desc: "Front-loads to cut timing risk against arrival." },
    { id: "pov", code: "POV", name: "Participation Rate", impact: 0.95, maker: 0.45, desc: "Trades a steady share of market volume." },
    { id: "iceberg", code: "ICEBERG", name: "Adaptive Iceberg", impact: 0.85, maker: 0.8, desc: "Shows small clips, refills passively." },
    { id: "sor", code: "SOR", name: "Multi-Venue Smart Order Router", impact: 0.78, maker: 0.6, desc: "Splits across venues by depth and fee." },
  ]);
  const ALGO_IDS = ALGOS.map(function (a) { return a.id; });

  /* Reference market model (MODEL inputs, labelled as such on screen). */
  const ASSET_MODEL = deepFreeze({
    BTC: { adv_usd: 20e9, sigma_daily_bps: 250, half_spread_bps: 0.5 },
    ETH: { adv_usd: 10e9, sigma_daily_bps: 330, half_spread_bps: 0.7 },
    SOL: { adv_usd: 3e9, sigma_daily_bps: 450, half_spread_bps: 1.2 },
    HYPE: { adv_usd: 0.6e9, sigma_daily_bps: 600, half_spread_bps: 2.0 },
  });
  const ASSET_IDS = Object.keys(ASSET_MODEL);

  const URGENCY = deepFreeze({
    passive: { label: "Passive", impact: 0.8, maker_adj: 0.2, kappa: 1.0 },
    balanced: { label: "Balanced", impact: 1.0, maker_adj: 0, kappa: 2.0 },
    aggressive: { label: "Aggressive", impact: 1.35, maker_adj: -0.25, kappa: 3.5 },
  });
  const URGENCY_IDS = Object.keys(URGENCY);

  const HORIZONS = deepFreeze({
    "15m": { label: "15m", days: 15 / 1440, slices: 6 },
    "1h": { label: "1h", days: 1 / 24, slices: 12 },
    "4h": { label: "4h", days: 4 / 24, slices: 16 },
    "1d": { label: "1d", days: 1, slices: 24 },
  });
  const HORIZON_IDS = Object.keys(HORIZONS);

  /* Base-tier public perp fees (bp) from docs/GROUND_TRUTH.md and the connector specs; all unverified base tier. */
  const SOR_VENUES = deepFreeze([
    { id: "hyperliquid", name: "Hyperliquid", taker_bp: 4.5, maker_bp: 1.5 },
    { id: "bybit", name: "Bybit", taker_bp: 5.5, maker_bp: 2.0 },
    { id: "okx", name: "OKX", taker_bp: 5.0, maker_bp: 2.0 },
    { id: "binance", name: "Binance", taker_bp: 5.0, maker_bp: 2.0 },
    { id: "coinbase", name: "Coinbase Intl", taker_bp: 4.0, maker_bp: 0.0 },
  ]);
  /* Depth-weighted reference split per asset (MODEL; not read from a live book). */
  const SOR_DEPTH = deepFreeze({
    BTC: { hyperliquid: 0.24, bybit: 0.2, okx: 0.16, binance: 0.3, coinbase: 0.1 },
    ETH: { hyperliquid: 0.22, bybit: 0.2, okx: 0.17, binance: 0.31, coinbase: 0.1 },
    SOL: { hyperliquid: 0.26, bybit: 0.2, okx: 0.15, binance: 0.3, coinbase: 0.09 },
    HYPE: { hyperliquid: 0.62, bybit: 0.14, okx: 0.1, binance: 0.14, coinbase: 0 },
  });

  const ALGO_LIMITS = deepFreeze({ notional_usd: { min: 10000, max: 25000000, step: 10000, def: 1000000 } });
  const ALGO_DEFAULTS = deepFreeze({ algo: "twap", notional_usd: 1000000, urgency: "balanced", horizon: "1h", asset: "BTC" });

  function normalizeAlgoState(raw) {
    const r = isObj(raw) ? raw : {};
    const algo = String(r.algo || "").trim().toLowerCase();
    const urg = String(r.urgency || "").trim().toLowerCase();
    const hz = String(r.horizon || "").trim().toLowerCase();
    const asset = String(r.asset || "").trim().toUpperCase();
    const lim = ALGO_LIMITS.notional_usd;
    return {
      algo: ALGO_IDS.indexOf(algo) >= 0 ? algo : ALGO_DEFAULTS.algo,
      notional_usd: clamp(toNum(r.notional_usd, lim.def), lim.min, lim.max),
      urgency: URGENCY_IDS.indexOf(urg) >= 0 ? urg : ALGO_DEFAULTS.urgency,
      horizon: HORIZON_IDS.indexOf(hz) >= 0 ? hz : ALGO_DEFAULTS.horizon,
      asset: ASSET_IDS.indexOf(asset) >= 0 ? asset : ALGO_DEFAULTS.asset,
    };
  }

  function scheduleWeights(algoId, urgencyId, n) {
    const count = Math.max(1, Math.floor(toNum(n, 1)));
    const kappa = (URGENCY[urgencyId] || URGENCY.balanced).kappa;
    const w = [];
    for (let i = 0; i < count; i++) {
      const x = (i + 0.5) / count;
      const u = (2 * x - 1) * (2 * x - 1);
      let v;
      if (algoId === "vwap") v = 0.62 + 1.25 * u;
      else if (algoId === "is") v = Math.exp(-kappa * x);
      else if (algoId === "pov") v = 0.7 + 0.9 * u + 0.12 * Math.sin(6 * Math.PI * x);
      else if (algoId === "iceberg") v = i % 2 === 0 ? 1 : 0.82;
      else if (algoId === "sor") v = 1.12 - 0.24 * x;
      else v = 1;
      w.push(v);
    }
    const sum = w.reduce(function (a, b) { return a + b; }, 0);
    return w.map(function (v) { return v / sum; });
  }

  function sorSplit(asset) {
    const d = SOR_DEPTH[asset] || SOR_DEPTH.BTC;
    const rows = SOR_VENUES.map(function (v) { return { id: v.id, name: v.name, weight: d[v.id] || 0, taker_bp: v.taker_bp, maker_bp: v.maker_bp }; });
    const sum = rows.reduce(function (a, r) { return a + r.weight; }, 0) || 1;
    return rows.map(function (r) { r.weight = r.weight / sum; return r; });
  }

  function computeAlgoPlan(raw) {
    const st = normalizeAlgoState(raw);
    const a = ALGOS[ALGO_IDS.indexOf(st.algo)];
    const m = ASSET_MODEL[st.asset];
    const u = URGENCY[st.urgency];
    const h = HORIZONS[st.horizon];
    const Q = st.notional_usd;
    const eta = 0.1;
    const advH = m.adv_usd * h.days;
    const partRaw = Q / advH;
    const part = Math.min(1, partRaw);
    const permImpact = 0.3 * m.sigma_daily_bps * (Q / m.adv_usd);
    const tempImpact = eta * m.sigma_daily_bps * Math.sqrt(part) * a.impact * u.impact;
    const impact = tempImpact + permImpact;
    const makerShare = clamp(a.maker + u.maker_adj, 0.05, 0.95);
    const split = sorSplit(st.asset);
    let taker = HL_BASE.taker_bp;
    let maker = HL_BASE.maker_bp;
    if (a.id === "sor") {
      taker = split.reduce(function (acc, r) { return acc + r.weight * r.taker_bp; }, 0);
      maker = split.reduce(function (acc, r) { return acc + r.weight * r.maker_bp; }, 0);
    }
    const fee = makerShare * maker + (1 - makerShare) * taker;
    const spreadCost = m.half_spread_bps * (1 - makerShare);
    const total = impact + fee + spreadCost;
    const sweepPart = Math.min(1, Q / (m.adv_usd * (5 / 1440)));
    const sweepImpact = eta * m.sigma_daily_bps * Math.sqrt(sweepPart) * URGENCY.aggressive.impact + permImpact;
    const sweep = sweepImpact + HL_BASE.taker_bp + m.half_spread_bps;
    const savings = sweep - total;
    const timing = m.sigma_daily_bps * Math.sqrt(h.days / 3) * (a.id === "is" ? 0.7 : 1);
    const weights = scheduleWeights(a.id, st.urgency, h.slices);
    let cum = 0;
    const slices = weights.map(function (w, i) {
      cum += w;
      return { index: i + 1, weight: round(w, 6), cumulative: round(Math.min(1, cum), 6), notional_usd: round(Q * w, 2) };
    });
    return {
      state: st,
      algo: { id: a.id, code: a.code, name: a.name, desc: a.desc },
      participation_pct: round(part * 100, 4),
      participation_capped: partRaw > 1,
      maker_share_pct: round(makerShare * 100, 2),
      impact_bps: round(impact, 4),
      fee_bps: round(fee, 4),
      spread_cost_bps: round(spreadCost, 4),
      total_cost_bps: round(total, 4),
      sweep_cost_bps: round(sweep, 4),
      savings_bps: round(savings, 4),
      savings_usd: round((Q * savings) / 1e4, 2),
      timing_risk_bps: round(timing, 4),
      slices: slices,
      sor_split: split.map(function (r) { return { id: r.id, name: r.name, weight_pct: round(r.weight * 100, 2) }; }),
    };
  }

  function renderScheduleSvg(plan) {
    const W = 600;
    const H = 200;
    const padL = 36;
    const padR = 14;
    const top = 14;
    const bottom = 168;
    const plotW = W - padL - padR;
    const plotH = bottom - top;
    const n = plan.slices.length;
    const slotW = plotW / n;
    const barW = Math.max(3, slotW * 0.66);
    const maxW = plan.slices.reduce(function (acc, s) { return Math.max(acc, s.weight); }, 0) || 1;
    let bars = "";
    let pts = padL + "," + bottom;
    let area = "M" + padL + "," + bottom;
    plan.slices.forEach(function (s, i) {
      const x0 = padL + i * slotW + (slotW - barW) / 2;
      const bh = (s.weight / maxW) * plotH * 0.55;
      bars += '<rect class="fos-svg-bar" x="' + fmtSvg(x0) + '" y="' + fmtSvg(bottom - bh) + '" width="' + fmtSvg(barW) + '" height="' + fmtSvg(bh) + '"><title>' + esc("Slice " + s.index + ": " + fmtFixed(s.weight * 100, 1) + "% · " + fmtUsdCompact(s.notional_usd)) + "</title></rect>";
      const cx = padL + (i + 1) * slotW;
      const cy = bottom - s.cumulative * plotH;
      pts += " " + fmtSvg(cx) + "," + fmtSvg(cy);
      area += " L" + fmtSvg(cx) + "," + fmtSvg(cy);
    });
    area += " L" + fmtSvg(padL + plotW) + "," + bottom + " Z";
    const grid = [0, 0.5, 1].map(function (f) {
      const y = bottom - f * plotH;
      return '<line class="fos-svg-grid" x1="' + padL + '" y1="' + fmtSvg(y) + '" x2="' + (W - padR) + '" y2="' + fmtSvg(y) + '"></line>' +
        '<text x="' + (padL - 6) + '" y="' + fmtSvg(y + 3) + '" text-anchor="end" class="fos-svg-k">' + esc(String(f * 100) + "%") + "</text>";
    }).join("");
    return (
      '<svg viewBox="0 0 ' + W + " " + H + '" role="img" data-fos-schedule-svg="1" aria-label="' + esc(plan.algo.code + " schedule: " + n + " slices over " + plan.state.horizon + ", cumulative fill to 100%") + '" preserveAspectRatio="xMidYMid meet">' +
      grid +
      '<path class="fos-svg-area" d="' + area + '"></path>' +
      bars +
      '<polyline class="fos-svg-cum" points="' + pts + '"></polyline>' +
      '<text x="' + padL + '" y="' + (bottom + 18) + '" class="fos-svg-k">T+0</text>' +
      '<text x="' + (W - padR) + '" y="' + (bottom + 18) + '" text-anchor="end" class="fos-svg-k">T+' + esc(plan.state.horizon) + "</text>" +
      '<text x="' + fmtSvg(padL + plotW / 2) + '" y="' + (bottom + 18) + '" text-anchor="middle" class="is-accent">' + esc(n + " slices · cumulative fill") + "</text>" +
      "</svg>"
    );
  }

  function renderAlgoOutputHtml(plan) {
    const savTone = plan.savings_bps > 0 ? "ok" : plan.savings_bps < 0 ? "crit" : "";
    return (
      '<div class="fos-stats">' +
      stat("Projected impact", fmtFixed(plan.impact_bps, 2) + " bp", "", "participation " + fmtFixed(plan.participation_pct, 2) + "% of horizon volume") +
      stat("Blended fee", fmtFixed(plan.fee_bps, 2) + " bp", "", fmtFixed(plan.maker_share_pct, 0) + "% maker") +
      stat("All-in cost", fmtFixed(plan.total_cost_bps, 2) + " bp", "", "impact + fee + spread") +
      stat("Naive sweep", fmtFixed(plan.sweep_cost_bps, 2) + " bp", "", "all-taker 5-min market sweep") +
      stat("Savings vs sweep", fmtSigned(plan.savings_bps, 2) + " bp", savTone, fmtUsd(plan.savings_usd, 0) + " on " + fmtUsdCompact(plan.state.notional_usd)) +
      stat("Timing risk (1σ)", fmtFixed(plan.timing_risk_bps, 1) + " bp", "", "price drift over the horizon") +
      "</div>" +
      (plan.participation_capped ? '<div class="fos-empty is-warn" role="status">Order is larger than the modelled volume in this horizon. Extend the horizon or reduce size.</div>' : "") +
      '<div class="fos-viz">' + renderScheduleSvg(plan) + "</div>" +
      '<div class="fos-ctrl"><span class="fos-k">Recommended SOR split</span>' +
      '<div class="fos-split" aria-hidden="true">' +
      plan.sor_split.filter(function (r) { return r.weight_pct > 0; }).map(function (r) { return '<i style="flex:' + esc(fmtSvg(r.weight_pct)) + ' 1 0"></i>'; }).join("") +
      "</div>" +
      '<ul class="fos-split-legend" data-fos-sor-split="1">' +
      plan.sor_split.map(function (r) { return "<li>" + esc(r.name) + " <b>" + esc(fmtFixed(r.weight_pct, 0)) + "%</b></li>"; }).join("") +
      "</ul></div>" +
      '<p class="fos-prov">' + esc("MODEL · square-root impact on reference ADV and daily σ for " + plan.state.asset + " · base-tier public fees (unverified) · depth-weighted reference split, not a live book") + "</p>"
    );
  }

  function segButtons(group, key, ids, labels, active) {
    return (
      '<div class="fos-seg" role="group" aria-label="' + esc(key) + '" data-fos-group="' + esc(group + ":" + key) + '">' +
      ids.map(function (id, i) {
        const on = id === active;
        return '<button type="button" class="' + (on ? "is-on" : "") + '" data-' + esc(group) + '-control="' + esc(key) + '" data-value="' + esc(id) + '" aria-pressed="' + (on ? "true" : "false") + '">' + esc(labels[i]) + "</button>";
      }).join("") +
      "</div>"
    );
  }

  function renderAlgoWorkbenchHtml(algoRaw) {
    const plan = computeAlgoPlan(algoRaw);
    const st = plan.state;
    const lim = ALGO_LIMITS.notional_usd;
    return (
      '<section class="fos-plate" data-fos-algo-workbench="1" aria-label="Execution algo workbench">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">02 //</span> Institutional Execution Algo Workbench</h3>' +
      '<span class="fos-sim-label">CLIENT-SIDE EXECUTION PLANNER · SIMULATED SCHEDULE · ZERO LIVE ORDERS</span></div>' +
      '<div class="fos-algo-pick" role="group" aria-label="Execution algo" data-fos-group="algo:algo">' +
      ALGOS.map(function (a) {
        const on = a.id === st.algo;
        return '<button type="button" class="fos-algo-opt' + (on ? " is-on" : "") + '" data-algo-pick="' + esc(a.id) + '" data-algo-control="algo" data-value="' + esc(a.id) + '" aria-pressed="' + (on ? "true" : "false") + '" title="' + esc(a.desc) + '"><span class="fos-algo-code">' + esc(a.code) + '</span><span class="fos-algo-name">' + esc(a.name) + "</span></button>";
      }).join("") +
      "</div>" +
      '<div class="fos-algo">' +
      '<div class="fos-ctrls">' +
      rangeCtrl("algo", "notional_usd", "Notional size", lim, st.notional_usd, fmtUsdCompact(st.notional_usd)) +
      '<div class="fos-ctrl"><span class="fos-k">Urgency</span>' + segButtons("algo", "urgency", URGENCY_IDS, URGENCY_IDS.map(function (k) { return URGENCY[k].label; }), st.urgency) + "</div>" +
      '<div class="fos-ctrl"><span class="fos-k">Horizon</span>' + segButtons("algo", "horizon", HORIZON_IDS, HORIZON_IDS.map(function (k) { return HORIZONS[k].label; }), st.horizon) + "</div>" +
      '<div class="fos-ctrl"><span class="fos-k">Asset</span>' + segButtons("algo", "asset", ASSET_IDS, ASSET_IDS, st.asset) + "</div>" +
      '<p class="fos-sub" data-fos-algo-desc="1">' + esc(plan.algo.code + ": " + plan.algo.desc) + "</p>" +
      "</div>" +
      '<div class="fos-out" data-fos-algo-output="1" aria-live="polite">' + renderAlgoOutputHtml(plan) + "</div>" +
      "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 10. AUM fee-compression calculator (model) */
  const AUM_PRESETS = deepFreeze([1e6, 10e6, 50e6, 250e6]);
  const AUM_LIMITS = deepFreeze({
    aum_usd: { min: 1e6, max: 250e6, step: 1e6, def: 10e6 },
    turnover_x: { min: 1, max: 52, step: 1, def: 12 },
  });
  const AUM_MODEL = deepFreeze({
    baseline_bps: 7.5,
    sor_bps_model: 1.8,
    maker_shift: 0.4,
    netted_share: 0.2,
  });

  function normalizeAumState(raw) {
    const r = isObj(raw) ? raw : {};
    return {
      aum_usd: clamp(toNum(r.aum_usd, AUM_LIMITS.aum_usd.def), AUM_LIMITS.aum_usd.min, AUM_LIMITS.aum_usd.max),
      turnover_x: clamp(Math.round(toNum(r.turnover_x, AUM_LIMITS.turnover_x.def)), AUM_LIMITS.turnover_x.min, AUM_LIMITS.turnover_x.max),
    };
  }

  /* opts.commercial (the licensed edition): a client-side model only. Our SOR plan and pod-stack netting are never read and the
     internal crossing row is left out; every row is a MODEL input. */
  function computeAumSavings(raw, payload, opts) {
    const commercial = !!(opts && opts.commercial);
    const st = normalizeAumState(raw);
    const traded = st.aum_usd * st.turnover_x;
    const sor = commercial ? null : pickSnap(payload, "sor");
    const liveSor = sor && sor.available ? toNum(sor.avg_sor_savings_bp, null) : null;
    const sorBps = liveSor !== null && liveSor > 0 ? liveSor : AUM_MODEL.sor_bps_model;
    const makerBps = (HL_BASE.taker_bp - HL_BASE.maker_bp) * AUM_MODEL.maker_shift;
    const net = commercial ? { pct: null } : nettingPct(payload);
    const netBps = net.pct !== null ? AUM_MODEL.baseline_bps * AUM_MODEL.netted_share * (Math.abs(net.pct) / 100) : 0;
    const rows = [
      { id: "sor", label: "Multi-venue SOR", bps: round(sorBps, 4), provenance: liveSor !== null && liveSor > 0 ? "LIVE" : "MODEL" },
      { id: "maker", label: "Maker discipline", bps: round(makerBps, 4), provenance: "MODEL" },
    ];
    if (!commercial) rows.push({ id: "netting", label: "Center Book crossing", bps: round(netBps, 4), provenance: net.pct !== null ? "SNAPSHOT" : "STANDBY" });
    rows.forEach(function (r) { r.usd = round((traded * r.bps) / 1e4, 2); });
    const totalBps = rows.reduce(function (acc, r) { return acc + r.bps; }, 0);
    return {
      state: st,
      traded_usd: traded,
      baseline_bps: AUM_MODEL.baseline_bps,
      rows: rows,
      total_bps: round(totalBps, 4),
      total_usd: round((traded * totalBps) / 1e4, 2),
      cost_reduction_pct: round((totalBps / AUM_MODEL.baseline_bps) * 100, 2),
      commercial: commercial,
    };
  }

  function renderAumOutputHtml(calc) {
    const maxBps = calc.rows.reduce(function (acc, r) { return Math.max(acc, r.bps); }, 0) || 1;
    return (
      '<div class="fos-stats">' +
      stat("Annual traded", fmtUsdCompact(calc.traded_usd), "", fmtUsdCompact(calc.state.aum_usd) + " × " + calc.state.turnover_x + " turnover") +
      stat("Projected savings", fmtUsdCompact(calc.total_usd) + " / yr", "ok", fmtFixed(calc.total_bps, 2) + " bp of traded value") +
      stat("Cost cut vs baseline", fmtFixed(calc.cost_reduction_pct, 1) + "%", "ok", "baseline " + fmtFixed(calc.baseline_bps, 1) + " bp all-taker") +
      "</div>" +
      '<div class="fos-bars">' +
      calc.rows.map(function (r) {
        const w = Math.max(0, Math.min(100, (r.bps / maxBps) * 100));
        return (
          '<div class="fos-bar-row" data-fos-aum-row="' + esc(r.id) + '">' +
          "<span>" + esc(r.label) + " " + pill(r.provenance, r.provenance === "LIVE" || r.provenance === "SNAPSHOT" ? "ok" : r.provenance === "STANDBY" ? "" : "info") + "</span>" +
          '<span class="fos-bar-track"><span class="fos-bar-fill" style="width:' + esc(fmtSvg(w)) + '%"></span></span>' +
          '<span class="fos-mono">' + esc(fmtFixed(r.bps, 2) + " bp · " + fmtUsdCompact(r.usd)) + "</span>" +
          "</div>"
        );
      }).join("") +
      "</div>" +
      (calc.commercial
        ? '<p class="fos-prov">COMMERCIAL MODEL PROJECTION · not a guarantee · the all-taker baseline, SOR saving and maker shift are model inputs computed on this device; no internal execution data is used.</p>'
        : '<p class="fos-prov">MODEL PROJECTION · not a guarantee · baseline, maker shift and netted share are model inputs; LIVE/SNAPSHOT rows read the latest SOR and pod-stack files.</p>')
    );
  }

  function renderAumCalcHtml(payload, aumRaw, opts) {
    const commercial = !!(opts && opts.commercial);
    const calc = computeAumSavings(aumRaw, payload, { commercial: commercial });
    const st = calc.state;
    return (
      '<div class="fos-plate" data-fos-aum-calc="1"' + (commercial ? ' data-fos-commercial="1"' : "") + ' aria-label="AUM fee-compression calculator">' +
      '<div class="fos-head"><h4 class="fos-title">' + (commercial ? "AUM Fee-Compression Calculator" : "AUM Fee-Compression &amp; Netting") + "</h4>" + (commercial ? pill("COMMERCIAL MODEL", "info") : "") + "</div>" +
      '<div class="fos-seg" role="group" aria-label="AUM preset" data-fos-group="aum:aum_usd">' +
      AUM_PRESETS.map(function (v) {
        const on = v === st.aum_usd;
        return '<button type="button" class="' + (on ? "is-on" : "") + '" data-aum-preset="' + esc(v) + '" data-aum-control="aum_usd" data-value="' + esc(v) + '" aria-pressed="' + (on ? "true" : "false") + '">' + esc(fmtUsdCompact(v)) + "</button>";
      }).join("") +
      "</div>" +
      rangeCtrl("aum", "aum_usd", "AUM", AUM_LIMITS.aum_usd, st.aum_usd, fmtUsdCompact(st.aum_usd)) +
      rangeCtrl("aum", "turnover_x", "Annual turnover", AUM_LIMITS.turnover_x, st.turnover_x, st.turnover_x + "×") +
      '<div class="fos-out" data-fos-aum-output="1" aria-live="polite">' + renderAumOutputHtml(calc) + "</div>" +
      "</div>"
    );
  }

  /* ------------------------------------------------------------------ 11. Edition 3 workspace: APEX TERMINAL */
  /* The licensed edition's whole input: a public-market view of whatever the shell hands over. Only the R1 USD rate map and the
     public stream (mids, 24h movers, funding and mark context) survive; internal snapshots (TCA, SOR plan, funding-carry verdicts,
     pod-stack netting, MM quoting) and the stream's account, fill and alert parts are dropped before anything is drawn. */
  function publicMarketPayload(payload) {
    const rm = pickSnap(payload, "usd_rate_map");
    const s = streamOf(payload);
    const pickNet = function (obj) {
      if (!isObj(obj)) return {};
      if (isObj(obj.mainnet)) return obj.mainnet;
      return isObj(obj.testnet) ? {} : obj;
    };
    const midsAt = isObj(s.mids_at) ? toNum(s.mids_at.mainnet, null) : null;
    const ctxAt = isObj(s.ctx_at) ? toNum(s.ctx_at.mainnet, null) : null;
    return {
      usd_rate_map: rm,
      stream: {
        mids: { mainnet: pickNet(s.mids) },
        mids_at: { mainnet: midsAt },
        ctx: { mainnet: pickNet(s.ctx) },
        ctx_at: { mainnet: ctxAt },
        movers24: isObj(s.movers24) ? { up: arr(s.movers24.up), down: arr(s.movers24.down) } : null,
      },
    };
  }

  /* Public funding and basis rows from the stream's mainnet context: hourly funding, annualised (x 8,760), and the mark's
     basis against the live mid. Nothing is shown for a coin without a public funding print. */
  function publicFundingRows(pub, limit) {
    const s = streamOf(pub);
    const ctx = isObj(s.ctx) && isObj(s.ctx.mainnet) ? s.ctx.mainnet : {};
    const mids = liveMids(pub);
    const rows = [];
    Object.keys(ctx).forEach(function (coin) {
      const c = ctx[coin];
      if (!isObj(c)) return;
      const fr = toNum(c.fr, null);
      if (fr === null) return;
      const mid = toNum(mids[coin], null);
      const mark = toNum(c.mark, null);
      const prev = toNum(c.prev, null);
      rows.push({
        coin: cleanText(coin, 24),
        funding_1h_pct: fr * 100,
        funding_apr_pct: fr * 24 * 365 * 100,
        basis_bp: mid !== null && mid > 0 && mark !== null ? ((mark - mid) / mid) * 1e4 : null,
        ch24_pct: mid !== null && prev !== null && prev > 0 ? (mid / prev - 1) * 100 : null,
      });
    });
    rows.sort(function (a, b) { return Math.abs(b.funding_apr_pct) - Math.abs(a.funding_apr_pct); });
    return rows.slice(0, limit || 8);
  }

  function renderTerminalKpis(payload, opts) {
    const o = isObj(opts) ? opts : {};
    const pub = publicMarketPayload(payload);
    const mids = liveMids(pub);
    const coins = ["BTC", "ETH", "SOL"].filter(function (c) { return toNum(mids[c], null) !== null; });
    const s = streamOf(pub);
    const mv = isObj(s.movers24) ? s.movers24 : null;
    const top = mv && arr(mv.up).length && isObj(mv.up[0]) ? mv.up[0] : null;
    const pulseVal = coins.length ? coins.map(function (c) { return c + " " + fmtPx(mids[c]); }).slice(0, 1).join("") : "Awaiting";
    const pulseSub = coins.length
      ? coins.slice(1).map(function (c) { return c + " " + fmtPx(mids[c]); }).join(" · ") + (top ? (coins.length > 1 ? " · " : "") + "top 24h " + cleanText(top.coin, 16) + " " + fmtSigned(toNum(top.ch, 0) * 100, 1) + "%" : "")
      : "Live public stream not connected";
    const rm = pub.usd_rate_map;
    const rateOk = !!(rm && rm.feed_backed && toNum(rm.cheapest_borrow_apr_pct, null) !== null);
    const fund = publicFundingRows(pub, 1)[0] || null;
    const plan = computeAlgoPlan(o.algo);
    return (
      '<div class="fos-kpis" data-fos-terminal-kpis="1">' +
      kpi("01", "Live market pulse", pulseVal, coins.length ? "ok" : "muted", pulseSub, coins.length ? "LIVE PUBLIC MARKET · Hyperliquid mainnet mids" : "") +
      kpi("02", "Best USD borrow", rateOk ? fmtPct(rm.cheapest_borrow_apr_pct, 2) : "Standby", rateOk ? "ok" : "muted", rateOk ? cleanText(rm.cheapest_borrow_venue || "venue", 32) + " · " + cleanText(rm.cheapest_borrow_instrument || "", 32) : "Awaiting live market feed", rateOk ? "LIVE PUBLIC MARKET · R1 USD rate map" : "") +
      kpi("03", "Public funding leader", fund ? fund.coin + " " + fmtSigned(fund.funding_apr_pct, 1) + "%" : "Standby", fund ? "ok" : "muted", fund ? "annualised · " + fmtSigned(fund.funding_1h_pct, 4) + "% per hour" : "Awaiting live market feed", fund ? "LIVE PUBLIC MARKET · Hyperliquid funding" : "") +
      kpi("04", "Execution cost model", fmtSigned(-Math.abs(plan.savings_bps), 2) + " bp", "info", plan.algo.code + " " + fmtUsdCompact(plan.state.notional_usd) + " " + plan.state.asset + " · " + plan.state.horizon + " vs a market sweep", "COMMERCIAL MODEL · computed on this device") +
      "</div>"
    );
  }

  function renderRatesTableHtml(payload) {
    const pub = publicMarketPayload(payload);
    const rm = pub.usd_rate_map;
    const rateRows = rm && rm.feed_backed ? arr(rm.rows).filter(isObj).filter(function (r) { return isNum(r.borrow_apr_pct) || isNum(r.lend_carry_apr_pct); }).slice(0, 8) : [];
    const fundRows = publicFundingRows(pub, 6);
    if (!rateRows.length && !fundRows.length) {
      return '<div class="fos-empty" data-fos-rates-empty="1">No live rates yet. Awaiting live market feed: USD borrow and lend rates and public funding appear here as they are read; nothing is estimated in their place.</div>';
    }
    let html = "";
    if (rateRows.length) {
      html +=
        '<div class="fos-scroll"><table class="fos-table" data-fos-rates="1"><thead><tr><th>Venue</th><th>Instrument</th><th>Tenor</th><th>Borrow APR</th><th>Lend / carry APR</th></tr></thead><tbody>' +
        rateRows.map(function (r) {
          return "<tr><td>" + esc(cleanText(r.venue, 32)) + '</td><td class="fos-mono">' + esc(cleanText(r.instrument, 32)) + "</td><td>" + esc(cleanText(r.tenor, 16)) + '</td><td class="n">' + esc(fmtPct(r.borrow_apr_pct, 2)) + '</td><td class="n">' + esc(fmtPct(r.lend_carry_apr_pct, 2)) + "</td></tr>";
        }).join("") +
        "</tbody></table></div>";
    }
    if (fundRows.length) {
      html +=
        '<div class="fos-scroll"><table class="fos-table" data-fos-funding="1" data-fos-public-funding="1"><thead><tr><th>Public funding</th><th>Per hour</th><th>Annualised</th><th>Mark basis</th><th>24h</th></tr></thead><tbody>' +
        fundRows.map(function (r) {
          return '<tr><td class="fos-mono">' + esc(r.coin) + '</td><td class="n">' + esc(fmtSigned(r.funding_1h_pct, 4) + "%") + '</td><td class="n">' + esc(fmtSigned(r.funding_apr_pct, 1) + "%") + '</td><td class="n">' + esc(r.basis_bp === null ? "–" : fmtSigned(r.basis_bp, 1) + " bp") + '</td><td class="n">' + esc(r.ch24_pct === null ? "–" : fmtSigned(r.ch24_pct, 2) + "%") + "</td></tr>";
        }).join("") +
        "</tbody></table></div>";
    }
    return html + '<p class="fos-prov">LIVE PUBLIC MARKET · R1 USD rate map + Hyperliquid public funding and mark context · read-only</p>';
  }

  /* Pre-trade cost model (licensed): the execution-cost breakdown of the planned order and the client toxicity rule. A model on this
     device; no fill, venue grade or shortfall of ours is read. */
  function renderCostModelHtml(algoRaw) {
    const plan = computeAlgoPlan(algoRaw);
    const parts = [
      ["Market impact", plan.impact_bps],
      ["Fees", plan.fee_bps],
      ["Spread", plan.spread_cost_bps],
    ];
    const maxV = parts.reduce(function (acc, p) { return Math.max(acc, Math.abs(p[1] || 0)); }, 0) || 1;
    return (
      '<div class="fos-stats">' +
      stat("Modelled all-in cost", fmtFixed(plan.total_cost_bps, 2) + " bp", "", plan.algo.code + " · " + fmtUsdCompact(plan.state.notional_usd) + " " + plan.state.asset) +
      stat("Naive market sweep", fmtFixed(plan.sweep_cost_bps, 2) + " bp", "", "all-taker 5-min sweep") +
      stat("Markout guard", "-5 bp", "ok", "client rule: pull or widen when toxic below -5 bp over 30 s") +
      "</div>" +
      '<div class="fos-bars">' +
      parts.map(function (p) {
        const w = Math.min(100, (Math.abs(p[1] || 0) / maxV) * 100);
        return '<div class="fos-bar-row"><span>' + esc(p[0]) + '</span><span class="fos-bar-track"><span class="fos-bar-fill" style="width:' + esc(fmtSvg(w)) + '%"></span></span><span class="fos-mono">' + esc(fmtFixed(p[1], 2) + " bp") + "</span></div>";
      }).join("") +
      "</div>" +
      '<p class="fos-prov">COMMERCIAL MODEL · square-root impact on reference volume, public base-tier fees, half-spread model · computed on this device, no order sent</p>'
    );
  }

  const LAUNCH_TILES = deepFreeze([
    { href: "#/terminal", title: "Pro Charts & L2 Depth", sub: "Multi-timeframe candles, EMA / VWAP / BB, order-book depth" },
    { href: "#/markets/moving", title: "Live Movers & Volatility", sub: "24h movers and realised vol across the public tape" },
    { href: "#/markets/options", title: "Vol Surface & GEX", sub: "Options surface, skew and dealer gamma" },
    { href: "#/markets/outcomes", title: "Prediction & Weather", sub: "Outcome markets, spreads and settlement" },
    { href: "#/strategies/research", title: "Market Intelligence", sub: "Read-only data lake views" },
  ]);

  function renderLaunchpadHtml() {
    return (
      '<section class="fos-plate" data-fos-launchpad="1" aria-label="Pro charting and market intelligence launchpad">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">04 //</span> Pro Charting &amp; Market Intelligence</h3>' + pill("READ-ONLY", "") + "</div>" +
      '<div class="fos-launch">' +
      LAUNCH_TILES.map(function (t) {
        return '<a class="fos-launch-tile" href="' + esc(safeRoute(t.href, "#/licensed")) + '"><b>' + esc(t.title) + '</b><span class="fos-sub">' + esc(t.sub) + '</span><span class="fos-prov">' + esc(t.href) + "</span></a>";
      }).join("") +
      "</div>" +
      "</section>"
    );
  }

  /* Licensed workspace tabs (Wave 39-C). "overview" (or no tab) is the full hub; the others are focused slices of the
     same blocks, so every tab keeps the IP-firewall shield and the firewall scope drawer. */
  const LICENSED_TABS = deepFreeze(["overview", "algos", "costs", "research"]);
  const LICENSED_TAB_TITLES = deepFreeze({
    overview: "APEX TERMINAL · Hub",
    algos: "APEX TERMINAL · Execution Algos &amp; TCA",
    costs: "APEX TERMINAL · Cost &amp; Netting Toolkit",
    research: "APEX TERMINAL · Market Intelligence",
  });

  function normalizeLicensedTab(v) {
    const s = String(v === null || v === undefined ? "" : v).trim().toLowerCase();
    return LICENSED_TABS.indexOf(s) >= 0 ? s : "overview";
  }

  function renderLicensedTerminalHtml(payload, opts) {
    const o = isObj(opts) ? opts : {};
    const fw = EDITIONS.terminal.firewallHides;
    const tab = normalizeLicensedTab(o.tab);
    const pub = publicMarketPayload(payload);           // the IP firewall: nothing internal is read below this line
    const rmLive = !!(pub.usd_rate_map && pub.usd_rate_map.feed_backed);
    const ratesProv = rmLive ? "LIVE" : "OFFLINE";
    const ratesPanel = '<div class="fos-plate" data-fos-rates-panel="1"><div class="fos-head"><h4 class="fos-title">USD Borrow / Lend &amp; Public Funding (R1–R3)</h4><span class="fos-row-badges">' +
      renderProvenanceBadgeHtml(ratesProv) + pill(rmLive ? "LIVE PUBLIC MARKET" : "OFFLINE STANDBY", rmLive ? "ok" : "") + "</span></div>" + renderRatesTableHtml(pub) + "</div>";
    const tcaPanel = '<div class="fos-plate" data-fos-cost-model-panel="1"><div class="fos-head"><h4 class="fos-title">Pre-Trade Cost Model &amp; Toxicity Guard</h4><span class="fos-row-badges">' +
      renderProvenanceBadgeHtml("SIMULATED") + pill("COMMERCIAL MODEL", "info") + '</span></div><div data-fos-cost-model-body="1">' + renderCostModelHtml(o.algo) + "</div></div>";
    const costToolkit =
      '<section class="fos-plate" data-fos-cost-toolkit="1" aria-label="Cost-saving and capital-efficiency toolkit">' +
      '<div class="fos-head"><h3 class="fos-title"><span class="fos-idx">03 //</span> Cost-Saving &amp; Capital-Efficiency Toolkit</h3></div>' +
      '<div class="fos-grid-2">' +
      ratesPanel +
      renderAumCalcHtml(pub, o.aum, { commercial: true }) +
      "</div>" +
      tcaPanel +
      "</section>";
    let body;
    if (tab === "algos") {
      body = renderAlgoWorkbenchHtml(o.algo) + tcaPanel;
    } else if (tab === "costs") {
      body = costToolkit;
    } else if (tab === "research") {
      body = '<div class="fos-grid-2">' + ratesPanel + tcaPanel + "</div>" + renderLaunchpadHtml();
    } else {
      body = renderAlgoWorkbenchHtml(o.algo) + costToolkit + renderLaunchpadHtml();
    }
    return (
      '<section class="fos-root" data-fos-licensed-terminal="1" data-edition="terminal"' + (tab === "overview" ? "" : ' data-fos-licensed-tab="' + esc(tab) + '"') + ' aria-label="APEX TERMINAL licensed workspace">' +
      '<div class="fos-ip-shield" data-fos-ip-firewall="1" role="note">' +
      '<span class="fos-shield-glyph" aria-hidden="true">◆</span>' +
      "<span>APEX TERMINAL · COMMERCIAL LICENSED EDITION · ZERO PROPRIETARY ALPHA OR LIVE EXECUTION MODELS EXPOSED</span>" +
      "</div>" +
      '<div class="fos-console">' +
      '<div class="fos-head"><h2 class="fos-h1"><span class="fos-idx">03 //</span> ' + LICENSED_TAB_TITLES[tab] + "</h2>" + pill("Licensed", "accent") + "</div>" +
      renderTerminalKpis(pub, { algo: o.algo }) +
      "</div>" +
      body +
      '<details class="fos-deep-drawer" data-fos-firewall-scope="1"><summary>What the licensed edition never exposes</summary><div class="fos-deep-body"><ul class="fos-split-legend">' +
      fw.map(function (f) { return "<li>" + esc(f) + "</li>"; }).join("") +
      "</ul></div></details>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 12. Delegated interaction binding */
  function closestWithAttr(el, attr, stopAt) {
    let cur = el;
    let depth = 0;
    while (cur && depth < 12) {
      if (typeof cur.getAttribute === "function") {
        const v = cur.getAttribute(attr);
        if (v !== null && v !== undefined) return { el: cur, value: v };
      }
      if (cur === stopAt) break;
      cur = cur.parentNode;
      depth += 1;
    }
    return null;
  }

  function qsa(rootEl, sel) {
    if (!rootEl || typeof rootEl.querySelectorAll !== "function") return [];
    return Array.prototype.slice.call(rootEl.querySelectorAll(sel));
  }

  function syncPressed(rootEl, attr, value, groupSel) {
    qsa(rootEl, (groupSel ? groupSel + " " : "") + "[" + attr + "]").forEach(function (b) {
      const on = String(b.getAttribute(attr)) === String(value);
      if (b.classList) b.classList.toggle("is-on", on);
      if (b.hasAttribute && b.hasAttribute("aria-selected")) b.setAttribute("aria-selected", on ? "true" : "false");
      else b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function flash(el) {
    if (!el || !el.classList) return;
    el.classList.remove("fos-flash");
    void el.offsetWidth;
    el.classList.add("fos-flash");
  }

  function setReadout(rootEl, key, text) {
    qsa(rootEl, '[data-fos-readout="' + key + '"]').forEach(function (n) { n.textContent = text; });
  }

  function ensureState(st) {
    st.mm = normalizeMmState(st.mm);
    st.algo = normalizeAlgoState(st.algo);
    st.aum = normalizeAumState(st.aum);
    st.lens = normalizeLens(st.lens);
    st.edition = normalizeEdition(st.edition, { viewer: !!st.viewer });
    return st;
  }

  function bindInteractiveControls(rootEl, state, onChange) {
    const st = isObj(state) ? state : {};
    ensureState(st);
    if (!rootEl || typeof rootEl.addEventListener !== "function") return function noop() {};
    const prev = MOUNT_REGISTRY ? MOUNT_REGISTRY.get(rootEl) : null;
    if (typeof prev === "function") prev();
    const notify = typeof onChange === "function" ? onChange : null;

    function emit(kind, detail) {
      if (!notify) return;
      try { notify(kind, st, detail || {}); } catch (e) { /* a consumer error never breaks the controls */ }
    }

    // A flash marks a settled change (a click, or a slider's "change"), never every pixel of a drag.
    function refreshMm(quiet) {
      const m = computeMmQuote(st.mm, st.payload);
      qsa(rootEl, "[data-fos-mm-output]").forEach(function (out) { out.innerHTML = renderMmOutputHtml(m); if (!quiet) flash(out); });
      Object.keys(MM_LIMITS).forEach(function (k) { setReadout(rootEl, "mm:" + k, mmReadout(k, m.state[k])); });
    }

    function refreshAlgo(quiet) {
      const plan = computeAlgoPlan(st.algo);
      qsa(rootEl, "[data-fos-algo-output]").forEach(function (out) { out.innerHTML = renderAlgoOutputHtml(plan); if (!quiet) flash(out); });
      qsa(rootEl, "[data-fos-cost-model-body]").forEach(function (n) { n.innerHTML = renderCostModelHtml(st.algo); });
      qsa(rootEl, "[data-fos-algo-desc]").forEach(function (n) { n.textContent = plan.algo.code + ": " + plan.algo.desc; });
      setReadout(rootEl, "algo:notional_usd", fmtUsdCompact(plan.state.notional_usd));
    }

    function refreshAum(quiet) {
      const commercial = qsa(rootEl, '[data-fos-aum-calc][data-fos-commercial="1"]').length > 0;
      const calc = computeAumSavings(st.aum, st.payload, { commercial: commercial });
      qsa(rootEl, "[data-fos-aum-output]").forEach(function (out) { out.innerHTML = renderAumOutputHtml(calc); if (!quiet) flash(out); });
      setReadout(rootEl, "aum:aum_usd", fmtUsdCompact(calc.state.aum_usd));
      setReadout(rootEl, "aum:turnover_x", calc.state.turnover_x + "×");
      qsa(rootEl, 'input[data-aum-control="aum_usd"]').forEach(function (inp) { inp.value = String(calc.state.aum_usd); });
      syncPressed(rootEl, "data-aum-preset", calc.state.aum_usd);
    }

    function applyControl(group, key, value, quiet) {
      if (group === "mm") {
        const next = Object.assign({}, st.mm);
        next[key] = value;
        st.mm = normalizeMmState(next);
        if (key === "symbol") syncPressed(rootEl, "data-value", st.mm.symbol, '[data-fos-group="mm:symbol"]');
        refreshMm(quiet);
        emit("mm", { key: key, live: !!quiet });
      } else if (group === "algo") {
        const next = Object.assign({}, st.algo);
        next[key] = value;
        st.algo = normalizeAlgoState(next);
        if (key !== "notional_usd") syncPressed(rootEl, "data-value", st.algo[key], '[data-fos-group="algo:' + key + '"]');
        refreshAlgo(quiet);
        emit("algo", { key: key, live: !!quiet });
      } else if (group === "aum") {
        const next = Object.assign({}, st.aum);
        next[key] = value;
        st.aum = normalizeAumState(next);
        refreshAum(quiet);
        emit("aum", { key: key, live: !!quiet });
      }
    }

    /* Range drags fire "input" on every pixel: the newest value per control is applied once per animation frame (synchronously
       where there is no requestAnimationFrame, as in a Node VM); the "change" at release applies at once and flashes. */
    const rafFn = typeof root.requestAnimationFrame === "function" ? root.requestAnimationFrame.bind(root) : null;
    const cafFn = typeof root.cancelAnimationFrame === "function" ? root.cancelAnimationFrame.bind(root) : null;
    let pending = null;
    let pendingFrame = 0;
    function flushPending() {
      pendingFrame = 0;
      const p = pending;
      pending = null;
      if (p) Object.keys(p).forEach(function (k) { applyControl(p[k][0], p[k][1], p[k][2], true); });
    }
    function queueControl(group, key, value) {
      if (!rafFn) { applyControl(group, key, value, true); return; }
      pending = pending || {};
      pending[group + ":" + key] = [group, key, value];
      if (!pendingFrame) pendingFrame = rafFn(flushPending);
    }

    function onClick(ev) {
      const t = ev && ev.target;
      const ed = closestWithAttr(t, "data-set-edition", rootEl);
      if (ed) {
        st.edition = normalizeEdition(ed.value, { viewer: !!st.viewer });
        syncPressed(rootEl, "data-set-edition", st.edition);
        emit("edition", { edition: st.edition });
        return;
      }
      const lens = closestWithAttr(t, "data-fos-lens", rootEl);
      if (lens) {
        st.lens = normalizeLens(lens.value);
        syncPressed(rootEl, "data-fos-lens", st.lens);
        emit("lens", { lens: st.lens });
        return;
      }
      const groups = ["mm", "algo", "aum"];
      for (let i = 0; i < groups.length; i++) {
        const hit = closestWithAttr(t, "data-" + groups[i] + "-control", rootEl);
        if (hit && hit.el && typeof hit.el.getAttribute === "function" && hit.el.getAttribute("data-value") !== null) {
          applyControl(groups[i], hit.value, hit.el.getAttribute("data-value"));
          return;
        }
      }
    }

    function controlOf(t) {
      if (!t || typeof t.getAttribute !== "function") return null;
      if (t.getAttribute("data-value") !== null) return null;
      const groups = ["mm", "algo", "aum"];
      for (let i = 0; i < groups.length; i++) {
        const key = t.getAttribute("data-" + groups[i] + "-control");
        if (key) return [groups[i], key];
      }
      return null;
    }

    function onInput(ev) {
      const t = ev && ev.target;
      const c = controlOf(t);
      if (c) queueControl(c[0], c[1], t.value);
    }

    function onSettle(ev) {
      const t = ev && ev.target;
      const c = controlOf(t);
      if (!c) return;
      if (pending) { delete pending[c[0] + ":" + c[1]]; }
      applyControl(c[0], c[1], t.value, false);
    }

    rootEl.addEventListener("click", onClick);
    rootEl.addEventListener("input", onInput);
    rootEl.addEventListener("change", onSettle);
    function unbind() {
      rootEl.removeEventListener("click", onClick);
      rootEl.removeEventListener("input", onInput);
      rootEl.removeEventListener("change", onSettle);
      if (pendingFrame && cafFn) cafFn(pendingFrame);
      pendingFrame = 0;
      pending = null;
      if (MOUNT_REGISTRY) MOUNT_REGISTRY.delete(rootEl);
    }
    if (MOUNT_REGISTRY) MOUNT_REGISTRY.set(rootEl, unbind);
    return unbind;
  }

  function renderProvenanceBadgeHtml(tier) {
    const up = String(tier || "OFFLINE").trim().toUpperCase();
    const t = (up === "LIVE" || up === "PAPER" || up === "SIMULATED" || up === "OFFLINE") ? up : "OFFLINE";
    const tone = t === "LIVE" ? "ok" : (t === "PAPER" ? "info" : (t === "SIMULATED" ? "warn" : ""));
    return (
      '<span class="fos-pill' +
      (tone ? " is-" + esc(tone) : "") +
      " v23-prov v23-prov-" +
      esc(t.toLowerCase()) +
      '" data-provenance-badge="' +
      esc(t) +
      '">' +
      esc(t) +
      "</span>"
    );
  }

  function _esCsvCell(v) {
    if (v === null || v === undefined) return "";
    let s = typeof v === "number" ? (Number.isFinite(v) ? String(v) : "") : String(v);
    s = s.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, " ");
    if (/^[=+\-@\t\r]/.test(s) && !/^[+-]?\d+(?:\.\d+)?%?$/.test(s)) s = "'" + s;
    return /[",\r\n]/.test(s) ? ('"' + s.replace(/"/g, '""') + '"') : s;
  }

  function exportPublicRates(payload, format) {
    const pub = publicMarketPayload(payload);
    const rm = pub.usd_rate_map;
    const rows = rm && rm.feed_backed ? arr(rm.rows).filter(isObj) : [];
    const fmt = String(format || "json").trim().toLowerCase() === "csv" ? "csv" : "json";
    if (fmt === "csv") {
      const hdr = ["venue", "instrument", "tenor", "borrow_apr_pct", "lend_carry_apr_pct"];
      const lines = [hdr.map(_esCsvCell).join(",")];
      rows.forEach(function (r) {
        lines.push([r.venue || "", r.instrument || "", r.tenor || "", isNum(r.borrow_apr_pct) ? r.borrow_apr_pct : "", isNum(r.lend_carry_apr_pct) ? r.lend_carry_apr_pct : ""].map(_esCsvCell).join(","));
      });
      return { filename: "apex_public_rates.csv", mime: "text/csv;charset=utf-8", content: lines.join("\n") };
    }
    return {
      filename: "apex_public_rates.json",
      mime: "application/json;charset=utf-8",
      content: JSON.stringify({
        edition: "terminal_public",
        provenance: rows.length ? "LIVE" : "OFFLINE",
        rows: rows.map(function (r) {
          return {
            borrow_apr_pct: isNum(r.borrow_apr_pct) ? r.borrow_apr_pct : null,
            instrument: String(r.instrument || ""),
            lend_carry_apr_pct: isNum(r.lend_carry_apr_pct) ? r.lend_carry_apr_pct : null,
            tenor: String(r.tenor || ""),
            venue: String(r.venue || ""),
          };
        }),
        schema: "apex.export.public_rates.v1",
      }, null, 2),
    };
  }

  /* ------------------------------------------------------------------ export */
  root.ApexEditionStudio = Object.freeze({
    VERSION: VERSION,
    version: VERSION,
    EDITIONS: EDITIONS,
    EDITION_IDS: EDITION_IDS,
    PRIME_LENSES: PRIME_LENSES,
    INTAFACED_SPEC: INTAFACED_SPEC,
    ALGOS: ALGOS,
    AUM_PRESETS: AUM_PRESETS,
    TERMINAL_ALLOWED_ROUTES: TERMINAL_ALLOWED_ROUTES,
    VIEWER_DENIED_ROUTES: VIEWER_DENIED_ROUTES,
    LICENSED_TABS: LICENSED_TABS,
    normalizeLicensedTab: normalizeLicensedTab,
    esc: esc,
    renderProvenanceBadgeHtml: renderProvenanceBadgeHtml,
    exportPublicRates: exportPublicRates,
    normalizeEdition: normalizeEdition,
    getEdition: getEdition,
    getEditionNav: getEditionNav,
    isRouteAllowed: isRouteAllowed,
    resolveRoute: resolveRoute,
    normalizeLens: normalizeLens,
    lensBlocks: lensBlocks,
    renderEditionSwitcherHtml: renderEditionSwitcherHtml,
    renderPageGuideBannerHtml: renderPageGuideBannerHtml,
    renderPrimeLensBarHtml: renderPrimeLensBarHtml,
    renderIntafacedDeskHtml: renderIntafacedDeskHtml,
    renderIntafacedLiveTelemetryHtml: renderIntafacedLiveTelemetryHtml,
    renderLicensedTerminalHtml: renderLicensedTerminalHtml,
    computeMmQuote: computeMmQuote,
    computeAlgoPlan: computeAlgoPlan,
    computeAumSavings: computeAumSavings,
    publicMarketPayload: publicMarketPayload,
    scheduleWeights: scheduleWeights,
    bindInteractiveControls: bindInteractiveControls,
  });
})(typeof window !== "undefined" ? window : globalThis);
