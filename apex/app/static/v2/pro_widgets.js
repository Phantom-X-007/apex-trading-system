/* APEX Terminal — Institutional Commercial Pro Widgets (window.ApexWidgets).
   Pure zero-dependency vanilla JS, 100% CSP 'self' compliant:
   ZERO external URLs/CDNs/imports, ZERO network calls, ZERO inline scripts or inline handlers,
   ZERO live order paths. Runs identically in browser DOM and headless Node VM.
   Matches APEX Terminal exact design tokens (--bg #060706, --card #0d0f0d, --acid #d6fb3e,
   --down #ff8a94, --warn #ffcf70, --info #9cc3ff, Inter / Archivo / JetBrains Mono). */
(function (root) {
  "use strict";

  const TOKENS = {
    bg: "#060706",
    card: "#0d0f0d",
    raise: "#111410",
    hover: "#151915",
    line: "#1f241d",
    line2: "#151915",
    edge: "#272d24",
    text: "#e4e9dc",
    text2: "#c9d1c0",
    soft: "#a3ad9b",
    muted: "#8d9686",
    acid: "#d6fb3e",
    down: "#ff8a94",
    warn: "#ffcf70",
    info: "#9cc3ff",
    danger: "#ff4f5e",
    halt: "#c08cff",
    fontSans: '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    fontNum: '"Archivo", "Bahnschrift", "DIN Alternate", "Inter", system-ui, sans-serif',
    fontMono: '"JetBrains Mono", "Cascadia Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
  };

  const SERIES_PALETTE = [
    TOKENS.acid,
    TOKENS.info,
    TOKENS.warn,
    TOKENS.down,
  ];

  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const HEX_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;
  const SAFE_HASH_ROUTE_RE = /^#\/[a-z0-9/_-]{0,120}$/i;
  const CANVAS_CTRLS = new WeakMap();

  const DEFAULT_THEMES = [
    {
      id: "obsidian-acid",
      label: "Obsidian Acid",
      description: "APEX native obsidian surface with high-contrast acid lime telemetry.",
      css_vars: { "--bg": "#060706", "--card": "#0d0f0d", "--acid": "#d6fb3e" },
    },
    {
      id: "bloomberg-amber",
      label: "Bloomberg Amber",
      description: "Classic institutional terminal black with amber execution highlights.",
      css_vars: { "--bg": "#070708", "--card": "#101114", "--acid": "#ff9f1c" },
    },
    {
      id: "institutional-slate",
      label: "Institutional Slate",
      description: "Private-bank deep slate canvas with restrained gold and steel accents.",
      css_vars: { "--bg": "#0b1017", "--card": "#121923", "--acid": "#d4af37" },
    },
    {
      id: "midnight-cyan",
      label: "Midnight Cyan",
      description: "Quantitative desk midnight indigo palette with crisp cyan signals.",
      css_vars: { "--bg": "#050912", "--card": "#0b1220", "--acid": "#22d3ee" },
    },
  ];

  const DEFAULT_WORKSPACES = [
    {
      id: "executive",
      label: "Executive Brief",
      short_label: "Executive",
      summary: "5-second health check, NAV, P&L, what needs attention, and LP tear sheet.",
      default_route: "#/home/overview",
      force_read_only: false,
    },
    {
      id: "pro_trader",
      label: "Pro Multi-Chart Trader",
      short_label: "Pro Trader",
      summary: "TradingView multi-symbol split chart grid, L2 depth ladder, watchlist, and live fills.",
      default_route: "#/terminal",
      force_read_only: false,
    },
    {
      id: "mm_arb_desk",
      label: "Intafaced MM & Cross-Venue Arb Desk",
      short_label: "MM & Arb",
      summary: "House quotes, inventory skew, cross-venue annualised spreads, smart router, and simulators.",
      default_route: "#/treasury/desk",
      force_read_only: false,
    },
    {
      id: "risk_officer",
      label: "Risk & Governance Officer",
      short_label: "Risk",
      summary: "Drawdown/margin gauges, liquidation & ADL watch, 24 OMS safety switches, and kill-path ack.",
      default_route: "#/risk",
      force_read_only: false,
    },
    {
      id: "family_office_lp",
      label: "Family Office / LP Investor",
      short_label: "LP",
      summary: "Read-only verified ledger track record, Bloomberg PORT metrics, monthly heatmap, and tear sheet.",
      default_route: "#/treasury/licensing",
      force_read_only: true,
    },
  ];

  const PORT_METRIC_DEFS = [
    {
      key: "cagr",
      label: "CAGR",
      kind: "pct_signed",
      tone: "pos_good",
      tip: "Compound Annual Growth Rate: annualised pace of capital growth assuming gains compound.",
    },
    {
      key: "sharpe",
      label: "Sharpe",
      kind: "ratio",
      tone: "pos_good",
      tip: "Sharpe Ratio: excess return earned per unit of total volatility — higher means steadier returns.",
    },
    {
      key: "sortino",
      label: "Sortino",
      kind: "ratio",
      tone: "pos_good",
      tip: "Sortino Ratio: return per unit of downside volatility only, without penalising upside rallies.",
    },
    {
      key: "calmar",
      label: "Calmar",
      kind: "ratio",
      tone: "pos_good",
      tip: "Calmar Ratio: compound annual return divided by worst peak-to-trough drawdown.",
    },
    {
      key: "max_dd",
      label: "Max DD",
      kind: "pct_dd",
      tone: "dd",
      tip: "Maximum Drawdown: largest peak-to-trough percentage drop recorded in the period.",
    },
    {
      key: "var_95",
      label: "VaR 95%",
      kind: "pct_signed",
      tone: "tail",
      tip: "Value at Risk (95%): daily loss threshold exceeded only on the worst 5% of trading days.",
    },
    {
      key: "cvar_95",
      label: "CVaR 95%",
      kind: "pct_signed",
      tone: "tail",
      tip: "Conditional VaR (95%): average daily loss when those worst 5% tail days actually occur.",
    },
    {
      key: "profit_factor",
      label: "Profit Factor",
      kind: "mult",
      tone: "gt1_good",
      tip: "Profit Factor: total gross gains divided by total gross losses — above 1.0x is profitable.",
    },
    {
      key: "win_rate",
      label: "Win Rate",
      kind: "pct_unsigned",
      tone: "win",
      tip: "Win Rate: percentage of trading periods that finished with a positive return.",
    },
    {
      key: "benchmark_beta",
      aliases: ["beta"],
      label: "Beta",
      kind: "ratio",
      tone: "beta",
      tip: "Market Beta: sensitivity to benchmark swings — near 0.00 indicates a market-neutral book.",
    },
  ];

  /* ---- Pure escaping, validation, and formatting helpers ---- */
  function escapeHtml(val) {
    return String(val === null || val === undefined ? "" : val).replace(/[&<>"']/g, function (ch) {
      if (ch === "&") return "&amp;";
      if (ch === "<") return "&lt;";
      if (ch === ">") return "&gt;";
      if (ch === '"') return "&quot;";
      return "&#39;";
    });
  }

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function toFiniteNum(v) {
    if (v === null || v === undefined || typeof v === "boolean" || v === "") return null;
    const n = Number(v);
    return Number.isFinite(n) ? (n === 0 ? 0 : n) : null;
  }

  function sanitizeHex(val, fallback) {
    if (typeof val === "string" && HEX_RE.test(val.trim())) {
      return val.trim().toLowerCase();
    }
    return fallback;
  }

  function sanitizeRoute(val) {
    if (typeof val === "string") {
      const s = val.trim();
      if (SAFE_HASH_ROUTE_RE.test(s)) return s;
    }
    return "#/home/overview";
  }

  function fmtSignedPct(v, decimals) {
    const n = toFiniteNum(v);
    if (n === null) return "–";
    const d = typeof decimals === "number" ? decimals : 2;
    const p = n * 100;
    const sign = p > 0 ? "+" : (p < 0 ? "−" : "");
    return sign + Math.abs(p).toFixed(d) + "%";
  }

  function fmtUnsignedPct(v, decimals) {
    const n = toFiniteNum(v);
    if (n === null) return "–";
    const d = typeof decimals === "number" ? decimals : 1;
    return (n * 100).toFixed(d) + "%";
  }

  function fmtRatio(v, suffix) {
    const n = toFiniteNum(v);
    if (n === null) return "–";
    const sign = n < 0 ? "−" : "";
    return sign + Math.abs(n).toFixed(2) + (suffix || "");
  }

  function fmtAxisPct(pctVal) {
    if (!isFiniteNum(pctVal)) return "0.0%";
    const sign = pctVal > 0 ? "+" : (pctVal < 0 ? "-" : "");
    const abs = Math.abs(pctVal);
    const d = abs >= 100 ? 0 : 1;
    return sign + abs.toFixed(d) + "%";
  }

  function fmtShortDate(tsMs, idx) {
    if (isFiniteNum(tsMs) && tsMs > 1e11) {
      const d = new Date(tsMs);
      if (Number.isFinite(d.getTime())) {
        const mon = MONTHS[d.getUTCMonth()] || "";
        const day = d.getUTCDate();
        return mon + " " + day;
      }
    }
    return "#" + String(idx + 1);
  }

  /* ---- 1. Monthly Return Heatmap (Bloomberg PORT style) ---- */
  function readMonthVal(monthsObj, monthNum) {
    if (!monthsObj || typeof monthsObj !== "object") return null;
    if (Array.isArray(monthsObj)) {
      return toFiniteNum(monthsObj[monthNum - 1]);
    }
    const keys = [
      monthNum,
      String(monthNum),
      monthNum < 10 ? "0" + monthNum : String(monthNum),
      MONTHS[monthNum - 1],
      MONTHS[monthNum - 1].toLowerCase(),
    ];
    for (let i = 0; i < keys.length; i++) {
      const k = keys[i];
      if (Object.prototype.hasOwnProperty.call(monthsObj, k)) {
        return toFiniteNum(monthsObj[k]);
      }
    }
    return null;
  }

  function heatCellSpec(val) {
    if (val === null) {
      return {
        cls: "pw-hm-empty",
        style: "background:var(--raise,#111410);color:var(--muted,#8d9686)",
      };
    }
    if (val >= 0.05) {
      return {
        cls: "pw-hm-pos-hi",
        style: "background:rgba(214,251,62,0.24);color:var(--acid,#d6fb3e);font-weight:700",
      };
    }
    if (val >= 0.015) {
      return {
        cls: "pw-hm-pos-md",
        style: "background:rgba(214,251,62,0.14);color:var(--acid,#d6fb3e);font-weight:600",
      };
    }
    if (val > 0) {
      return {
        cls: "pw-hm-pos-lo",
        style: "background:rgba(214,251,62,0.07);color:var(--text,#e4e9dc)",
      };
    }
    if (val <= -0.05) {
      return {
        cls: "pw-hm-neg-hi",
        style: "background:rgba(255,138,148,0.28);color:var(--down,#ff8a94);font-weight:700",
      };
    }
    if (val <= -0.015) {
      return {
        cls: "pw-hm-neg-md",
        style: "background:rgba(255,138,148,0.17);color:var(--down,#ff8a94);font-weight:600",
      };
    }
    if (val < 0) {
      return {
        cls: "pw-hm-neg-lo",
        style: "background:rgba(255,138,148,0.09);color:var(--down,#ff8a94)",
      };
    }
    return {
      cls: "pw-hm-flat",
      style: "background:var(--raise,#111410);color:var(--soft,#a3ad9b)",
    };
  }

  function renderMonthlyHeatmap(matrix, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    if (fosEdition(o) === "terminal") return fosHiddenWidget("monthly-heatmap");
    const caption = escapeHtml(o.caption || "Monthly Return Heatmap (Compounded Calendar Returns & YTD)");
    const rows = Array.isArray(matrix)
      ? matrix.filter(function (r) { return r && typeof r === "object"; })
      : [];

    if (!rows.length) {
      return (
        '<div class="pw-heatmap-empty muted small" role="status" aria-label="' + caption + '">' +
        "No monthly return history available yet." +
        "</div>"
      );
    }

    const headCells = ['<th scope="col" class="pw-hm-yr-h">Year</th>'];
    for (let m = 0; m < MONTHS.length; m++) {
      headCells.push('<th scope="col" class="n">' + MONTHS[m] + "</th>");
    }
    headCells.push('<th scope="col" class="n pw-hm-ytd-h">YTD</th>');

    const bodyRows = [];
    for (let i = 0; i < rows.length; i++) {
      const row = rows[i];
      const rawYr = row.year !== undefined && row.year !== null ? String(row.year) : "—";
      const yrLabel = escapeHtml(rawYr);
      const cells = ['<th scope="row" class="pw-hm-yr num">' + yrLabel + "</th>"];

      for (let m = 1; m <= 12; m++) {
        const v = readMonthVal(row.months, m);
        const txt = fmtSignedPct(v, 2);
        const spec = heatCellSpec(v);
        const aria = MONTHS[m - 1] + " " + rawYr + ": " + (v === null ? "no data" : txt);
        cells.push(
          '<td class="n num pw-hm-cell ' + spec.cls + '"' +
          ' tabindex="0"' +
          ' title="' + escapeHtml(aria) + '"' +
          ' aria-label="' + escapeHtml(aria) + '"' +
          ' style="font-variant-numeric:tabular-nums;' + spec.style + '">' +
          escapeHtml(txt) +
          "</td>"
        );
      }

      const ytd = toFiniteNum(row.ytd);
      const ytdTxt = fmtSignedPct(ytd, 2);
      const ytdSpec = heatCellSpec(ytd);
      const ytdAria = "YTD " + rawYr + ": " + (ytd === null ? "no data" : ytdTxt);
      cells.push(
        '<td class="n num pw-hm-cell pw-hm-ytd ' + ytdSpec.cls + '"' +
        ' tabindex="0"' +
        ' title="' + escapeHtml(ytdAria) + '"' +
        ' aria-label="' + escapeHtml(ytdAria) + '"' +
        ' style="font-variant-numeric:tabular-nums;border-left:1px solid var(--edge,#272d24);' + ytdSpec.style + '">' +
        escapeHtml(ytdTxt) +
        "</td>"
      );

      bodyRows.push("<tr>" + cells.join("") + "</tr>");
    }

    return (
      '<div class="pw-heatmap-wrap tw" role="region" aria-label="' + caption + '" tabindex="0">' +
      '<table class="pw-heatmap num" style="font-variant-numeric:tabular-nums;border-collapse:collapse;width:100%;background:var(--card,#0d0f0d)">' +
      '<caption class="sr">' + caption + "</caption>" +
      "<thead><tr>" + headCells.join("") + "</tr></thead>" +
      "<tbody>" + bodyRows.join("") + "</tbody>" +
      "</table>" +
      "</div>"
    );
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
    return '<span class="fos-pill' + fosToneCls(tone) + '">' + escapeHtml(label) + "</span>";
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
      '<div class="fos-kpi' + t + '"' + (key ? ' data-fos-kpi="' + escapeHtml(key) + '"' : "") + ">" +
      '<span class="fos-k">' + escapeHtml(label) + "</span>" +
      '<span class="fos-num fos-num-md fos-kpi-v">' + escapeHtml(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + escapeHtml(sub) + "</span>" : "") +
      "</div>"
    );
  }

  function fosStrip(id, title, pillsHtml, kpisHtml, noteText) {
    return (
      '<section class="fos-console fos-strip" data-fos-strip="' + escapeHtml(id) + '" aria-label="' + escapeHtml(title) + '">' +
      '<div class="fos-head"><h2 class="fos-title"><span class="fos-idx">3-SEC</span> ' + escapeHtml(title) + "</h2>" +
      pillsHtml + "</div>" +
      '<div class="fos-kpis fos-kpi-grid">' + kpisHtml + "</div>" +
      (noteText ? '<div class="fos-prov">' + escapeHtml(noteText) + "</div>" : "") +
      "</section>"
    );
  }

  function fosDrawer(id, title, countLabel, bodyHtml, isOpen) {
    return (
      '<details class="fos-deep-drawer" data-fos-drawer="' + escapeHtml(id) + '"' + (isOpen ? " open" : "") + ">" +
      '<summary class="fos-deep-summary">' + escapeHtml(title) +
      (countLabel ? ' <span class="fos-pill is-info" data-fos-drawer-count="1">' + escapeHtml(countLabel) + "</span>" : "") +
      "</summary>" +
      '<div class="fos-deep-body">' + bodyHtml + "</div></details>"
    );
  }

  /* The licensed APEX TERMINAL edition only serves these route roots; its workspace bar and widgets follow suit. */
  const TERMINAL_ROUTE_ROOTS = Object.freeze([
    "#/licensed",
    "#/terminal",
    "#/markets/moving",
    "#/markets/options",
    "#/markets/outcomes",
    "#/strategies/research",
    "#/system/guide",
  ]);

  function fosRouteAllowed(route, opts) {
    if (!fosFirewalled(opts)) return true;
    const r = sanitizeRoute(route);
    if (fosOwnerRoute(r)) return false;
    if (fosEdition(opts) !== "terminal") return true;
    for (let i = 0; i < TERMINAL_ROUTE_ROOTS.length; i++) {
      if (r === TERMINAL_ROUTE_ROOTS[i] || r.indexOf(TERMINAL_ROUTE_ROOTS[i] + "/") === 0) return true;
    }
    return false;
  }

  /* Edition-aware workspace filter: TERMINAL (and read-only viewers) never get owner or fund-book workspaces. */
  function filterWorkspacesForEdition(list, opts) {
    const items = Array.isArray(list) ? list : [];
    if (!fosFirewalled(opts)) return items;
    return items.filter(function (ws) {
      return ws && typeof ws === "object" && fosRouteAllowed(ws.default_route, opts);
    });
  }

  /* Fund-book widgets (PORT metrics, monthly return heatmap) render a hidden marker inside the licensed terminal. */
  function fosHiddenWidget(kind) {
    return '<div class="pw-fw-hidden" data-fos-firewall-hidden="' + escapeHtml(kind) + '" hidden></div>';
  }

  function fosFmtPrice(v) {
    const n = toFiniteNum(v);
    if (n === null) return "–";
    const abs = Math.abs(n);
    if (abs >= 1000) return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
    if (abs >= 1) return n.toFixed(2);
    return n.toPrecision(4);
  }

  /* Clean Frontier instrument header: symbol, last, 24h change, venue and efficiency in one 3-second strip. */
  function renderInstrumentHeader(spec, opts) {
    const sp = spec && typeof spec === "object" ? spec : {};
    const o = opts && typeof opts === "object" ? opts : {};
    const symbol = String(sp.symbol || sp.coin || "").trim().slice(0, 24);
    if (!symbol) {
      return (
        '<section class="fos-console fos-strip" data-fos-strip="instrument" aria-label="Instrument header">' +
        '<div class="fos-empty" data-fos-empty="instrument">No instrument selected yet. Pick a market and its live header appears here.</div>' +
        "</section>"
      );
    }
    const cls = fosClassify(Object.assign({}, sp, o));
    const name = String(sp.name || sp.label || "").trim().slice(0, 60);
    const venue = String(sp.venue || o.venue || "").trim().slice(0, 40);
    const last = toFiniteNum(sp.last !== undefined ? sp.last : (sp.price !== undefined ? sp.price : sp.mid));
    const chg = toFiniteNum(sp.change_pct !== undefined ? sp.change_pct : sp.chg_pct);
    const spread = toFiniteNum(sp.spread_bp);
    const vol = toFiniteNum(sp.volume_24h_usd !== undefined ? sp.volume_24h_usd : sp.vol_24h_usd);
    const chgTxt = chg === null ? "–" : (chg > 0 ? "+" : chg < 0 ? "−" : "") + Math.abs(chg).toFixed(2) + "%";
    const chgTone = cls.simulated || chg === null ? "muted" : chg > 0 ? "ok" : chg < 0 ? "warn" : "muted";
    const volTxt = vol === null
      ? "–"
      : Math.abs(vol) >= 1e9 ? "$" + (vol / 1e9).toFixed(2) + "B"
      : Math.abs(vol) >= 1e6 ? "$" + (vol / 1e6).toFixed(2) + "M"
      : "$" + Math.round(vol).toLocaleString("en-US");
    const kpis =
      fosKpi("Last", fosFmtPrice(last), cls.simulated ? "Offline sample - not a live quote" : (venue || "Venue not reported"), last === null ? "muted" : "ok", "last") +
      fosKpi("24h change", chgTxt, name || "Rolling 24h window", chgTone, "change") +
      fosKpi("Spread", spread === null ? "–" : spread.toFixed(2) + " bp", "Executable top-of-book cost", spread === null ? "muted" : "ok", "spread") +
      fosKpi("24h volume", volTxt, "Liquidity check before sizing", vol === null ? "muted" : "ok", "volume");
    const pills =
      fosStatePill(cls, last !== null) +
      (fosEdition(o) === "terminal" ? fosPill("LICENSED", "accent") : "") +
      (venue ? fosPill(venue, "info") : "");
    return fosStrip("instrument", symbol + " instrument", pills, kpis, "Read-only market data. Zero orders from this header.");
  }

  /* ---- 2. Institutional PORT Metrics Grid ---- */
  function readMetricValue(metricsObj, def) {
    if (!metricsObj || typeof metricsObj !== "object") return null;
    if (Object.prototype.hasOwnProperty.call(metricsObj, def.key)) {
      const v = toFiniteNum(metricsObj[def.key]);
      if (v !== null) return v;
    }
    if (Array.isArray(def.aliases)) {
      for (let i = 0; i < def.aliases.length; i++) {
        const ak = def.aliases[i];
        if (Object.prototype.hasOwnProperty.call(metricsObj, ak)) {
          const v = toFiniteNum(metricsObj[ak]);
          if (v !== null) return v;
        }
      }
    }
    return null;
  }

  function formatMetricDisplay(val, kind) {
    if (val === null) return "–";
    if (kind === "pct_signed") return fmtSignedPct(val, 2);
    if (kind === "pct_dd") {
      const mag = val > 0 ? -val : val;
      return fmtSignedPct(mag, 2);
    }
    if (kind === "pct_unsigned") return fmtUnsignedPct(val, 1);
    if (kind === "mult") return fmtRatio(val, "x");
    return fmtRatio(val, "");
  }

  function metricToneStyle(val, tone) {
    if (val === null) return { cls: "muted", color: "var(--muted,#8d9686)" };
    if (tone === "pos_good") {
      if (val > 0) return { cls: "up", color: "var(--acid,#d6fb3e)" };
      if (val < 0) return { cls: "down", color: "var(--down,#ff8a94)" };
      return { cls: "soft", color: "var(--text,#e4e9dc)" };
    }
    if (tone === "dd") {
      const mag = Math.abs(val);
      if (mag >= 0.15) return { cls: "down", color: "var(--down,#ff8a94)" };
      if (mag >= 0.05) return { cls: "warn-t", color: "var(--warn,#ffcf70)" };
      return { cls: "up", color: "var(--acid,#d6fb3e)" };
    }
    if (tone === "tail") {
      if (val <= -0.05) return { cls: "down", color: "var(--down,#ff8a94)" };
      if (val < 0) return { cls: "warn-t", color: "var(--warn,#ffcf70)" };
      return { cls: "up", color: "var(--acid,#d6fb3e)" };
    }
    if (tone === "gt1_good") {
      if (val >= 1.25) return { cls: "up", color: "var(--acid,#d6fb3e)" };
      if (val < 1.0) return { cls: "down", color: "var(--down,#ff8a94)" };
      return { cls: "warn-t", color: "var(--warn,#ffcf70)" };
    }
    if (tone === "win") {
      if (val >= 0.5) return { cls: "up", color: "var(--acid,#d6fb3e)" };
      return { cls: "warn-t", color: "var(--warn,#ffcf70)" };
    }
    if (tone === "beta") {
      if (Math.abs(val) <= 0.25) return { cls: "info-t", color: "var(--info,#9cc3ff)" };
      return { cls: "warn-t", color: "var(--warn,#ffcf70)" };
    }
    return { cls: "soft", color: "var(--text,#e4e9dc)" };
  }

  function renderPortMetricsGrid(metrics, opts) {
    const m = metrics && typeof metrics === "object" ? metrics : {};
    const o = opts && typeof opts === "object" ? opts : {};
    const tipOverrides = o.tooltips && typeof o.tooltips === "object" ? o.tooltips : {};
    if (fosEdition(o) === "terminal") return fosHiddenWidget("port-metrics");
    const regionLabel = escapeHtml(o.label || "Institutional PORT Portfolio Metrics");
    const days = toFiniteNum(o.days !== undefined ? o.days : m.days);
    const stateCls = fosClassify(Object.assign({}, m, o));
    let measured = 0;
    for (let k = 0; k < PORT_METRIC_DEFS.length; k++) {
      if (readMetricValue(m, PORT_METRIC_DEFS[k]) !== null) measured += 1;
    }
    const headKeys = ["cagr", "sharpe", "max_dd"];
    const headKpis = headKeys.map(function (hk) {
      let def = null;
      for (let k = 0; k < PORT_METRIC_DEFS.length; k++) {
        if (PORT_METRIC_DEFS[k].key === hk) def = PORT_METRIC_DEFS[k];
      }
      const hv = def ? readMetricValue(m, def) : null;
      const ht = def ? metricToneStyle(hv, def.tone) : { cls: "muted" };
      const tone = stateCls.simulated || hv === null ? "muted" : ht.cls === "up" ? "ok" : ht.cls === "down" ? "crit" : ht.cls === "warn-t" ? "warn" : "muted";
      return fosKpi(def ? def.label : hk, def ? formatMetricDisplay(hv, def.kind) : "–", hv === null ? "Not measured yet" : (stateCls.simulated ? "Simulated sample" : "Measured"), tone, "port-" + hk);
    }).join("") + fosKpi("Metrics measured", measured + " / " + PORT_METRIC_DEFS.length, days !== null && days > 0 ? Math.round(days) + " observations" : "Sample size not reported", measured > 0 ? "ok" : "muted", "port-measured");
    const stripHtml = fosStrip("port-metrics", "Portfolio metrics at a glance", fosStatePill(stateCls, measured > 0), headKpis, "Read-only analytics. Zero orders.");

    const cards = [];
    for (let i = 0; i < PORT_METRIC_DEFS.length; i++) {
      const def = PORT_METRIC_DEFS[i];
      const val = readMetricValue(m, def);
      const disp = formatMetricDisplay(val, def.kind);
      const tone = metricToneStyle(val, def.tone);
      const tipText = typeof tipOverrides[def.key] === "string" && tipOverrides[def.key].trim()
        ? tipOverrides[def.key].trim()
        : def.tip;
      const escLabel = escapeHtml(def.label);
      const escTip = escapeHtml(tipText);
      const aria = def.label + " " + (val === null ? "unavailable" : disp) + ". " + tipText;

      cards.push(
        '<article class="pw-port-kpi card"' +
        ' data-metric="' + escapeHtml(def.key) + '"' +
        ' data-tip="' + escTip + '"' +
        ' title="' + escTip + '"' +
        ' tabindex="0"' +
        ' aria-label="' + escapeHtml(aria) + '"' +
        ' style="background:var(--card,#0d0f0d);border:1px solid var(--line,#1f241d);border-radius:12px;padding:14px">' +
        '<div class="pw-port-lbl lbl">' +
        '<abbr title="' + escTip + '">' + escLabel + "</abbr>" +
        "</div>" +
        '<div class="pw-port-val num ' + tone.cls + '"' +
        ' style="font-family:var(--num);font-variant-numeric:tabular-nums;font-size:22px;font-weight:700;color:' + tone.color + '">' +
        escapeHtml(disp) +
        "</div>" +
        "</article>"
      );
    }

    const headerHtml = days !== null && days > 0
      ? '<div class="pw-port-meta small muted" style="font-variant-numeric:tabular-nums;margin-bottom:8px">Sample: ' +
        escapeHtml(Math.round(days)) + " observations</div>"
      : "";

    return (
      '<section class="pw-port-section" aria-label="' + regionLabel + '">' +
      stripHtml +
      headerHtml +
      '<div class="pw-port-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));gap:12px">' +
      cards.join("") +
      "</div>" +
      "</section>"
    );
  }

  /* ---- 3. Multi-Asset Normalized % Return Overlay Chart (HiDPI Canvas) ---- */
  function parseComparePoint(pt, fallbackIdx) {
    if (typeof pt === "number") {
      return isFiniteNum(pt) && pt > 0 ? { t: fallbackIdx, v: pt } : null;
    }
    if (Array.isArray(pt) && pt.length >= 2) {
      const t = toFiniteNum(pt[0]);
      /* Support [t, px] and OHLCV [t, o, h, l, c, ...] */
      const rawV = pt.length >= 5 ? pt[4] : pt[1];
      const v = toFiniteNum(rawV);
      if (v === null || v <= 0) return null;
      return { t: t !== null ? t : fallbackIdx, v: v };
    }
    if (pt && typeof pt === "object") {
      const tCand = pt.t !== undefined ? pt.t : (pt.ts !== undefined ? pt.ts : (pt.x !== undefined ? pt.x : fallbackIdx));
      const vCand = pt.close !== undefined
        ? pt.close
        : (pt.price !== undefined ? pt.price : (pt.c !== undefined ? pt.c : (pt.v !== undefined ? pt.v : (pt.value !== undefined ? pt.value : pt.y))));
      const t = toFiniteNum(tCand);
      const v = toFiniteNum(vCand);
      if (v === null || v <= 0) return null;
      return { t: t !== null ? t : fallbackIdx, v: v };
    }
    return null;
  }

  function normalizeCompareSeries(seriesMap, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const maxSymbols = Math.max(1, Math.min(4, Math.floor(toFiniteNum(o.maxSymbols) || 4)));
    const customColors = Array.isArray(o.colors) ? o.colors : [];
    const seriesList = [];

    if (seriesMap && typeof seriesMap === "object") {
      const rawKeys = Object.keys(seriesMap);
      for (let k = 0; k < rawKeys.length && seriesList.length < maxSymbols; k++) {
        const sym = String(rawKeys[k]).trim();
        const rawArr = seriesMap[rawKeys[k]];
        if (!sym || !Array.isArray(rawArr)) continue;

        const pts = [];
        for (let i = 0; i < rawArr.length; i++) {
          const parsed = parseComparePoint(rawArr[i], i);
          if (parsed) pts.push(parsed);
        }
        if (pts.length < 2) continue;

        const base = pts[0].v;
        const normPts = [];
        for (let i = 0; i < pts.length; i++) {
          const pct = ((pts[i].v / base) - 1.0) * 100.0;
          if (!Number.isFinite(pct)) continue;
          normPts.push({ t: pts[i].t, v: pts[i].v, pct: pct, idx: i });
        }
        if (normPts.length < 2) continue;

        const col = sanitizeHex(customColors[seriesList.length], SERIES_PALETTE[seriesList.length % SERIES_PALETTE.length]);
        seriesList.push({
          symbol: sym,
          color: col,
          base: base,
          lastPct: normPts[normPts.length - 1].pct,
          points: normPts,
        });
      }
    }

    let xMin = Infinity;
    let xMax = -Infinity;
    let yMin = 0;
    let yMax = 0;

    for (let s = 0; s < seriesList.length; s++) {
      const pts = seriesList[s].points;
      for (let i = 0; i < pts.length; i++) {
        if (pts[i].t < xMin) xMin = pts[i].t;
        if (pts[i].t > xMax) xMax = pts[i].t;
        if (pts[i].pct < yMin) yMin = pts[i].pct;
        if (pts[i].pct > yMax) yMax = pts[i].pct;
      }
    }

    if (!seriesList.length || !Number.isFinite(xMin) || !Number.isFinite(xMax)) {
      return { series: [], xMin: 0, xMax: 1, yMin: -5, yMax: 5 };
    }
    if (xMax <= xMin) xMax = xMin + 1;

    const span = yMax - yMin;
    const pad = span > 1e-6 ? span * 0.12 : 2.0;
    return {
      series: seriesList,
      xMin: xMin,
      xMax: xMax,
      yMin: yMin - pad,
      yMax: yMax + pad,
    };
  }

  function findNearestPoint(points, targetT) {
    let best = points[0];
    let bestDist = Math.abs(points[0].t - targetT);
    for (let i = 1; i < points.length; i++) {
      const d = Math.abs(points[i].t - targetT);
      if (d < bestDist) {
        bestDist = d;
        best = points[i];
      }
    }
    return best;
  }

  function drawMultiChartCompare(ctx, width, height, model, hoverX) {
    if (!ctx) return;
    const w = Math.max(240, Math.floor(width || 680));
    const h = Math.max(180, Math.floor(height || 300));
    const PAD_L = 14;
    const PAD_R = 64;
    const PAD_T = 34;
    const PAD_B = 26;
    const plotW = Math.max(80, w - PAD_L - PAD_R);
    const plotH = Math.max(60, h - PAD_T - PAD_B);

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = TOKENS.bg;
    ctx.fillRect(0, 0, w, h);

    if (!model || !model.series || !model.series.length) {
      ctx.save();
      ctx.fillStyle = TOKENS.muted;
      ctx.font = "500 13px " + TOKENS.fontSans;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("No multi-asset series available to compare", w / 2, h / 2);
      ctx.restore();
      return;
    }

    const xOf = function (t) {
      return PAD_L + ((t - model.xMin) / (model.xMax - model.xMin)) * plotW;
    };
    const yOf = function (pct) {
      return PAD_T + (1 - (pct - model.yMin) / (model.yMax - model.yMin)) * plotH;
    };

    /* Horizontal grid + right-hand % axis */
    const gridSteps = 4;
    ctx.save();
    ctx.font = "500 11px " + TOKENS.fontMono;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    for (let g = 0; g <= gridSteps; g++) {
      const val = model.yMin + ((model.yMax - model.yMin) * g) / gridSteps;
      const y = Math.round(yOf(val)) + 0.5;
      ctx.strokeStyle = TOKENS.line;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(PAD_L, y);
      ctx.lineTo(w - PAD_R, y);
      ctx.stroke();
      ctx.fillStyle = TOKENS.muted;
      ctx.fillText(fmtAxisPct(val), w - PAD_R + 6, y);
    }

    /* 0.0% normalized baseline */
    const yZero = Math.round(yOf(0)) + 0.5;
    if (yZero >= PAD_T && yZero <= PAD_T + plotH) {
      ctx.save();
      if (typeof ctx.setLineDash === "function") ctx.setLineDash([4, 4]);
      ctx.strokeStyle = TOKENS.edge;
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(PAD_L, yZero);
      ctx.lineTo(w - PAD_R, yZero);
      ctx.stroke();
      ctx.restore();
    }

    /* Right axis rule */
    ctx.strokeStyle = TOKENS.line;
    ctx.beginPath();
    ctx.moveTo(w - PAD_R + 0.5, PAD_T);
    ctx.lineTo(w - PAD_R + 0.5, h - PAD_B);
    ctx.stroke();

    /* Bottom X-axis labels from the first series */
    const refPts = model.series[0].points;
    const xTicks = Math.min(5, refPts.length);
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillStyle = TOKENS.muted;
    for (let i = 0; i < xTicks; i++) {
      const pIdx = xTicks === 1 ? 0 : Math.round((i * (refPts.length - 1)) / (xTicks - 1));
      const pt = refPts[pIdx];
      const tx = Math.max(PAD_L + 22, Math.min(w - PAD_R - 22, xOf(pt.t)));
      ctx.fillText(fmtShortDate(pt.t, pt.idx), tx, h - PAD_B + 6);
    }

    /* Normalized % return polylines + terminal markers */
    for (let s = 0; s < model.series.length; s++) {
      const ser = model.series[s];
      const pts = ser.points;
      ctx.save();
      ctx.strokeStyle = ser.color;
      ctx.lineWidth = 2;
      ctx.beginPath();
      for (let i = 0; i < pts.length; i++) {
        const x = xOf(pts[i].t);
        const y = yOf(pts[i].pct);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();

      const last = pts[pts.length - 1];
      const lx = xOf(last.t);
      const ly = yOf(last.pct);
      ctx.fillStyle = ser.color;
      ctx.beginPath();
      ctx.arc(lx, ly, 3.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }

    /* Resolve hovered cross-section (if cursor inside plot area) */
    const hasHover = isFiniteNum(hoverX) && hoverX >= PAD_L && hoverX <= w - PAD_R;
    let hoverItems = null;
    let hoverT = null;

    if (hasHover) {
      hoverT = model.xMin + ((hoverX - PAD_L) / plotW) * (model.xMax - model.xMin);
      hoverItems = [];

      ctx.save();
      if (typeof ctx.setLineDash === "function") ctx.setLineDash([3, 3]);
      ctx.strokeStyle = "rgba(228,233,220,0.38)";
      ctx.lineWidth = 1;
      const cx = Math.round(hoverX) + 0.5;
      ctx.beginPath();
      ctx.moveTo(cx, PAD_T);
      ctx.lineTo(cx, h - PAD_B);
      ctx.stroke();
      ctx.restore();

      for (let s = 0; s < model.series.length; s++) {
        const ser = model.series[s];
        const pt = findNearestPoint(ser.points, hoverT);
        hoverItems.push({ symbol: ser.symbol, color: ser.color, pct: pt.pct, t: pt.t, idx: pt.idx });
        const px = xOf(pt.t);
        const py = yOf(pt.pct);
        ctx.save();
        ctx.fillStyle = ser.color;
        ctx.strokeStyle = TOKENS.bg;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(px, py, 4.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.restore();
      }

      /* Floating crosshair readout box */
      const boxW = 148;
      const rowH = 16;
      const boxH = 22 + hoverItems.length * rowH;
      const bx = hoverX + 12 + boxW <= w - PAD_R ? hoverX + 12 : Math.max(PAD_L + 4, hoverX - 12 - boxW);
      const by = PAD_T + 6;
      ctx.save();
      ctx.fillStyle = TOKENS.card;
      ctx.strokeStyle = TOKENS.edge;
      ctx.lineWidth = 1;
      ctx.fillRect(bx, by, boxW, boxH);
      ctx.strokeRect(bx, by, boxW, boxH);

      ctx.font = "600 10.5px " + TOKENS.fontMono;
      ctx.fillStyle = TOKENS.muted;
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillText(fmtShortDate(hoverItems[0].t, hoverItems[0].idx), bx + 8, by + 5);

      for (let i = 0; i < hoverItems.length; i++) {
        const hi = hoverItems[i];
        const ry = by + 20 + i * rowH;
        ctx.fillStyle = hi.color;
        ctx.fillRect(bx + 8, ry + 3, 7, 7);
        ctx.fillStyle = TOKENS.text;
        ctx.textAlign = "left";
        ctx.fillText(hi.symbol, bx + 20, ry);
        ctx.fillStyle = hi.pct >= 0 ? TOKENS.acid : TOKENS.down;
        ctx.textAlign = "right";
        ctx.fillText(fmtAxisPct(hi.pct), bx + boxW - 8, ry);
      }
      ctx.restore();
    }

    /* Top interactive legend bar */
    ctx.save();
    ctx.font = "600 11.5px " + TOKENS.fontMono;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    let lxCursor = PAD_L + 4;
    const lyCenter = 16;
    for (let s = 0; s < model.series.length; s++) {
      const ser = model.series[s];
      const dispPct = hoverItems ? hoverItems[s].pct : ser.lastPct;
      const label = ser.symbol + " " + fmtAxisPct(dispPct);
      ctx.fillStyle = ser.color;
      ctx.fillRect(lxCursor, lyCenter - 4, 8, 8);
      lxCursor += 12;
      ctx.fillStyle = TOKENS.text;
      ctx.fillText(label, lxCursor, lyCenter);
      const measured = typeof ctx.measureText === "function" ? ctx.measureText(label).width : label.length * 7;
      lxCursor += measured + 16;
    }
    ctx.restore();
    ctx.restore();
  }

  function renderMultiChartCompare(canvas, seriesMap, opts) {
    if (!canvas || typeof canvas.getContext !== "function") return null;

    const prevCtrl = CANVAS_CTRLS.get(canvas);
    if (prevCtrl && typeof prevCtrl.destroy === "function") {
      prevCtrl.destroy();
    }

    let currentOpts = opts && typeof opts === "object" ? opts : {};
    let model = normalizeCompareSeries(seriesMap, currentOpts);
    let hoverX = toFiniteNum(currentOpts.hoverX);
    let destroyed = false;

    function resolveSize() {
      let w = toFiniteNum(currentOpts.width);
      let h = toFiniteNum(currentOpts.height);
      if ((w === null || h === null) && typeof canvas.getBoundingClientRect === "function") {
        const rect = canvas.getBoundingClientRect();
        if (rect) {
          if (w === null && isFiniteNum(rect.width) && rect.width > 0) w = rect.width;
          if (h === null && isFiniteNum(rect.height) && rect.height > 0) h = rect.height;
        }
      }
      if (w === null) w = isFiniteNum(canvas.width) && canvas.width > 0 ? canvas.width : 680;
      if (h === null) h = isFiniteNum(canvas.height) && canvas.height > 0 ? canvas.height : 300;
      return { width: Math.max(240, Math.floor(w)), height: Math.max(180, Math.floor(h)) };
    }

    function redraw() {
      if (destroyed) return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      const sz = resolveSize();
      const rawDpr = toFiniteNum(currentOpts.dpr) || (root && isFiniteNum(root.devicePixelRatio) ? root.devicePixelRatio : 1);
      const dpr = Math.max(1, Math.min(2, rawDpr));
      const pxW = Math.round(sz.width * dpr);
      const pxH = Math.round(sz.height * dpr);
      if (canvas.width !== pxW) canvas.width = pxW;
      if (canvas.height !== pxH) canvas.height = pxH;
      if (canvas.style && typeof canvas.style === "object") {
        canvas.style.width = sz.width + "px";
        canvas.style.height = sz.height + "px";
      }
      if (typeof ctx.setTransform === "function") {
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      }
      drawMultiChartCompare(ctx, sz.width, sz.height, model, hoverX);
    }

    function onMove(ev) {
      if (!ev || destroyed) return;
      let left = 0;
      if (typeof canvas.getBoundingClientRect === "function") {
        const rect = canvas.getBoundingClientRect();
        if (rect && isFiniteNum(rect.left)) left = rect.left;
      }
      if (isFiniteNum(ev.clientX)) {
        hoverX = ev.clientX - left;
        redraw();
      }
    }

    function onLeave() {
      if (destroyed) return;
      hoverX = null;
      redraw();
    }

    if (typeof canvas.addEventListener === "function") {
      canvas.addEventListener("pointermove", onMove);
      canvas.addEventListener("mousemove", onMove);
      canvas.addEventListener("pointerleave", onLeave);
      canvas.addEventListener("mouseleave", onLeave);
    }

    redraw();

    const ctrl = {
      update: function (nextSeriesMap, nextOpts) {
        if (nextOpts && typeof nextOpts === "object") {
          currentOpts = Object.assign({}, currentOpts, nextOpts);
        }
        model = normalizeCompareSeries(nextSeriesMap, currentOpts);
        redraw();
        return model;
      },
      setHover: function (xPx) {
        hoverX = toFiniteNum(xPx);
        redraw();
      },
      redraw: redraw,
      getState: function () {
        return {
          model: model,
          hoverX: hoverX,
          symbols: model.series.map(function (s) { return s.symbol; }),
        };
      },
      destroy: function () {
        destroyed = true;
        if (typeof canvas.removeEventListener === "function") {
          canvas.removeEventListener("pointermove", onMove);
          canvas.removeEventListener("mousemove", onMove);
          canvas.removeEventListener("pointerleave", onLeave);
          canvas.removeEventListener("mouseleave", onLeave);
        }
        CANVAS_CTRLS.delete(canvas);
      },
    };

    CANVAS_CTRLS.set(canvas, ctrl);
    return ctrl;
  }

  /* ---- 4. Accessible White-Label Theme Picker ---- */
  function normalizePresetList(presets, fallbackList) {
    if (Array.isArray(presets) && presets.length) {
      return presets.filter(function (p) { return p && typeof p === "object"; });
    }
    if (presets && typeof presets === "object") {
      const vals = Object.keys(presets).map(function (k) {
        const item = presets[k];
        if (!item || typeof item !== "object") return null;
        return Object.assign({ id: k }, item);
      }).filter(Boolean);
      if (vals.length) return vals;
    }
    return fallbackList.slice();
  }

  function renderThemePicker(presets, activeId, opts) {
    const list = normalizePresetList(presets, DEFAULT_THEMES);
    const o = opts && typeof opts === "object" ? opts : {};
    const groupLabel = escapeHtml(o.ariaLabel || "White-label theme preset");
    const activeNorm = String(activeId || (list[0] && list[0].id) || "obsidian-acid").trim().toLowerCase();

    const pills = [];
    for (let i = 0; i < list.length; i++) {
      const p = list[i];
      const pid = String(p.id || "").trim();
      if (!pid) continue;
      const isActive = pid.toLowerCase() === activeNorm;
      const rawLabel = String(p.label || pid);
      const rawDesc = String(p.description || rawLabel);
      const label = escapeHtml(rawLabel);
      const desc = escapeHtml(rawDesc);
      const vars = p.css_vars && typeof p.css_vars === "object" ? p.css_vars : {};
      const bgHex = sanitizeHex(vars["--bg"], TOKENS.bg);
      const accentHex = sanitizeHex(vars["--acid"] || vars["--accent"], TOKENS.acid);
      const activeStyle = isActive
        ? "border-color:var(--acid,#d6fb3e);background:var(--hover,#151915);color:var(--text,#e4e9dc)"
        : "border-color:var(--edge,#272d24);background:var(--raise,#111410);color:var(--soft,#a3ad9b)";

      pills.push(
        '<button type="button" role="radio"' +
        ' class="pw-theme-pill' + (isActive ? " on" : "") + '"' +
        ' data-theme-id="' + escapeHtml(pid) + '"' +
        ' aria-checked="' + (isActive ? "true" : "false") + '"' +
        ' aria-pressed="' + (isActive ? "true" : "false") + '"' +
        ' title="' + desc + '"' +
        ' style="display:inline-flex;align-items:center;gap:8px;min-height:36px;padding:0 12px;border-radius:999px;border:1px solid;' + activeStyle + '">' +
        '<span class="pw-swatch" aria-hidden="true"' +
        ' style="display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;border-radius:50%;background:' + bgHex + ";border:2px solid " + accentHex + '"></span>' +
        '<span class="pw-theme-lbl">' + label + "</span>" +
        "</button>"
      );
    }

    return (
      '<div class="pw-theme-picker" role="radiogroup" aria-label="' + groupLabel + '"' +
      ' style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">' +
      pills.join("") +
      "</div>"
    );
  }

  /* ---- 5. Role-Friendly Workspace Switcher Bar ---- */
  function renderWorkspaceBar(presets, activeId, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const fullList = normalizePresetList(presets, DEFAULT_WORKSPACES);
    const list = filterWorkspacesForEdition(fullList, o);
    const navLabel = escapeHtml(o.ariaLabel || "Institutional workspace modes");
    const edAttr = fosEdition(o) ? ' data-fos-edition="' + escapeHtml(fosEdition(o)) + '"' : "";
    let activeNorm = String(activeId || (list[0] && list[0].id) || "executive").trim().toLowerCase();
    if (fosFirewalled(o) && list.length && !list.some(function (w) { return String(w.id || "").trim().toLowerCase() === activeNorm; })) {
      activeNorm = String(list[0].id || "").trim().toLowerCase();
    }

    const tabs = [];
    let activeSummary = "";
    let activeTitle = "";

    for (let i = 0; i < list.length; i++) {
      const ws = list[i];
      const wid = String(ws.id || "").trim();
      if (!wid) continue;
      const isActive = wid.toLowerCase() === activeNorm;
      const rawShort = String(ws.short_label || ws.label || wid);
      const rawFull = String(ws.label || rawShort);
      const rawSummary = String(ws.summary || rawFull);
      const shortLbl = escapeHtml(rawShort);
      const fullLbl = escapeHtml(rawFull);
      const summary = escapeHtml(rawSummary);
      const route = sanitizeRoute(ws.default_route);
      const roBadge = ws.force_read_only
        ? '<span class="pw-ws-ro" style="font-size:10px;letter-spacing:.05em;text-transform:uppercase;padding:1px 5px;border-radius:4px;background:var(--info-bg,#0f1a2a);color:var(--info,#9cc3ff)">Read-Only</span>'
        : "";

      if (isActive) {
        activeTitle = fullLbl;
        activeSummary = summary;
      }

      const activeStyle = isActive
        ? "background:var(--acid,#d6fb3e);color:var(--bg,#060706);border-color:var(--acid,#d6fb3e);font-weight:700"
        : "background:var(--raise,#111410);color:var(--soft,#a3ad9b);border-color:var(--edge,#272d24);font-weight:600";

      tabs.push(
        '<button type="button" role="tab"' +
        ' class="pw-ws-pill' + (isActive ? " on" : "") + '"' +
        ' data-workspace-id="' + escapeHtml(wid) + '"' +
        ' data-route="' + escapeHtml(route) + '"' +
        ' aria-selected="' + (isActive ? "true" : "false") + '"' +
        ' aria-pressed="' + (isActive ? "true" : "false") + '"' +
        ' title="' + fullLbl + " — " + summary + '"' +
        ' style="display:inline-flex;align-items:center;gap:6px;min-height:36px;padding:0 13px;border-radius:999px;border:1px solid;' + activeStyle + '">' +
        "<span>" + shortLbl + "</span>" +
        roBadge +
        "</button>"
      );
    }

    const descHtml = activeSummary
      ? '<div class="pw-ws-desc small muted" style="margin-top:6px"><b>' + activeTitle + "</b> · " + activeSummary + "</div>"
      : "";

    return (
      '<nav class="pw-ws-bar" aria-label="' + navLabel + '"' + edAttr + ">" +
      '<div class="pw-ws-pills" role="tablist" style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">' +
      tabs.join("") +
      "</div>" +
      descHtml +
      "</nav>"
    );
  }

  /* ---- Optional CSP-safe delegated event binders (no inline handlers) ---- */
  function bindThemePicker(container, onSelect) {
    if (!container || typeof container.addEventListener !== "function" || typeof onSelect !== "function") {
      return function () {};
    }
    const handler = function (ev) {
      const btn = ev.target && typeof ev.target.closest === "function" ? ev.target.closest("[data-theme-id]") : null;
      if (!btn || !container.contains(btn)) return;
      const tid = btn.getAttribute("data-theme-id");
      if (tid) onSelect(tid, btn);
    };
    container.addEventListener("click", handler);
    return function () { container.removeEventListener("click", handler); };
  }

  function bindWorkspaceBar(container, onSelect) {
    if (!container || typeof container.addEventListener !== "function" || typeof onSelect !== "function") {
      return function () {};
    }
    const handler = function (ev) {
      const btn = ev.target && typeof ev.target.closest === "function" ? ev.target.closest("[data-workspace-id]") : null;
      if (!btn || !container.contains(btn)) return;
      const wid = btn.getAttribute("data-workspace-id");
      const route = btn.getAttribute("data-route");
      if (wid) onSelect(wid, route, btn);
    };
    container.addEventListener("click", handler);
    return function () { container.removeEventListener("click", handler); };
  }

  const ApexWidgets = {
    version: "1.1.0",
    TOKENS: TOKENS,
    DEFAULT_THEMES: DEFAULT_THEMES,
    DEFAULT_WORKSPACES: DEFAULT_WORKSPACES,
    PORT_METRIC_DEFS: PORT_METRIC_DEFS,
    escapeHtml: escapeHtml,
    normalizeCompareSeries: normalizeCompareSeries,
    renderMonthlyHeatmap: renderMonthlyHeatmap,
    renderPortMetricsGrid: renderPortMetricsGrid,
    renderMultiChartCompare: renderMultiChartCompare,
    renderThemePicker: renderThemePicker,
    renderWorkspaceBar: renderWorkspaceBar,
    renderInstrumentHeader: renderInstrumentHeader,
    filterWorkspacesForEdition: filterWorkspacesForEdition,
    TERMINAL_ROUTE_ROOTS: TERMINAL_ROUTE_ROOTS,
    bindThemePicker: bindThemePicker,
    bindWorkspaceBar: bindWorkspaceBar,
  };

  if (typeof window !== "undefined" && window) {
    window.ApexWidgets = ApexWidgets;
  }
  if (root && typeof root === "object") {
    root.ApexWidgets = ApexWidgets;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexWidgets;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
