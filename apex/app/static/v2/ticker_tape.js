/* APEX Terminal — Live Multi-Venue Institutional Telemetry Ticker Tape & Inline SVG Icon Kit.
   Zero-dependency vanilla JS, 100% CSP 'self' compliant:
   zero external URLs, zero network calls, zero inline event handlers.
   Works identically in browsers and headless Node VM. */
(function (root) {
  "use strict";

  /* ------------------------------------------------------------------ 1. Inline SVG Icon Kit */
  function svgWrap(paths) {
    return (
      '<svg class="wow-ico" viewBox="0 0 24 24" width="15" height="15" ' +
      'fill="none" stroke="currentColor" stroke-width="1.8" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      paths +
      "</svg>"
    );
  }

  const ICONS = Object.freeze({
    terminal: svgWrap(
      '<path d="M4 5h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z"/>' +
      '<path d="m7 10 3 2.5L7 15"/><path d="M12.5 15H17"/>'
    ),
    radar: svgWrap(
      '<path d="M12 2a10 10 0 1 0 10 10"/><path d="M12 6a6 6 0 1 0 6 6"/>' +
      '<path d="M12 12 19 5"/><path d="M12 11.2a.8.8 0 1 0 .01 1.6.8.8 0 0 0-.01-1.6Z"/>'
    ),
    shield: svgWrap(
      '<path d="M12 2.5 4.5 5.5v6c0 4.9 3.2 8.8 7.5 10 4.3-1.2 7.5-5.1 7.5-10v-6L12 2.5Z"/>' +
      '<path d="m9.2 12.2 1.9 1.9 3.8-4.2"/>'
    ),
    lightning: svgWrap(
      '<path d="M13 2 4.5 13.2H11L10.2 22l9.3-11.6H13L13 2Z"/>'
    ),
    layers: svgWrap(
      '<path d="m12 3 9 4.8-9 4.8-9-4.8L12 3Z"/>' +
      '<path d="m3 12.2 9 4.8 9-4.8"/><path d="m3 16.5 9 4.8 9-4.8"/>'
    ),
    chart: svgWrap(
      '<path d="M3 19.5h18"/><path d="m4.5 15 4.5-4.5 3.6 3.2 6.9-7.2"/>' +
      '<path d="M15.5 6.5h4v4"/>'
    ),
    wallet: svgWrap(
      '<path d="M4 6.5h15a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2Z"/>' +
      '<path d="M15.5 11.5H21v3.5h-5.5a1.75 1.75 0 0 1 0-3.5Z"/>'
    ),
    globe: svgWrap(
      '<path d="M12 2.5a9.5 9.5 0 1 0 0 19 9.5 9.5 0 0 0 0-19Z"/>' +
      '<path d="M2.8 12h18.4"/><path d="M12 2.5c2.7 2.6 4.2 6 4.2 9.5s-1.5 6.9-4.2 9.5"/>' +
      '<path d="M12 2.5C9.3 5.1 7.8 8.5 7.8 12s1.5 6.9 4.2 9.5"/>'
    ),
    sliders: svgWrap(
      '<path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h16"/>' +
      '<path d="M8 4v4"/><path d="M15 10v4"/><path d="M10 16v4"/>'
    ),
    book: svgWrap(
      '<path d="M3.5 5.5A2.5 2.5 0 0 1 6 3h5.5v17H6a2.5 2.5 0 0 0-2.5 2V5.5Z"/>' +
      '<path d="M20.5 5.5A2.5 2.5 0 0 0 18 3h-5.5v17H18a2.5 2.5 0 0 1 2.5 2V5.5Z"/>'
    ),
    alert: svgWrap(
      '<path d="M10.4 3.6 2.6 17.5A1.8 1.8 0 0 0 4.2 20h15.6a1.8 1.8 0 0 0 1.6-2.5L13.6 3.6a1.8 1.8 0 0 0-3.2 0Z"/>' +
      '<path d="M12 9v4.5"/><path d="M12 16.7h.01"/>'
    ),
    check: svgWrap(
      '<path d="M12 2.5a9.5 9.5 0 1 0 0 19 9.5 9.5 0 0 0 0-19Z"/>' +
      '<path d="m8.3 12.2 2.5 2.5 4.9-5.2"/>'
    ),
    lock: svgWrap(
      '<path d="M6 10.5h12a1.5 1.5 0 0 1 1.5 1.5v7.5A1.5 1.5 0 0 1 18 21H6a1.5 1.5 0 0 1-1.5-1.5V12A1.5 1.5 0 0 1 6 10.5Z"/>' +
      '<path d="M8.5 10.5V7.3a3.5 3.5 0 0 1 7 0v3.2"/><path d="M12 14.5v2.5"/>'
    ),
  });

  const PRIORITY_COINS = Object.freeze(["BTC", "ETH", "SOL", "HYPE"]);
  const ALLOWED_SECTIONS = Object.freeze([
    "home",
    "terminal",
    "trade",
    "markets",
    "strategies",
    "risk",
    "treasury",
    "system",
  ]);
  const ALLOWED_ROUTES = Object.freeze([
    "#/terminal",
    "#/markets",
    "#/risk",
    "#/treasury",
    "#/home",
    "#/trade",
    "#/strategies",
    "#/system",
  ]);
  const ALLOWED_TONES = new Set(["ok", "up", "down", "warn", "info", "halt", "neutral"]);
  const ALLOWED_BEACONS = new Set(["live", "paper", "halt", "warn"]);
  const ALLOWED_FLASHES = new Set(["up", "down"]);

  const ROUTE_SECTION_RE = /^#\/(home|terminal|trade|markets|strategies|risk|treasury|system)(?:\/[a-z0-9_-]{1,24})?$/;
  const ROUTE_COIN_RE = /^#\/coin\/[A-Z0-9._-]{1,20}$/;

  /* Wave 40-C: Edition-3 (APEX TERMINAL) IP firewall.
     Owner-only routes never become ticker jump targets inside the commercial licensed terminal (or for
     read-only viewers). The licensed edition also keeps only the route roots its shell actually serves, and
     drops fund-book items (desk mode, NAV / PnL / leverage, Intafaced MM readiness, ledger posture). */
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
  const TERMINAL_ROUTE_ROOTS = Object.freeze([
    "#/licensed",
    "#/terminal",
    "#/markets/moving",
    "#/markets/options",
    "#/markets/outcomes",
    "#/strategies/research",
    "#/system/guide",
  ]);
  const TERMINAL_HIDDEN_ITEM_IDS = Object.freeze([
    "desk-mode",
    "port-nav",
    "port-pnl",
    "port-lev",
    "intafaced-mm",
    "security-ledger",
  ]);

  /* ------------------------------------------------------------------ 2. Pure Security & Formatting Helpers */
  function escapeHtml(val) {
    if (val === null || val === undefined) return "";
    return String(val).replace(/[&<>"'`]/g, function (ch) {
      switch (ch) {
        case "&": return "&amp;";
        case "<": return "&lt;";
        case ">": return "&gt;";
        case '"': return "&quot;";
        case "'": return "&#39;";
        case "`": return "&#96;";
        default: return ch;
      }
    });
  }

  function sanitizeRoute(raw) {
    if (typeof raw !== "string") return null;
    const trimmed = raw.trim();
    if (!trimmed || trimmed.length > 64) return null;
    if (/[\s"'<>\\]/.test(trimmed) || trimmed.indexOf("..") !== -1) return null;
    if (ROUTE_SECTION_RE.test(trimmed)) return trimmed;
    if (ROUTE_COIN_RE.test(trimmed)) return trimmed;
    return null;
  }

  function routeMatchesRoot(path, prefix) {
    return path === prefix || path.indexOf(prefix + "/") === 0;
  }

  /* Resolves the active edition: explicit opts.edition first, then the shell's body[data-edition]. */
  function resolveEdition(opts) {
    let ed = "";
    if (opts && typeof opts === "object" && opts.edition !== undefined && opts.edition !== null) {
      ed = String(opts.edition).trim().toLowerCase();
    }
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

  function isFirewalled(opts) {
    return resolveEdition(opts) === "terminal" || Boolean(opts && typeof opts === "object" && opts.viewer === true);
  }

  function isOwnerRoute(route) {
    for (let i = 0; i < OWNER_ONLY_ROUTES.length; i++) {
      if (routeMatchesRoot(route, OWNER_ONLY_ROUTES[i])) return true;
    }
    return false;
  }

  /* Sanitizes a route and applies the licensed-edition / viewer firewall. Returns null when the target is not allowed. */
  function firewallRoute(raw, opts) {
    const safe = sanitizeRoute(raw);
    if (!safe) return null;
    if (!isFirewalled(opts)) return safe;
    if (isOwnerRoute(safe)) return null;
    if (resolveEdition(opts) !== "terminal") return safe;
    const target = safe === "#/markets" ? "#/markets/moving" : safe;
    for (let i = 0; i < TERMINAL_ROUTE_ROOTS.length; i++) {
      if (routeMatchesRoot(target, TERMINAL_ROUTE_ROOTS[i])) return target;
    }
    return null;
  }

  function applyEditionItemFilter(items, opts) {
    const list = Array.isArray(items) ? items : [];
    if (resolveEdition(opts) !== "terminal") return list;
    return list.filter(function (item) {
      const id = item && typeof item === "object" ? String(item.id || "") : "";
      return TERMINAL_HIDDEN_ITEM_IDS.indexOf(id) === -1;
    });
  }

  function sanitizeId(raw, fallback) {
    const cleaned = String(raw || "").replace(/[^A-Za-z0-9_.:-]/g, "_").slice(0, 48);
    return cleaned || fallback;
  }

  function toFinite(val) {
    if (typeof val === "boolean" || val === null || val === undefined || val === "") return null;
    const n = Number(val);
    return Number.isFinite(n) ? n : null;
  }

  function fmtUsdCompact(n) {
    if (n === null || !Number.isFinite(n)) return null;
    const abs = Math.abs(n);
    const sign = n < 0 ? "-" : "";
    if (abs >= 1e9) return sign + "$" + (abs / 1e9).toFixed(2) + "B";
    if (abs >= 1e6) return sign + "$" + (abs / 1e6).toFixed(2) + "M";
    if (abs >= 1e4) return sign + "$" + Math.round(abs).toLocaleString("en-US");
    if (abs >= 100) return sign + "$" + Math.round(abs).toLocaleString("en-US");
    return sign + "$" + abs.toFixed(2);
  }

  function fmtSignedUsd(n) {
    if (n === null || !Number.isFinite(n)) return null;
    const abs = Math.abs(n);
    const sign = n > 0 ? "+" : n < 0 ? "-" : "";
    if (abs >= 1e6) return sign + "$" + (abs / 1e6).toFixed(2) + "M";
    if (abs >= 1e3) return sign + "$" + Math.round(abs).toLocaleString("en-US");
    return sign + "$" + abs.toFixed(2);
  }

  function fmtPctYr(pctValue, signed) {
    if (pctValue === null || !Number.isFinite(pctValue)) return null;
    const sign = signed && pctValue > 0 ? "+" : pctValue < 0 ? "-" : "";
    return sign + Math.abs(pctValue).toFixed(1) + "%/yr";
  }

  function fmtLev(n, signed) {
    if (n === null || !Number.isFinite(n)) return null;
    const sign = signed && n > 0 ? "+" : n < 0 ? "-" : "";
    return sign + Math.abs(n).toFixed(2) + "x";
  }

  function safeIcon(name) {
    if (typeof name === "string" && Object.prototype.hasOwnProperty.call(ICONS, name)) {
      return ICONS[name];
    }
    return "";
  }

  function safeTone(tone) {
    return typeof tone === "string" && ALLOWED_TONES.has(tone) ? tone : "neutral";
  }

  function safeBeacon(beacon) {
    return typeof beacon === "string" && ALLOWED_BEACONS.has(beacon) ? beacon : null;
  }

  /* ------------------------------------------------------------------ 3. Telemetry Extraction */
  function hasFlag(flags, targets) {
    if (!flags) return false;
    if (Array.isArray(flags)) {
      for (let i = 0; i < flags.length; i++) {
        const entry = flags[i];
        const token = typeof entry === "string"
          ? entry
          : (entry && typeof entry === "object" ? (entry.name || entry.flag || entry.kind || entry.label || "") : "");
        const up = String(token).toUpperCase();
        for (let j = 0; j < targets.length; j++) {
          if (up.indexOf(targets[j]) !== -1) return true;
        }
      }
      return false;
    }
    if (typeof flags === "object") {
      const keys = Object.keys(flags);
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        const up = k.toUpperCase();
        if (flags[k]) {
          for (let j = 0; j < targets.length; j++) {
            if (up.indexOf(targets[j]) !== -1) return true;
          }
        }
      }
    }
    return false;
  }

  function resolveDeskMode(data) {
    const desk = (data.desk && typeof data.desk === "object") ? data.desk : {};
    const mainnet = (data.mainnet && typeof data.mainnet === "object") ? data.mainnet : {};
    const overview = (data.overview && typeof data.overview === "object") ? data.overview : {};
    const modeStr = String(
      data.desk_mode || data.mode || data.money || desk.active || ""
    ).trim().toLowerCase();

    const halted = Boolean(
      data.halted === true ||
      data.halt === true ||
      data.flatten === true ||
      data.kill_switch === true ||
      String(data.kill_switch || "").toLowerCase() === "halted" ||
      String(data.kill_switch || "").toLowerCase() === "active" ||
      mainnet.halt === true ||
      mainnet.flatten === true ||
      desk.halt === true ||
      desk.halted === true ||
      modeStr === "halted" ||
      modeStr === "halt" ||
      modeStr === "killed" ||
      hasFlag(data.flags, ["HALT", "FLATTEN"]) ||
      hasFlag(overview.flags, ["HALT", "FLATTEN"]) ||
      hasFlag(desk.flags, ["HALT", "FLATTEN"])
    );

    if (halted) {
      return {
        id: "desk-mode",
        label: "DESK",
        value: "HALTED",
        meta: "KILL SWITCH",
        numericValue: -1,
        tone: "halt",
        beacon: "halt",
        icon: "alert",
        route: "#/risk",
      };
    }

    const isLive = Boolean(
      mainnet.armed === true ||
      data.mainnet_armed === true ||
      desk.mainnet_armed === true ||
      modeStr === "live" ||
      modeStr === "mainnet"
    );

    if (isLive) {
      return {
        id: "desk-mode",
        label: "DESK",
        value: "LIVE",
        meta: mainnet.armed === true || data.mainnet_armed === true ? "MAINNET ARMED" : "MAINNET",
        numericValue: 2,
        tone: "ok",
        beacon: "live",
        icon: "radar",
        route: "#/terminal",
      };
    }

    const sub = modeStr === "testnet" ? "TESTNET" : "SHADOW";
    return {
      id: "desk-mode",
      label: "DESK",
      value: "PAPER / SHADOW",
      meta: sub === "TESTNET" ? "TESTNET" : "",
      numericValue: 1,
      tone: "info",
      beacon: "paper",
      icon: "shield",
      route: "#/terminal",
    };
  }

  function extractAnnPct(entry, pctField, fracField) {
    if (!entry || typeof entry !== "object") return null;
    const directPct = toFinite(entry[pctField]);
    if (directPct !== null) return directPct;
    const frac = toFinite(entry[fracField]);
    if (frac !== null) return frac * 100;
    return null;
  }

  function extractFundingCarryItems(data) {
    const out = [];
    const xm = (data.cross_venue_matrix && typeof data.cross_venue_matrix === "object")
      ? data.cross_venue_matrix
      : {};
    const leadersRaw = Array.isArray(xm.hl_funding_leaders)
      ? xm.hl_funding_leaders
      : (Array.isArray(data.hl_funding_leaders)
          ? data.hl_funding_leaders
          : (Array.isArray(data.funding_leaders)
              ? data.funding_leaders
              : (Array.isArray(data.funding) ? data.funding : [])));

    const spreadsRaw = Array.isArray(xm.spreads)
      ? xm.spreads
      : (Array.isArray(data.arb_spreads)
          ? data.arb_spreads
          : (Array.isArray(data.spreads) ? data.spreads : []));

    /* Index coin carry candidates cleanly */
    const byCoin = new Map();
    for (let i = 0; i < leadersRaw.length; i++) {
      const row = leadersRaw[i];
      if (!row || typeof row !== "object") continue;
      const coin = String(row.coin || row.symbol || "").trim();
      if (!coin) continue;
      const key = coin.toUpperCase();
      const annPct = extractAnnPct(row, "ann_pct", "ann");
      if (annPct === null) continue;
      if (!byCoin.has(key)) {
        byCoin.set(key, { coin: coin, annPct: annPct });
      }
    }

    /* Fall back to spreads if a priority coin wasn't in hl_funding_leaders */
    for (let i = 0; i < spreadsRaw.length; i++) {
      const sp = spreadsRaw[i];
      if (!sp || typeof sp !== "object") continue;
      const coin = String(sp.coin || sp.symbol || "").trim();
      if (!coin) continue;
      const key = coin.toUpperCase();
      if (byCoin.has(key)) continue;
      const spPct = extractAnnPct(sp, "short_ann_pct", "short_ann");
      const fallbackPct = spPct !== null ? spPct : extractAnnPct(sp, "ann_spread_pct", "ann_spread");
      if (fallbackPct !== null) {
        byCoin.set(key, { coin: coin, annPct: fallbackPct });
      }
    }

    /* Pick priority flagship coins (BTC, ETH, SOL, HYPE) first, then top remaining by |carry| */
    const selected = [];
    const pickedKeys = new Set();
    for (let i = 0; i < PRIORITY_COINS.length; i++) {
      const pk = PRIORITY_COINS[i];
      if (byCoin.has(pk)) {
        selected.push(byCoin.get(pk));
        pickedKeys.add(pk);
      }
    }
    if (selected.length < 4) {
      const rest = [];
      byCoin.forEach(function (entry, key) {
        if (!pickedKeys.has(key)) rest.push(entry);
      });
      rest.sort(function (a, b) {
        return Math.abs(b.annPct) - Math.abs(a.annPct);
      });
      for (let i = 0; i < rest.length && selected.length < 4; i++) {
        selected.push(rest[i]);
      }
    }

    for (let i = 0; i < selected.length; i++) {
      const item = selected[i];
      const valStr = fmtPctYr(item.annPct, true);
      if (!valStr) continue;
      out.push({
        id: "carry-" + sanitizeId(item.coin.toUpperCase(), String(i)),
        label: item.coin,
        value: valStr,
        meta: "CARRY",
        numericValue: Number(item.annPct.toFixed(4)),
        tone: item.annPct > 0 ? "up" : item.annPct < 0 ? "down" : "neutral",
        icon: "lightning",
        route: "#/markets",
      });
    }

    /* Best cross-venue arbitrage spread */
    let bestArb = null;
    for (let i = 0; i < spreadsRaw.length; i++) {
      const sp = spreadsRaw[i];
      if (!sp || typeof sp !== "object") continue;
      const coin = String(sp.coin || sp.symbol || "").trim();
      const spreadPct = extractAnnPct(sp, "ann_spread_pct", "ann_spread");
      if (!coin || spreadPct === null) continue;
      if (!bestArb || spreadPct > bestArb.spreadPct) {
        bestArb = {
          coin: coin,
          spreadPct: spreadPct,
          longVenue: String(sp.long_venue || "").trim(),
          shortVenue: String(sp.short_venue || "").trim(),
        };
      }
    }

    if (bestArb) {
      const venuePair = (bestArb.longVenue && bestArb.shortVenue)
        ? (bestArb.longVenue + "->" + bestArb.shortVenue)
        : "X-VENUE";
      out.push({
        id: "arb-best",
        label: "ARB " + bestArb.coin,
        value: fmtPctYr(bestArb.spreadPct, true),
        meta: venuePair,
        numericValue: Number(bestArb.spreadPct.toFixed(4)),
        tone: bestArb.spreadPct > 0 ? "up" : "neutral",
        icon: "globe",
        route: "#/markets",
      });
    }

    return out;
  }

  function extractPortfolioItems(data) {
    const out = [];
    const portfolio = (data.portfolio && typeof data.portfolio === "object") ? data.portfolio : {};
    const account = (data.account && typeof data.account === "object") ? data.account : {};
    const desk = (data.desk && typeof data.desk === "object") ? data.desk : {};
    const risk = (data.risk && typeof data.risk === "object")
      ? data.risk
      : ((desk.risk && typeof desk.risk === "object") ? desk.risk : {});

    /* Pick active desk account if present */
    let deskAcct = {};
    const activeName = String(desk.active || data.money || "").toLowerCase();
    if (activeName === "mainnet" || activeName === "live") {
      deskAcct = (desk.mainnet && typeof desk.mainnet === "object") ? desk.mainnet : (desk.live || {});
    } else if (desk.live && typeof desk.live === "object" && toFinite(desk.live.equity) !== null) {
      deskAcct = desk.live;
    } else if (desk.mainnet && typeof desk.mainnet === "object" && toFinite(desk.mainnet.equity) !== null) {
      deskAcct = desk.mainnet;
    }

    const nav = toFinite(
      portfolio.nav !== undefined ? portfolio.nav
        : portfolio.nav_usd !== undefined ? portfolio.nav_usd
          : portfolio.equity !== undefined ? portfolio.equity
            : account.equity !== undefined ? account.equity
              : deskAcct.equity !== undefined ? deskAcct.equity
                : data.nav !== undefined ? data.nav
                  : data.equity
    );

    const deskWin = (deskAcct.windows && typeof deskAcct.windows === "object") ? deskAcct.windows : {};
    const win1d = (deskWin["1d"] && typeof deskWin["1d"] === "object")
      ? deskWin["1d"]
      : ((deskWin.day && typeof deskWin.day === "object") ? deskWin.day : {});

    const dailyPnl = toFinite(
      portfolio.daily_pnl !== undefined ? portfolio.daily_pnl
        : portfolio.day_pnl !== undefined ? portfolio.day_pnl
          : portfolio.pnl_1d !== undefined ? portfolio.pnl_1d
            : account.daily_pnl !== undefined ? account.daily_pnl
              : account.day_pnl !== undefined ? account.day_pnl
                : win1d.total_pnl !== undefined ? win1d.total_pnl
                  : data.daily_pnl !== undefined ? data.daily_pnl
                    : data.day_pnl
    );

    let grossLev = toFinite(
      portfolio.gross_leverage !== undefined ? portfolio.gross_leverage
        : portfolio.gross_x !== undefined ? portfolio.gross_x
          : risk.gross_leverage !== undefined ? risk.gross_leverage
            : risk.gross_x !== undefined ? risk.gross_x
              : data.gross_leverage
    );

    let netLev = toFinite(
      portfolio.net_leverage !== undefined ? portfolio.net_leverage
        : portfolio.net_x !== undefined ? portfolio.net_x
          : risk.net_leverage !== undefined ? risk.net_leverage
            : risk.net_x !== undefined ? risk.net_x
              : data.net_leverage
    );

    /* Derive gross & net leverage from open positions + NAV when not directly provided */
    if ((grossLev === null || netLev === null) && nav !== null && nav > 0) {
      const openPos = Array.isArray(deskAcct.open)
        ? deskAcct.open
        : (Array.isArray(portfolio.open) ? portfolio.open : (Array.isArray(desk.open) ? desk.open : null));
      if (openPos && openPos.length > 0) {
        let grossUsd = 0;
        let netUsd = 0;
        for (let i = 0; i < openPos.length; i++) {
          const pos = openPos[i];
          if (!pos || typeof pos !== "object") continue;
          const v = toFinite(pos.value !== undefined ? pos.value : pos.notional);
          if (v === null) continue;
          const absV = Math.abs(v);
          const side = String(pos.side || "").toLowerCase();
          grossUsd += absV;
          netUsd += (side === "short" || side === "sell") ? -absV : absV;
        }
        if (grossLev === null) grossLev = grossUsd / nav;
        if (netLev === null) netLev = netUsd / nav;
      }
    }

    if (nav !== null) {
      out.push({
        id: "port-nav",
        label: "NAV",
        value: fmtUsdCompact(nav),
        meta: "",
        numericValue: nav,
        tone: "neutral",
        icon: "wallet",
        route: "#/treasury",
      });
    }

    if (dailyPnl !== null) {
      out.push({
        id: "port-pnl",
        label: "24H PNL",
        value: fmtSignedUsd(dailyPnl),
        meta: "",
        numericValue: dailyPnl,
        tone: dailyPnl > 0 ? "up" : dailyPnl < 0 ? "down" : "neutral",
        icon: "chart",
        route: "#/terminal",
      });
    }

    if (grossLev !== null || netLev !== null) {
      const gStr = grossLev !== null ? fmtLev(grossLev, false) : "--";
      const nStr = netLev !== null ? fmtLev(netLev, true) : "--";
      out.push({
        id: "port-lev",
        label: "LEV G/N",
        value: gStr + " / " + nStr,
        meta: "",
        numericValue: grossLev !== null ? Number(grossLev.toFixed(4)) : Number(netLev.toFixed(4)),
        tone: grossLev !== null && grossLev >= 2.0 ? "warn" : "neutral",
        icon: "sliders",
        route: "#/risk",
      });
    }

    return out;
  }

  function extractIntafacedMmItem(data) {
    const mm = (data.intafaced_mm && typeof data.intafaced_mm === "object")
      ? data.intafaced_mm
      : ((data.mm && typeof data.mm === "object") ? data.mm : null);
    if (!mm || mm.error) return null;

    let ready = toFinite(mm.ready_modules);
    let total = toFinite(mm.total_modules);
    if ((ready === null || total === null) && Array.isArray(mm.modules)) {
      total = mm.modules.length;
      ready = 0;
      for (let i = 0; i < mm.modules.length; i++) {
        if (mm.modules[i] && mm.modules[i].present) ready += 1;
      }
    }
    if (ready === null && total === null) return null;
    const r = ready !== null ? Math.max(0, Math.round(ready)) : 0;
    const t = total !== null ? Math.max(0, Math.round(total)) : r;
    const rawStatus = String(mm.adapter_status || "").toLowerCase();
    const meta = rawStatus.indexOf("live") !== -1
      ? "LIVE"
      : (rawStatus.indexOf("staged") !== -1 ? "STAGED" : "");

    return {
      id: "intafaced-mm",
      label: "INTAFACED MM",
      value: r + "/" + t + " READY",
      meta: meta,
      numericValue: r,
      tone: t > 0 && r === t ? "ok" : (r > 0 ? "warn" : "down"),
      icon: "layers",
      route: "#/treasury",
    };
  }

  function extractSecurityLedgerItem(data) {
    const ts = (data.investor_tearsheet && typeof data.investor_tearsheet === "object")
      ? data.investor_tearsheet
      : {};
    const sec = (data.security && typeof data.security === "object")
      ? data.security
      : ((data.ledger_verify && typeof data.ledger_verify === "object") ? data.ledger_verify : {});
    const resLedger = (data.research && data.research.ledger && typeof data.research.ledger === "object")
      ? data.research.ledger
      : {};
    const treasLedger = (data.ledger && typeof data.ledger === "object") ? data.ledger : {};

    const chained = toFinite(
      sec.chained !== undefined ? sec.chained
        : sec.chained_entries !== undefined ? sec.chained_entries
          : sec.verified_lines !== undefined ? sec.verified_lines
            : ts.ledger_lines !== undefined ? ts.ledger_lines
              : resLedger.entries !== undefined ? resLedger.entries
                : data.ledger_chained
    );

    const unprovenRaw = toFinite(
      sec.unproven !== undefined ? sec.unproven
        : sec.unproven_count !== undefined ? sec.unproven_count
          : sec.invalid !== undefined ? sec.invalid
            : sec.failed !== undefined ? sec.failed
              : ts.unproven !== undefined ? ts.unproven
                : treasLedger.unreadable !== undefined ? treasLedger.unreadable
                  : data.ledger_unproven
    );

    if (chained === null && unprovenRaw === null) return null;

    const cCount = chained !== null ? Math.max(0, Math.round(chained)) : 0;
    const uCount = unprovenRaw !== null ? Math.max(0, Math.round(unprovenRaw)) : 0;
    const tone = uCount > 0 ? "warn" : (cCount > 0 ? "ok" : "neutral");

    return {
      id: "security-ledger",
      label: "LEDGER",
      value: cCount + " chained",
      meta: uCount + " unproven",
      numericValue: cCount,
      tone: tone,
      icon: uCount > 0 ? "alert" : "lock",
      route: "#/risk",
    };
  }

  function buildTickerItems(pageData, opts) {
    const data = (pageData && typeof pageData === "object") ? pageData : {};
    const items = [];

    /* 1. Desk mode / kill-switch status */
    items.push(resolveDeskMode(data));

    /* 2. Portfolio NAV / 24h PnL / Gross & Net leverage */
    const portItems = extractPortfolioItems(data);
    for (let i = 0; i < portItems.length; i++) items.push(portItems[i]);

    /* 3. Top live coin funding carry opportunities + best cross-venue arb spread */
    const carryItems = extractFundingCarryItems(data);
    for (let i = 0; i < carryItems.length; i++) items.push(carryItems[i]);

    /* 4. Intafaced MM Desk module readiness */
    const mmItem = extractIntafacedMmItem(data);
    if (mmItem) items.push(mmItem);

    /* 5. Security posture / Ledger verification badge */
    const secItem = extractSecurityLedgerItem(data);
    if (secItem) items.push(secItem);

    return applyEditionItemFilter(items, opts);
  }

  /* ------------------------------------------------------------------ 4. HTML Renderer */
  function renderItemHtml(item, opts) {
    const o = opts || {};
    const id = sanitizeId(item && item.id, "item");
    const label = escapeHtml(item && item.label);
    const value = escapeHtml(item && item.value);
    const meta = escapeHtml(item && item.meta);
    const tone = safeTone(item && item.tone);
    const beacon = safeBeacon(item && item.beacon);
    const iconSvg = safeIcon(item && item.icon);
    const safeHref = o.firewall ? firewallRoute(item && item.route, o.firewall) : sanitizeRoute(item && item.route);
    const flash = (o.flashes && typeof o.flashes === "object" && ALLOWED_FLASHES.has(o.flashes[id]))
      ? o.flashes[id]
      : null;

    const beaconHtml = beacon
      ? '<span class="wow-beacon-' + beacon + '" aria-hidden="true"></span>'
      : "";
    const iconHtml = iconSvg
      ? '<span class="wow-ticker-ico" aria-hidden="true">' + iconSvg + "</span>"
      : "";
    const lblHtml = label ? '<span class="wow-ticker-lbl">' + label + "</span>" : "";
    const valCls = "wow-ticker-val" + (flash ? " tick-flash-" + flash : "");
    const valHtml = '<span class="' + valCls + '">' + value + "</span>";
    const metaHtml = meta ? '<span class="wow-ticker-meta">' + meta + "</span>" : "";
    const inner = beaconHtml + iconHtml + lblHtml + valHtml + metaHtml;

    const cls = "wow-ticker-item tone-" + tone;
    if (safeHref) {
      const tabAttr = o.duplicate ? ' tabindex="-1"' : "";
      return (
        '<a class="' + cls + '" href="' + escapeHtml(safeHref) +
        '" data-wow-route="' + escapeHtml(safeHref) +
        '" data-wow-item-id="' + escapeHtml(id) + '"' + tabAttr + ">" +
        inner +
        "</a>"
      );
    }
    return (
      '<span class="' + cls + '" data-wow-item-id="' + escapeHtml(id) + '">' +
      inner +
      "</span>"
    );
  }

  function renderTickerHtml(items, opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const edition = resolveEdition(o);
    const fw = { edition: edition, viewer: o.viewer === true };
    const list = applyEditionItemFilter(
      Array.isArray(items) ? items.filter(function (x) { return x && typeof x === "object"; }) : [],
      fw
    );
    const reduced = Boolean(o.reducedMotion || o.static === true || o.marquee === false);
    const useMarquee = !reduced && list.length > 0;
    const paused = Boolean(o.paused);
    const ariaLabel = escapeHtml(o.ariaLabel || "APEX institutional live telemetry ticker");
    const flashes = (o.flashes && typeof o.flashes === "object") ? o.flashes : null;

    const primaryHtml = list.map(function (item) {
      return renderItemHtml(item, { flashes: flashes, duplicate: false, firewall: fw });
    }).join("");

    const dupHtml = useMarquee
      ? '<div class="wow-ticker-group wow-ticker-dup" aria-hidden="true">' +
        list.map(function (item) {
          return renderItemHtml(item, { flashes: flashes, duplicate: true, firewall: fw });
        }).join("") +
        "</div>"
      : "";

    const barCls = "wow-ticker-bar" + (paused ? " is-paused" : "");
    const trackCls = "wow-ticker-track " + (useMarquee ? "is-marquee" : "is-static");

    const edAttr = edition ? ' data-wow-edition="' + escapeHtml(edition) + '"' : "";
    return (
      '<div class="' + barCls + '" role="region" aria-label="' + ariaLabel + '" data-wow-ticker="1"' + edAttr + '>' +
        '<div class="wow-ticker-viewport">' +
          '<div class="' + trackCls + '">' +
            '<div class="wow-ticker-group">' + primaryHtml + "</div>" +
            dupHtml +
          "</div>" +
        "</div>" +
      "</div>"
    );
  }

  /* ------------------------------------------------------------------ 5. Live Mounting, Diffing & Navigation */
  const INSTANCES = new WeakMap();

  function detectReducedMotion(opts) {
    if (opts && typeof opts.reducedMotion === "boolean") return opts.reducedMotion;
    try {
      const win = (opts && opts.windowObj) || (typeof window !== "undefined" ? window : null);
      if (win && typeof win.matchMedia === "function") {
        const mq = win.matchMedia("(prefers-reduced-motion: reduce)");
        return Boolean(mq && mq.matches);
      }
    } catch (_err) {
      /* ignore unavailable matchMedia */
    }
    return false;
  }

  function computeFlashes(prevMap, nextItems) {
    const flashes = {};
    if (!prevMap || prevMap.size === 0) return flashes;
    for (let i = 0; i < nextItems.length; i++) {
      const item = nextItems[i];
      if (!item || typeof item !== "object") continue;
      const id = sanitizeId(item.id, "item");
      const prev = prevMap.get(id);
      if (!prev) continue;
      const curNum = toFinite(item.numericValue);
      const prevNum = prev.numericValue;
      if (curNum !== null && prevNum !== null && curNum !== prevNum) {
        flashes[id] = curNum > prevNum ? "up" : "down";
      } else if (curNum === null && String(item.value || "") !== prev.value) {
        flashes[id] = item.tone === "down" || item.tone === "halt" ? "down" : "up";
      }
    }
    return flashes;
  }

  function snapshotItems(items) {
    const map = new Map();
    for (let i = 0; i < items.length; i++) {
      const item = items[i];
      if (!item || typeof item !== "object") continue;
      const id = sanitizeId(item.id, "item");
      map.set(id, {
        numericValue: toFinite(item.numericValue),
        value: String(item.value || ""),
      });
    }
    return map;
  }

  function findRouteNode(target, boundary) {
    if (!target) return null;
    if (typeof target.closest === "function") {
      try {
        const found = target.closest("[data-wow-route], a.wow-ticker-item");
        if (found) return found;
      } catch (_err) {
        /* fallback walk below */
      }
    }
    let node = target;
    while (node && node !== boundary) {
      if (typeof node.getAttribute === "function") {
        if (node.getAttribute("data-wow-route") !== null || node.getAttribute("href") !== null) {
          return node;
        }
      }
      node = node.parentNode || null;
    }
    return null;
  }

  function applyPauseState(container, paused) {
    if (!container || typeof container.querySelector !== "function") return;
    const bar = container.querySelector(".wow-ticker-bar");
    if (!bar || !bar.classList) return;
    if (paused) bar.classList.add("is-paused");
    else bar.classList.remove("is-paused");
  }

  function mountTicker(container, pageData, opts) {
    if (!container || typeof container !== "object") return null;
    const initialOpts = (opts && typeof opts === "object") ? opts : {};

    let state = INSTANCES.get(container);
    if (!state) {
      state = {
        prevMap: new Map(),
        items: [],
        flashes: {},
        paused: false,
        destroyed: false,
        opts: initialOpts,
        listenersAttached: false,
        handleEnter: null,
        handleLeave: null,
        handleClick: null,
      };
      INSTANCES.set(container, state);
    } else {
      state.opts = Object.assign({}, state.opts, initialOpts);
      state.destroyed = false;
    }

    function render(nextData, nextOpts) {
      if (state.destroyed) return state.items;
      const mergedOpts = Object.assign({}, state.opts, (nextOpts && typeof nextOpts === "object") ? nextOpts : {});
      state.opts = mergedOpts;

      const items = applyEditionItemFilter(
        Array.isArray(nextData) ? nextData : buildTickerItems(nextData, mergedOpts),
        mergedOpts
      );
      const flashes = computeFlashes(state.prevMap, items);
      const reduced = detectReducedMotion(mergedOpts);
      const html = renderTickerHtml(items, {
        marquee: mergedOpts.marquee,
        static: mergedOpts.static,
        edition: mergedOpts.edition,
        viewer: mergedOpts.viewer,
        reducedMotion: reduced,
        paused: state.paused,
        ariaLabel: mergedOpts.ariaLabel,
        flashes: flashes,
      });

      container.innerHTML = html;

      /* Set dynamic marquee duration via CSS custom property (avoids inline style attribute in HTML) */
      if (typeof container.querySelector === "function") {
        const track = container.querySelector(".wow-ticker-track");
        if (track && track.style && typeof track.style.setProperty === "function") {
          const durRaw = toFinite(mergedOpts.durationSec);
          const dur = durRaw !== null
            ? Math.max(10, Math.min(180, Math.round(durRaw)))
            : Math.max(18, Math.min(72, Math.max(1, items.length) * 5));
          track.style.setProperty("--wow-ticker-dur", dur + "s");
        }
      }

      state.prevMap = snapshotItems(items);
      state.items = items;
      state.flashes = flashes;
      return items;
    }

    if (!state.listenersAttached && typeof container.addEventListener === "function") {
      state.handleEnter = function () {
        state.paused = true;
        applyPauseState(container, true);
      };
      state.handleLeave = function () {
        state.paused = false;
        applyPauseState(container, false);
      };
      state.handleClick = function (evt) {
        if (!evt) return;
        const node = findRouteNode(evt.target, container);
        if (!node || typeof node.getAttribute !== "function") return;
        const rawRoute = node.getAttribute("data-wow-route") || node.getAttribute("href");
        if (!rawRoute) return;
        const safe = firewallRoute(rawRoute, state.opts);
        if (typeof evt.preventDefault === "function") {
          evt.preventDefault();
        }
        if (!safe) return;

        const loc = (state.opts && state.opts.locationObj) ||
          (typeof window !== "undefined" && window.location) ||
          (typeof location !== "undefined" ? location : null);
        if (loc && typeof loc === "object") {
          try {
            loc.hash = safe;
          } catch (_err) {
            /* ignore read-only location in test harness */
          }
        }
        const navCallback = state.opts ? state.opts.onNavigate : null;
        if (typeof navCallback === "function") {
          navCallback(safe, node.getAttribute("data-wow-item-id") || "");
        }
      };

      container.addEventListener("mouseenter", state.handleEnter);
      container.addEventListener("mouseleave", state.handleLeave);
      container.addEventListener("focusin", state.handleEnter);
      container.addEventListener("focusout", state.handleLeave);
      container.addEventListener("click", state.handleClick);
      state.listenersAttached = true;
    }

    render(pageData, initialOpts);

    return {
      update: function (nextData, nextOpts) {
        return render(nextData, nextOpts);
      },
      setPaused: function (flag) {
        state.paused = Boolean(flag);
        applyPauseState(container, state.paused);
      },
      isPaused: function () {
        return Boolean(state.paused);
      },
      getItems: function () {
        return state.items.slice();
      },
      getFlashes: function () {
        return Object.assign({}, state.flashes);
      },
      destroy: function () {
        state.destroyed = true;
        if (state.listenersAttached && typeof container.removeEventListener === "function") {
          container.removeEventListener("mouseenter", state.handleEnter);
          container.removeEventListener("mouseleave", state.handleLeave);
          container.removeEventListener("focusin", state.handleEnter);
          container.removeEventListener("focusout", state.handleLeave);
          container.removeEventListener("click", state.handleClick);
        }
        state.listenersAttached = false;
        INSTANCES.delete(container);
        container.innerHTML = "";
      },
    };
  }

  const ApexTicker = Object.freeze({
    version: "1.1.0",
    ICONS: ICONS,
    ALLOWED_ROUTES: ALLOWED_ROUTES,
    ALLOWED_SECTIONS: ALLOWED_SECTIONS,
    OWNER_ONLY_ROUTES: OWNER_ONLY_ROUTES,
    TERMINAL_ROUTE_ROOTS: TERMINAL_ROUTE_ROOTS,
    escapeHtml: escapeHtml,
    sanitizeRoute: sanitizeRoute,
    resolveEdition: resolveEdition,
    firewallRoute: firewallRoute,
    buildTickerItems: buildTickerItems,
    renderTickerHtml: renderTickerHtml,
    mountTicker: mountTicker,
  });

  if (typeof window !== "undefined" && window) {
    window.ApexTicker = ApexTicker;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexTicker = ApexTicker;
  }
  if (root && typeof root === "object") {
    root.ApexTicker = ApexTicker;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexTicker;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
