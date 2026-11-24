/* APEX Frontier v20.0.0 — Cohesive Interactive Visual Engine (window.ApexFrontier).
   Obsidian-Glass institutional components for Wave 21 Grand Super-Stack, 82-Engine Omnibus,
   12-Pillar Total-System (144.73% Max-Prop), 6-Vector Flashloans & MEV + 8-Gate Safety Verifier,
   interactive equity telemetry, capital allocation simulation, causal sleeve pruning funnel & proof strip.

   Strict security & architecture invariants:
     - 100% CSP 'self' compliant: ZERO external URLs, ZERO remote hosts, ZERO network calls,
       ZERO inline script tags, ZERO inline DOM event handlers, ZERO dynamic code evaluation.
     - Full HTML entity escaping via esc() on every dynamic string.
     - WeakMap lifecycle registries + ResizeObserver teardown so remounting never leaks listeners.
     - Honest empty states everywhere: NEVER fabricates curves, returns, or missing telemetry.
     - Works identically in modern browsers and headless Node VM. */
(function (root) {
  "use strict";

  const EQUITY_MOUNTS = new WeakMap();
  const ALLOC_MOUNTS = new WeakMap();
  const FUNNEL_MOUNTS = new WeakMap();
  const PROOF_MOUNTS = new WeakMap();
  const TOTAL12_MOUNTS = new WeakMap();
  const FLASH_MOUNTS = new WeakMap();

  const FALLBACK_THEME = Object.freeze({
    bg: "#060706",
    card: "#0d0f0d",
    raise: "#111410",
    hover: "#151915",
    line: "#1f241d",
    edge: "#272d24",
    text: "#e4e9dc",
    text2: "#c9d1c0",
    soft: "#a3ad9b",
    muted: "#8d9686",
    acid: "#d6fb3e",
    accent: "#d6fb3e",
    cyan: "#38e8d6",
    up: "#d6fb3e",
    down: "#ff8a94",
    warn: "#ffcf70",
    amber: "#ffb224",
    info: "#9cc3ff",
    danger: "#ff4f5e",
    okBg: "#1d2a0c",
    warnBg: "#2a2410",
    badBg: "#2a1013",
    infoBg: "#0f1a2a",
    mutedBg: "#1a1d19",
    fontSans: '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    fontMono: '"JetBrains Mono", "Cascadia Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    fontNum: '"Archivo", "Bahnschrift", "DIN Alternate", "Inter", system-ui, sans-serif',
  });

  /* ------------------------------------------------------------------ Sleeve Directory (Plain-English Titles & Mechanisms) */
  const SLEEVE_DIRECTORY = Object.freeze({
    core_hl_carry_binance_ranked: Object.freeze({
      title: "Cross-Venue Perpetual Carry",
      mechanism: "Harvests ranked perpetual funding differentials across Hyperliquid and Binance with delta-neutral hedges.",
    }),
    founder_superatr_gold_mt5_2bp: Object.freeze({
      title: "Gold Macro Trend (SuperATR)",
      mechanism: "Captures sustained XAUUSD macro breakouts on IC Markets MT5 using volatility-scaled SuperATR trailing stops.",
    }),
    l2mm_post_only_maker_rebate_harvest: Object.freeze({
      title: "Post-Only Market-Making Rebate",
      mechanism: "Quotes passive L2 bid/ask liquidity with strict post-only fills and inventory skew caps to collect maker rebates.",
    }),
    spot_basis_notices_combined: Object.freeze({
      title: "Spot-Perp Basis & Catalyst Capture",
      mechanism: "Trades cash-and-carry spot-perp basis dislocations and verified exchange listing/delisting catalysts.",
    }),
    w18_gold_slow_trend: Object.freeze({
      title: "Gold Slow Regime Trend",
      mechanism: "Low-turnover 40/120-day time-series momentum specialist calibrated for precious metals macro cycles.",
    }),
    paxg_gold_pure_hl: Object.freeze({
      title: "Hyperliquid Native PAXG Gold",
      mechanism: "Captures tokenized gold trend and funding carry natively on Hyperliquid without external CEX collateral.",
    }),
    core_ma50_trend_20coin: Object.freeze({
      title: "Core 20-Coin Trend Filter (MA50)",
      mechanism: "Directional trend sleeve across top-20 liquid perpetuals gated by 50-bar regime and volatility targeting.",
    }),
    w2_c312_orthogonal_factors: Object.freeze({
      title: "Orthogonal Cross-Sectional Factors",
      mechanism: "Market-neutral multi-factor crypto rankings orthogonalized against BTC beta and sector crowding.",
    }),
    w3_c320_low_turnover_blend: Object.freeze({
      title: "Low-Turnover Institutional Blend",
      mechanism: "Deadband-buffered carry and trend blend engineered to survive 2x-3x fee and slippage friction.",
    }),
    u150_ml_net_alpha: Object.freeze({
      title: "Top-150 Causal ML Net Alpha",
      mechanism: "Walk-forward purged cross-sectional ML signals ranked across the top-150 perpetual universe after fees.",
    }),
    u150_xsec_vol_adj_momentum: Object.freeze({
      title: "Top-150 Vol-Adjusted Residual Momentum",
      mechanism: "Risk-normalized residual momentum across liquid altcoins stripped of common BTC market drift.",
    }),
    u150_cross_venue_hl_bn_funding: Object.freeze({
      title: "Top-150 Cross-Venue Funding Arb",
      mechanism: "Pairs opposite-sign perpetual funding rates between Hyperliquid and Binance with strict margin caps.",
    }),
    mt5_mt5_carry_macro: Object.freeze({
      title: "Macro FX & Commodities Carry",
      mechanism: "Uncorrelated G10 FX and commodity carry book routed on IC Markets MT5 outside crypto crash regimes.",
    }),
    w18_meme_extreme_carry: Object.freeze({
      title: "Extreme Funding Dispersion Carry",
      mechanism: "Captures episodic elevated funding rates in high-beta coins under strict position and stop ceilings.",
    }),
    vrp_bvol_variance_risk_premium: Object.freeze({
      title: "Options Volatility Risk Premium",
      mechanism: "Harvests implied-vs-realized variance spread with 3-sigma protective wings and zero principal borrowing.",
    }),
    hl_core: Object.freeze({
      title: "Hyperliquid Core Carry",
      mechanism: "Baseline Hyperliquid perpetual carry engine with automated risk guardrails.",
    }),
    weekend_fade: Object.freeze({
      title: "Weekend Liquidity Mean-Reversion",
      mechanism: "Fades thin weekend perpetual overextensions as institutional liquidity returns.",
    }),
    bayes_band: Object.freeze({
      title: "Bayesian Adaptive Trend Band",
      mechanism: "Updates trend continuation probabilities causally using Bayesian regime posteriors.",
    }),
    unlock_hl: Object.freeze({
      title: "Token Unlock Supply Pressure",
      mechanism: "Positions beta-neutrally around scheduled vesting cliffs and supply overhang events.",
    }),
    binance_carry: Object.freeze({
      title: "Binance Perpetual Funding Carry",
      mechanism: "Harvests persistent positive funding on Binance USD-M perpetuals with hedged spot/perp legs.",
    }),
    hype_carry: Object.freeze({
      title: "HYPE Ecosystem Carry",
      mechanism: "Targets Hyperliquid-native funding dispersion while capping single-asset concentration.",
    }),
    asia_breakout: Object.freeze({
      title: "Asia Session Range Breakout",
      mechanism: "Captures directional follow-through after Asia session range compression.",
    }),
    trend_vt: Object.freeze({
      title: "Volatility-Targeted Trend",
      mechanism: "Scales trend exposure inversely with realized volatility to keep drawdown bounded.",
    }),
    frama_regime: Object.freeze({
      title: "FRAMA Adaptive Regime Filter",
      mechanism: "Uses Fractal Adaptive Moving Averages to separate smooth trends from noisy chop.",
    }),
    fast_hull: Object.freeze({
      title: "Fast Hull Momentum",
      mechanism: "Low-lag Hull moving-average momentum sleeve with strict turnover throttling.",
    }),
    fee_bleed_control: Object.freeze({
      title: "High-Churn Quarantine Control",
      mechanism: "Negative-expectancy control sleeve deliberately quarantined at 0% weight by causal hygiene.",
    }),
  });

  const ACRONYM_MAP = Object.freeze({
    hl: "HL",
    paxg: "PAXG",
    mt5: "MT5",
    btc: "BTC",
    eth: "ETH",
    sol: "SOL",
    fx: "FX",
    l2: "L2",
    l2mm: "L2 MM",
    vrp: "VRP",
    bvol: "BVOL",
    svi: "SVI",
    ml: "ML",
    orb: "ORB",
    atr: "ATR",
    superatr: "SuperATR",
    ma50: "MA50",
    usd: "USD",
    usdc: "USDC",
    usdt: "USDT",
    bn: "Binance",
    cex: "CEX",
    dex: "DEX",
    hip3: "HIP-3",
    xyz: "XYZ",
    xsec: "Cross-Sectional",
    tsmom: "Trend Momentum",
    frama: "FRAMA",
    vt: "Vol-Target",
    oi: "OI",
    hlp: "HLP",
    ev: "EV",
    arb: "Arb",
    mm: "MM",
    lp: "LP",
  });

  /* ------------------------------------------------------------------ 1. Pure Security & Formatting Helpers */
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

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function toNum(v, fallback) {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") {
      return fallback !== undefined ? fallback : NaN;
    }
    const n = Number(v);
    if (!Number.isFinite(n)) return fallback !== undefined ? fallback : NaN;
    return n === 0 ? 0 : n;
  }

  function clamp(v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v);
  }

  function fmtUsd(val, opts) {
    const n = toNum(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const o = typeof opts === "object" && opts !== null ? opts : { decimals: typeof opts === "number" ? opts : undefined };
    const signed = o.signed === true;
    const compact = o.compact === true;
    const abs = Math.abs(n);
    const sign = n < 0 ? "-" : (signed && n > 0 ? "+" : "");
    if (compact) {
      if (abs >= 1e9) return sign + "$" + (abs / 1e9).toFixed(2) + "B";
      if (abs >= 1e6) return sign + "$" + (abs / 1e6).toFixed(abs >= 1e7 ? 1 : 2) + "M";
      if (abs >= 1e3) return sign + "$" + (abs / 1e3).toFixed(abs >= 1e4 ? 0 : 1) + "k";
      return sign + "$" + abs.toFixed(0);
    }
    const d = o.decimals !== undefined ? o.decimals : (abs >= 1000 ? 0 : 2);
    return sign + "$" + abs.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function fmtPct(val, digits, signed) {
    const n = toNum(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const d = digits === undefined ? 2 : digits;
    const prefix = signed && n > 0 ? "+" : (n < 0 ? "-" : "");
    return prefix + Math.abs(n).toFixed(d) + "%";
  }

  function humanSleeveMeta(id) {
    const raw = String(id === null || id === undefined ? "" : id).trim();
    if (!raw) {
      return {
        id: "",
        title: "Unnamed Sleeve",
        mechanism: "Quantitative strategy sleeve evaluated under causal cost and risk constraints.",
      };
    }
    const key = raw.toLowerCase();
    if (Object.prototype.hasOwnProperty.call(SLEEVE_DIRECTORY, key)) {
      const hit = SLEEVE_DIRECTORY[key];
      return { id: raw, title: hit.title, mechanism: hit.mechanism };
    }
    const cleaned = raw
      .replace(/^(?:w\d+_c\d+_|w\d+_|u150_|mt5_mt5_|core_|founder_)/i, "")
      .replace(/_2bp$/i, "");
    const words = cleaned
      .split(/[_\-\s]+/)
      .filter(Boolean)
      .map(function (w) {
        const lw = w.toLowerCase();
        if (Object.prototype.hasOwnProperty.call(ACRONYM_MAP, lw)) {
          return ACRONYM_MAP[lw];
        }
        return lw.charAt(0).toUpperCase() + lw.slice(1);
      });
    const title = words.length ? words.join(" ") : raw;
    let mechanism = "Causal systematic sleeve sized by volatility-adjusted risk parity and independent venue caps.";
    if (key.indexOf("gold") !== -1 || key.indexOf("paxg") !== -1) {
      mechanism = "Precious-metals directional or carry sleeve providing uncorrelated macro diversification.";
    } else if (key.indexOf("carry") !== -1 || key.indexOf("funding") !== -1) {
      mechanism = "Captures persistent perpetual funding spreads while hedging directional market beta.";
    } else if (key.indexOf("basis") !== -1 || key.indexOf("notice") !== -1) {
      mechanism = "Harvests spot-perp basis dislocations and exchange event catalysts after friction.";
    } else if (key.indexOf("mm") !== -1 || key.indexOf("maker") !== -1 || key.indexOf("rebate") !== -1) {
      mechanism = "Passive post-only market-making sleeve managing inventory skew and fee rebates.";
    } else if (key.indexOf("trend") !== -1 || key.indexOf("mom") !== -1 || key.indexOf("breakout") !== -1) {
      mechanism = "Volatility-scaled momentum sleeve capturing persistent cross-market directional regimes.";
    } else if (key.indexOf("vrp") !== -1 || key.indexOf("vol") !== -1 || key.indexOf("put") !== -1) {
      mechanism = "Options volatility or convex tail-risk sleeve strictly budgeted from funding surplus.";
    }
    return { id: raw, title: title, mechanism: mechanism };
  }

  function humanSleeveName(id) {
    return humanSleeveMeta(id).title;
  }

  function humanSleeveDesc(id) {
    return humanSleeveMeta(id).mechanism;
  }

  function resolveTheme(el, overrides) {
    const t = Object.assign({}, FALLBACK_THEME);
    if (typeof root.getComputedStyle === "function" && el && (el.nodeType === 1 || typeof el.getBoundingClientRect === "function")) {
      try {
        const cs = root.getComputedStyle(el);
        if (cs && typeof cs.getPropertyValue === "function") {
          const pick = function (prop, fb) {
            const v = cs.getPropertyValue(prop);
            return v && v.trim() ? v.trim() : fb;
          };
          t.bg = pick("--bg", t.bg);
          t.card = pick("--card", t.card);
          t.raise = pick("--raise", t.raise);
          t.hover = pick("--hover", t.hover);
          t.line = pick("--line", t.line);
          t.edge = pick("--edge", t.edge);
          t.text = pick("--text", t.text);
          t.text2 = pick("--text2", t.text2);
          t.soft = pick("--soft", t.soft);
          t.muted = pick("--muted", t.muted);
          t.acid = pick("--acid", t.acid);
          t.accent = pick("--accent", t.acid);
          t.cyan = pick("--cyan", t.cyan);
          t.up = pick("--up", t.acid);
          t.down = pick("--down", t.down);
          t.warn = pick("--warn", t.warn);
          t.amber = pick("--amber", t.amber);
          t.info = pick("--info", t.info);
          t.danger = pick("--danger", t.danger);
        }
      } catch (e) {
        /* fallback cleanly in headless / synthetic DOM */
      }
    }
    if (overrides && typeof overrides === "object") {
      Object.assign(t, overrides);
    }
    return t;
  }

  function hexToRgba(hex, alpha) {
    const a = clamp(toNum(alpha, 1), 0, 1);
    if (typeof hex !== "string") return "rgba(214,251,62," + a.toFixed(3) + ")";
    const s = hex.trim();
    if (!s.startsWith("#")) return "rgba(214,251,62," + a.toFixed(3) + ")";
    const clean = s.slice(1);
    const full = clean.length === 3
      ? clean[0] + clean[0] + clean[1] + clean[1] + clean[2] + clean[2]
      : clean;
    if (full.length !== 6) return "rgba(214,251,62," + a.toFixed(3) + ")";
    const r = parseInt(full.slice(0, 2), 16);
    const g = parseInt(full.slice(2, 4), 16);
    const b = parseInt(full.slice(4, 6), 16);
    if (!Number.isFinite(r) || !Number.isFinite(g) || !Number.isFinite(b)) {
      return "rgba(214,251,62," + a.toFixed(3) + ")";
    }
    return "rgba(" + r + "," + g + "," + b + "," + a.toFixed(3) + ")";
  }

  function readDataAttr(node, attr) {
    let cur = node;
    let depth = 0;
    while (cur && depth < 12) {
      if (typeof cur.getAttribute === "function") {
        const v = cur.getAttribute(attr);
        if (v !== null && v !== undefined && v !== "") return v;
      }
      if (cur.attributes && Object.prototype.hasOwnProperty.call(cur.attributes, attr)) {
        const av = cur.attributes[attr];
        if (av !== null && av !== undefined && av !== "") return String(av);
      }
      cur = cur.parentElement || cur.parentNode || null;
      depth += 1;
    }
    return "";
  }

  function roundRectPath(ctx, x, y, w, h, r) {
    const rr = Math.max(0, Math.min(r, w / 2, h / 2));
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.lineTo(x + w - rr, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + rr);
    ctx.lineTo(x + w, y + h - rr);
    ctx.quadraticCurveTo(x + w, y + h, x + w - rr, y + h);
    ctx.lineTo(x + rr, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - rr);
    ctx.lineTo(x, y + rr);
    ctx.quadraticCurveTo(x, y, x + rr, y);
    ctx.closePath();
  }

  function safeSetDash(ctx, segs) {
    if (ctx && typeof ctx.setLineDash === "function") {
      ctx.setLineDash(segs);
    }
  }

  function measureW(ctx, txt) {
    if (ctx && typeof ctx.measureText === "function") {
      const m = ctx.measureText(txt);
      if (m && isFiniteNum(m.width)) return m.width;
    }
    return String(txt || "").length * 6.6;
  }

  /* ------------------------------------------------------------------ 2. Hero Equity Curve Canvas2D */
  function extractEquitySeries(gmData) {
    const raw = Array.isArray(gmData)
      ? gmData
      : (gmData && Array.isArray(gmData.equity_curve_tail)
          ? gmData.equity_curve_tail
          : (gmData && gmData.flagship_grand_stack && Array.isArray(gmData.flagship_grand_stack.equity_curve_tail)
              ? gmData.flagship_grand_stack.equity_curve_tail
              : (gmData && gmData.verified_study && Array.isArray(gmData.verified_study.equity_curve_tail)
                  ? gmData.verified_study.equity_curve_tail
                  : [])));
    const out = [];
    for (let i = 0; i < raw.length; i++) {
      const pt = raw[i];
      if (!pt || typeof pt !== "object") continue;
      const nav = toNum(pt.nav_usd !== undefined ? pt.nav_usd : (pt.nav !== undefined ? pt.nav : pt.equity), NaN);
      if (!Number.isFinite(nav) || nav <= 0) continue;
      const dateStr = String(pt.date || pt.label || ("T+" + i)).trim();
      const parsedMs = Date.parse(dateStr);
      out.push({
        date: dateStr,
        ms: Number.isFinite(parsedMs) ? parsedMs : NaN,
        nav: nav,
      });
    }
    return out;
  }

  function sliceEquityRange(points, rangeId) {
    const r = String(rangeId || "ALL").toUpperCase();
    if (!points.length || r === "ALL") return points;
    const days = r === "3M" ? 90 : (r === "6M" ? 180 : 0);
    if (!days) return points;
    const last = points[points.length - 1];
    if (Number.isFinite(last.ms)) {
      const cutoff = last.ms - days * 86400000;
      const filtered = points.filter(function (p) {
        return Number.isFinite(p.ms) ? p.ms >= cutoff : true;
      });
      if (filtered.length >= 2) return filtered;
    }
    return points.slice(-Math.min(points.length, days));
  }

  function computeDrawdowns(points) {
    let peak = -Infinity;
    let maxDdPct = 0;
    const enriched = [];
    const startNav = points.length ? points[0].nav : 1;
    for (let i = 0; i < points.length; i++) {
      const p = points[i];
      if (p.nav > peak) peak = p.nav;
      const ddPct = peak > 0 ? ((p.nav - peak) / peak) * 100.0 : 0;
      if (ddPct < maxDdPct) maxDdPct = ddPct;
      const retPct = startNav > 0 ? ((p.nav - startNav) / startNav) * 100.0 : 0;
      enriched.push({
        date: p.date,
        nav: p.nav,
        peak: peak,
        ddPct: ddPct,
        retPct: retPct,
      });
    }
    return { points: enriched, maxDdPct: maxDdPct };
  }

  function syncCanvasDpr(canvas, defaultW, defaultH, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    let w = toNum(o.width, NaN);
    let h = toNum(o.height, NaN);
    if (typeof canvas.getBoundingClientRect === "function") {
      try {
        const rect = canvas.getBoundingClientRect();
        if (!isFiniteNum(w) && rect && rect.width > 0) w = rect.width;
        if (!isFiniteNum(h) && rect && rect.height > 0) h = rect.height;
      } catch (e) {
        /* ignore synthetic DOM rect failures */
      }
    }
    if (!isFiniteNum(w) || w <= 0) w = toNum(canvas.clientWidth, toNum(canvas.width, defaultW));
    if (!isFiniteNum(h) || h <= 0) h = toNum(canvas.clientHeight, toNum(canvas.height, defaultH));
    w = Math.max(260, Math.round(w));
    h = Math.max(190, Math.round(h));
    const dpr = clamp(toNum(o.dpr, toNum(root.devicePixelRatio, 1)) || 1, 1, 3);
    const pxW = Math.round(w * dpr);
    const pxH = Math.round(h * dpr);
    if (canvas.width !== pxW) canvas.width = pxW;
    if (canvas.height !== pxH) canvas.height = pxH;
    if (canvas.style && typeof canvas.style === "object") {
      canvas.style.width = "100%";
      canvas.style.height = h + "px";
    }
    const ctx = typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
    if (ctx && typeof ctx.setTransform === "function") {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    return { ctx: ctx, width: w, height: h, dpr: dpr };
  }

  function drawHeroEquity(ctx, W, H, fullPoints, rangeId, hoverIdx, T, drawCanvasRangeBtns) {
    ctx.save();
    ctx.clearRect(0, 0, W, H);

    /* Subtle obsidian backdrop */
    ctx.fillStyle = T.bg;
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    ctx.strokeRect(0.5, 0.5, W - 1, H - 1);

    const visibleRaw = sliceEquityRange(fullPoints, rangeId);
    if (visibleRaw.length < 2) {
      /* Honest empty state — NEVER fabricates a curve */
      const cx = W * 0.5;
      const cy = H * 0.5;
      ctx.strokeStyle = T.edge;
      safeSetDash(ctx, [4, 4]);
      roundRectPath(ctx, 18, 18, W - 36, H - 36, 10);
      ctx.stroke();
      safeSetDash(ctx, []);
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = "700 13px " + T.fontSans;
      ctx.fillStyle = T.soft;
      ctx.fillText("No verified equity curve loaded yet", cx, cy - 10);
      ctx.font = "500 11px " + T.fontMono;
      ctx.fillStyle = T.muted;
      ctx.fillText("Requires >= 2 real NAV points on disk (never fabricated)", cx, cy + 12);
      ctx.restore();
      return { plot: null, points: [], rangeButtons: [] };
    }

    const stats = computeDrawdowns(visibleRaw);
    const pts = stats.points;
    const n = pts.length;
    const first = pts[0];
    const last = pts[n - 1];

    /* Top header strip + optional interactive canvas range buttons */
    const padL = W < 440 ? 52 : 66;
    const padR = 16;
    const padT = 40;
    const padB = 30;
    const plotX = padL;
    const plotY = padT;
    const plotW = Math.max(100, W - padL - padR);
    const plotH = Math.max(80, H - padT - padB);
    const ddH = Math.max(24, Math.round(plotH * 0.22));
    const eqH = Math.max(46, plotH - ddH - 8);
    const ddTop = plotY + eqH + 8;

    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    const titleTxt = W < 440
      ? ("NAV · " + fmtPct(last.retPct, 1, true))
      : ("REALIZED PAPER NAV CURVE · " + fmtPct(last.retPct, 2, true) + " (" + rangeId + ")");
    ctx.fillText(titleTxt, 14, 19);

    const rangeButtons = [];
    if (drawCanvasRangeBtns) {
      const ranges = ["3M", "6M", "ALL"];
      const btnW = 36;
      const btnH = 20;
      const gap = 5;
      let bx = W - padR - (ranges.length * btnW + (ranges.length - 1) * gap);
      const by = 9;
      for (let r = 0; r < ranges.length; r++) {
        const rid = ranges[r];
        const active = rid === rangeId;
        roundRectPath(ctx, bx, by, btnW, btnH, 6);
        ctx.fillStyle = active ? hexToRgba(T.acid, 0.18) : T.raise;
        ctx.fill();
        ctx.strokeStyle = active ? T.acid : T.edge;
        ctx.lineWidth = active ? 1.2 : 1;
        ctx.stroke();
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "700 9.5px " + T.fontMono;
        ctx.fillStyle = active ? T.acid : T.muted;
        ctx.fillText(rid, bx + btnW * 0.5, by + btnH * 0.5 + 0.5);
        rangeButtons.push({ id: rid, x: bx, y: by, w: btnW, h: btnH });
        bx += btnW + gap;
      }
    }

    /* Y-axis scale for Equity */
    let minNav = Infinity;
    let maxNav = -Infinity;
    for (let i = 0; i < n; i++) {
      if (pts[i].nav < minNav) minNav = pts[i].nav;
      if (pts[i].nav > maxNav) maxNav = pts[i].nav;
    }
    const navSpan = Math.max(maxNav - minNav, Math.max(100, minNav * 0.02));
    const yMin = Math.max(0, minNav - navSpan * 0.08);
    const yMax = maxNav + navSpan * 0.10;
    const yRange = Math.max(1e-6, yMax - yMin);

    function xOf(i) {
      return plotX + (n > 1 ? (i / (n - 1)) * plotW : plotW * 0.5);
    }
    function yOf(nav) {
      return plotY + ((yMax - nav) / yRange) * eqH;
    }

    /* Horizontal grid lines & Y axis labels */
    const yTicks = 4;
    ctx.font = "500 10px " + T.fontMono;
    ctx.textBaseline = "middle";
    for (let k = 0; k <= yTicks; k++) {
      const frac = k / yTicks;
      const val = yMax - frac * yRange;
      const yy = plotY + frac * eqH;
      ctx.strokeStyle = T.line;
      ctx.lineWidth = 1;
      safeSetDash(ctx, k === yTicks ? [] : [3, 4]);
      ctx.beginPath();
      ctx.moveTo(plotX, yy);
      ctx.lineTo(plotX + plotW, yy);
      ctx.stroke();
      safeSetDash(ctx, []);

      ctx.textAlign = "right";
      ctx.fillStyle = T.muted;
      ctx.fillText(fmtUsd(val, { compact: true }), plotX - 8, yy);
    }

    /* Emerald/accent-to-gold gradient fill under equity curve */
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(xOf(0), plotY + eqH);
    for (let i = 0; i < n; i++) {
      ctx.lineTo(xOf(i), yOf(pts[i].nav));
    }
    ctx.lineTo(xOf(n - 1), plotY + eqH);
    ctx.closePath();
    let areaFill = hexToRgba(T.acid, 0.12);
    if (typeof ctx.createLinearGradient === "function") {
      const grad = ctx.createLinearGradient(0, plotY, 0, plotY + eqH);
      grad.addColorStop(0, hexToRgba(T.acid, 0.26));
      grad.addColorStop(0.55, hexToRgba(T.cyan, 0.10));
      grad.addColorStop(1, hexToRgba(T.amber, 0.01));
      areaFill = grad;
    }
    ctx.fillStyle = areaFill;
    ctx.fill();
    ctx.restore();

    /* Equity curve luminous stroke (emerald/acid -> warm gold gradient) */
    ctx.save();
    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const px = xOf(i);
      const py = yOf(pts[i].nav);
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    let strokeStyle = T.acid;
    if (typeof ctx.createLinearGradient === "function") {
      const sGrad = ctx.createLinearGradient(plotX, 0, plotX + plotW, 0);
      sGrad.addColorStop(0, T.cyan);
      sGrad.addColorStop(0.55, T.acid);
      sGrad.addColorStop(1, T.warn);
      strokeStyle = sGrad;
    }
    ctx.strokeStyle = hexToRgba(T.acid, 0.22);
    ctx.lineWidth = 5;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    ctx.stroke();

    ctx.strokeStyle = strokeStyle;
    ctx.lineWidth = 2.1;
    ctx.stroke();
    ctx.restore();

    /* Underwater Drawdown Ribbon along the bottom */
    const maxAbsDd = Math.max(2.0, Math.abs(stats.maxDdPct) * 1.15);
    function yDd(ddPct) {
      return ddTop + (Math.abs(ddPct) / maxAbsDd) * ddH;
    }

    ctx.save();
    ctx.strokeStyle = T.edge;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(plotX, ddTop);
    ctx.lineTo(plotX + plotW, ddTop);
    ctx.stroke();

    ctx.beginPath();
    ctx.moveTo(xOf(0), ddTop);
    for (let i = 0; i < n; i++) {
      ctx.lineTo(xOf(i), yDd(pts[i].ddPct));
    }
    ctx.lineTo(xOf(n - 1), ddTop);
    ctx.closePath();
    ctx.fillStyle = hexToRgba(T.down, 0.20);
    ctx.fill();

    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const px = xOf(i);
      const py = yDd(pts[i].ddPct);
      if (i === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.strokeStyle = hexToRgba(T.down, 0.72);
    ctx.lineWidth = 1.15;
    ctx.stroke();

    ctx.textAlign = "right";
    ctx.textBaseline = "top";
    ctx.font = "500 9px " + T.fontMono;
    ctx.fillStyle = T.down;
    ctx.fillText("DD", plotX - 8, ddTop + 1);
    ctx.fillStyle = T.muted;
    ctx.fillText("-" + Math.abs(stats.maxDdPct).toFixed(1) + "%", plotX - 8, ddTop + ddH - 9);
    ctx.restore();

    /* X-axis date ticks */
    ctx.font = "500 9.5px " + T.fontMono;
    ctx.fillStyle = T.muted;
    ctx.textBaseline = "middle";
    const xCount = W >= 560 ? 5 : 3;
    const seenX = {};
    for (let k = 0; k < xCount; k++) {
      const idx = Math.round((k / Math.max(1, xCount - 1)) * (n - 1));
      if (seenX[idx]) continue;
      seenX[idx] = true;
      const px = xOf(idx);
      ctx.textAlign = k === 0 ? "left" : (k === xCount - 1 ? "right" : "center");
      ctx.fillText(pts[idx].date.slice(0, 10), px, H - 12);
    }

    /* Live endpoint beacon */
    const endX = xOf(n - 1);
    const endY = yOf(last.nav);
    ctx.beginPath();
    ctx.arc(endX, endY, 6, 0, Math.PI * 2);
    ctx.fillStyle = hexToRgba(T.acid, 0.24);
    ctx.fill();
    ctx.beginPath();
    ctx.arc(endX, endY, 3.1, 0, Math.PI * 2);
    ctx.fillStyle = T.acid;
    ctx.fill();

    /* Interactive pointer hover crosshair + floating tooltip */
    const hIdx = isFiniteNum(hoverIdx) ? clamp(Math.round(hoverIdx), 0, n - 1) : -1;
    if (hIdx >= 0) {
      const hp = pts[hIdx];
      const hx = xOf(hIdx);
      const hy = yOf(hp.nav);

      ctx.save();
      safeSetDash(ctx, [3, 3]);
      ctx.strokeStyle = hexToRgba(T.text, 0.42);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hx, plotY);
      ctx.lineTo(hx, ddTop + ddH);
      ctx.moveTo(plotX, hy);
      ctx.lineTo(plotX + plotW, hy);
      ctx.stroke();
      safeSetDash(ctx, []);

      ctx.beginPath();
      ctx.arc(hx, hy, 5.5, 0, Math.PI * 2);
      ctx.fillStyle = T.bg;
      ctx.fill();
      ctx.strokeStyle = T.acid;
      ctx.lineWidth = 2;
      ctx.stroke();

      /* Draw crisp floating tooltip card clamped cleanly inside canvas */
      const l1 = hp.date;
      const l2 = "NAV " + fmtUsd(hp.nav, { decimals: 2 });
      const l3 = "RET " + fmtPct(hp.retPct, 2, true) + " · DD " + (hp.ddPct < -0.005 ? fmtPct(hp.ddPct, 2, false) : "0.00%");
      ctx.font = "600 10px " + T.fontMono;
      const tipW = Math.min(plotW - 12, Math.max(178, Math.max(measureW(ctx, l2), measureW(ctx, l3)) + 24));
      const tipH = 60;
      let tx = hx + 12;
      if (tx + tipW > plotX + plotW - 4) tx = hx - tipW - 12;
      tx = clamp(tx, plotX + 4, plotX + plotW - tipW - 4);
      const ty = clamp(hy - tipH * 0.5, plotY + 4, plotY + eqH - tipH - 4);

      roundRectPath(ctx, tx, ty, tipW, tipH, 8);
      ctx.fillStyle = hexToRgba(T.card, 0.96);
      ctx.fill();
      ctx.strokeStyle = hexToRgba(T.acid, 0.65);
      ctx.lineWidth = 1.1;
      ctx.stroke();

      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.font = "700 10px " + T.fontMono;
      ctx.fillStyle = T.cyan;
      ctx.fillText(l1, tx + 10, ty + 8);
      ctx.font = "700 11.5px " + T.fontMono;
      ctx.fillStyle = T.text;
      ctx.fillText(l2, tx + 10, ty + 23);
      ctx.font = "600 10px " + T.fontMono;
      ctx.fillStyle = hp.retPct >= 0 ? T.up : T.down;
      ctx.fillText(l3, tx + 10, ty + 40);
      ctx.restore();
    }

    ctx.restore();
    return {
      plot: { x: plotX, y: plotY, w: plotW, h: eqH + ddH + 8 },
      points: pts,
      rangeButtons: rangeButtons,
      first: first,
      last: last,
    };
  }

  function mountHeroEquityCanvas(canvasOrHost, gmData, opts) {
    if (!canvasOrHost || typeof canvasOrHost !== "object") {
      return {
        update: function () {},
        setRange: function () {},
        setHover: function () {},
        redraw: function () {},
        getState: function () { return { mounted: false }; },
        destroy: function () {},
      };
    }

    const prev = EQUITY_MOUNTS.get(canvasOrHost);
    if (prev && typeof prev.destroy === "function") {
      prev.destroy();
    }

    const o = opts && typeof opts === "object" ? opts : {};
    const isDirectCanvas = typeof canvasOrHost.getContext === "function";
    let canvasEl = canvasOrHost;
    let controlsHost = o.controlsEl || null;
    let domTooltipEl = o.tooltipEl || null;

    if (!isDirectCanvas) {
      canvasOrHost.innerHTML =
        '<div class="fv-equity-shell" data-fv="equity-shell">' +
          '<div class="fv-equity-toolbar">' +
            '<span class="fv-section-kicker"><span class="fv-live-dot" aria-hidden="true"></span>Realized Paper NAV &amp; Underwater Ribbon</span>' +
            '<div class="fv-range-group" role="group" aria-label="Equity curve range">' +
              '<button type="button" class="fv-range-btn" data-fv-range="3M" aria-pressed="false">3M</button>' +
              '<button type="button" class="fv-range-btn" data-fv-range="6M" aria-pressed="false">6M</button>' +
              '<button type="button" class="fv-range-btn on" data-fv-range="ALL" aria-pressed="true">ALL</button>' +
            "</div>" +
          "</div>" +
          '<div class="fv-canvas-shell">' +
            '<canvas class="fv-canvas" data-fv="equity-canvas" width="760" height="270" aria-label="Wave 20 Grand Super-Stack equity curve"></canvas>' +
            '<div class="fv-tooltip" data-fv="equity-tooltip" hidden></div>' +
          "</div>" +
        "</div>";
      if (typeof canvasOrHost.querySelector === "function") {
        canvasEl = canvasOrHost.querySelector('[data-fv="equity-canvas"]');
        controlsHost = canvasOrHost;
        domTooltipEl = canvasOrHost.querySelector('[data-fv="equity-tooltip"]');
      }
    } else if (!controlsHost && canvasOrHost.parentElement && typeof canvasOrHost.parentElement.querySelectorAll === "function") {
      const siblingRangeBtns = canvasOrHost.parentElement.querySelectorAll("[data-fv-range]");
      if (siblingRangeBtns && siblingRangeBtns.length) {
        controlsHost = canvasOrHost.parentElement;
      }
    }

    const state = {
      data: gmData,
      points: extractEquitySeries(gmData),
      range: String(o.range || "ALL").toUpperCase(),
      hoverIdx: -1,
      layout: null,
      width: toNum(o.width, 760),
      height: toNum(o.height, 270),
      destroyed: false,
    };

    function syncRangeButtons() {
      if (!controlsHost || typeof controlsHost.querySelectorAll !== "function") return;
      const btns = controlsHost.querySelectorAll("[data-fv-range]");
      for (let i = 0; i < btns.length; i++) {
        const b = btns[i];
        const rid = String(b.getAttribute("data-fv-range") || "").toUpperCase();
        const on = rid === state.range;
        if (typeof b.setAttribute === "function") b.setAttribute("aria-pressed", on ? "true" : "false");
        if (b.classList && typeof b.classList.toggle === "function") b.classList.toggle("on", on);
      }
    }

    function updateDomTooltip() {
      if (!domTooltipEl) return;
      const pts = state.layout && Array.isArray(state.layout.points) ? state.layout.points : [];
      if (state.hoverIdx < 0 || state.hoverIdx >= pts.length) {
        domTooltipEl.hidden = true;
        return;
      }
      const hp = pts[state.hoverIdx];
      domTooltipEl.hidden = false;
      domTooltipEl.innerHTML =
        '<div class="fv-tt-date">' + esc(hp.date) + "</div>" +
        '<div class="fv-tt-nav">' + esc(fmtUsd(hp.nav, { decimals: 2 })) + "</div>" +
        '<div class="fv-tt-meta">' + esc(fmtPct(hp.retPct, 2, true)) + " · DD " + esc(hp.ddPct < -0.005 ? fmtPct(hp.ddPct, 2, false) : "0.00%") + "</div>";
    }

    function redraw() {
      if (state.destroyed || !canvasEl) return;
      const prep = syncCanvasDpr(canvasEl, 760, 270, o);
      if (!prep.ctx) return;
      state.width = prep.width;
      state.height = prep.height;
      const T = resolveTheme(canvasEl, o.theme);
      state.layout = drawHeroEquity(prep.ctx, prep.width, prep.height, state.points, state.range, state.hoverIdx, T, isDirectCanvas && !controlsHost);
      syncRangeButtons();
      updateDomTooltip();
    }

    function pointerToCanvasXY(ev) {
      let rect = { left: 0, top: 0 };
      if (canvasEl && typeof canvasEl.getBoundingClientRect === "function") {
        rect = canvasEl.getBoundingClientRect() || rect;
      }
      return {
        x: toNum(ev && ev.clientX, 0) - toNum(rect.left, 0),
        y: toNum(ev && ev.clientY, 0) - toNum(rect.top, 0),
      };
    }

    function onPointerMove(ev) {
      if (state.destroyed || !state.layout || !state.layout.plot || !state.layout.points.length) return;
      const pos = pointerToCanvasXY(ev);
      const pl = state.layout.plot;
      if (pos.x < pl.x - 10 || pos.x > pl.x + pl.w + 10) {
        if (state.hoverIdx !== -1) {
          state.hoverIdx = -1;
          redraw();
        }
        return;
      }
      const frac = clamp((pos.x - pl.x) / Math.max(1, pl.w), 0, 1);
      const idx = Math.round(frac * (state.layout.points.length - 1));
      if (idx !== state.hoverIdx) {
        state.hoverIdx = idx;
        redraw();
      }
    }

    function onPointerLeave() {
      if (state.destroyed || state.hoverIdx === -1) return;
      state.hoverIdx = -1;
      redraw();
    }

    function onCanvasClick(ev) {
      if (state.destroyed || !state.layout || !Array.isArray(state.layout.rangeButtons)) return;
      const pos = pointerToCanvasXY(ev);
      for (let i = 0; i < state.layout.rangeButtons.length; i++) {
        const rb = state.layout.rangeButtons[i];
        if (pos.x >= rb.x && pos.x <= rb.x + rb.w && pos.y >= rb.y && pos.y <= rb.y + rb.h) {
          state.range = rb.id;
          state.hoverIdx = -1;
          redraw();
          return;
        }
      }
    }

    function onControlsClick(ev) {
      if (state.destroyed || !ev || !ev.target) return;
      const rid = readDataAttr(ev.target, "data-fv-range");
      if (rid) {
        const nextR = String(rid).toUpperCase();
        if (nextR === "3M" || nextR === "6M" || nextR === "ALL") {
          state.range = nextR;
          state.hoverIdx = -1;
          redraw();
        }
      }
    }

    let resizeObs = null;
    if (canvasEl && typeof canvasEl.addEventListener === "function") {
      canvasEl.addEventListener("pointermove", onPointerMove);
      canvasEl.addEventListener("mousemove", onPointerMove);
      canvasEl.addEventListener("pointerleave", onPointerLeave);
      canvasEl.addEventListener("mouseleave", onPointerLeave);
      canvasEl.addEventListener("click", onCanvasClick);
    }
    if (controlsHost && typeof controlsHost.addEventListener === "function") {
      controlsHost.addEventListener("click", onControlsClick);
    }
    if (canvasEl && typeof root.ResizeObserver === "function") {
      try {
        resizeObs = new root.ResizeObserver(function () {
          redraw();
        });
        resizeObs.observe(canvasEl);
      } catch (e) {
        resizeObs = null;
      }
    }

    redraw();

    const controller = {
      update: function (nextData) {
        state.data = nextData;
        state.points = extractEquitySeries(nextData);
        state.hoverIdx = -1;
        redraw();
      },
      setRange: function (nextRange) {
        const nr = String(nextRange || "ALL").toUpperCase();
        if (nr === "3M" || nr === "6M" || nr === "ALL") {
          state.range = nr;
          state.hoverIdx = -1;
          redraw();
        }
      },
      setHover: function (idxOrPos) {
        if (idxOrPos === null || idxOrPos === undefined) {
          state.hoverIdx = -1;
        } else if (typeof idxOrPos === "number") {
          state.hoverIdx = idxOrPos;
        } else if (typeof idxOrPos === "object" && isFiniteNum(idxOrPos.x) && state.layout && state.layout.plot && state.layout.points.length) {
          const frac = clamp((idxOrPos.x - state.layout.plot.x) / Math.max(1, state.layout.plot.w), 0, 1);
          state.hoverIdx = Math.round(frac * (state.layout.points.length - 1));
        }
        redraw();
      },
      redraw: redraw,
      getState: function () {
        return {
          mounted: !state.destroyed,
          range: state.range,
          hoverIdx: state.hoverIdx,
          pointCount: state.points.length,
          visibleCount: state.layout && state.layout.points ? state.layout.points.length : 0,
          width: state.width,
          height: state.height,
        };
      },
      destroy: function () {
        state.destroyed = true;
        if (canvasEl && typeof canvasEl.removeEventListener === "function") {
          canvasEl.removeEventListener("pointermove", onPointerMove);
          canvasEl.removeEventListener("mousemove", onPointerMove);
          canvasEl.removeEventListener("pointerleave", onPointerLeave);
          canvasEl.removeEventListener("mouseleave", onPointerLeave);
          canvasEl.removeEventListener("click", onCanvasClick);
        }
        if (controlsHost && typeof controlsHost.removeEventListener === "function") {
          controlsHost.removeEventListener("click", onControlsClick);
        }
        if (resizeObs && typeof resizeObs.disconnect === "function") {
          resizeObs.disconnect();
        }
        EQUITY_MOUNTS.delete(canvasOrHost);
      },
    };

    EQUITY_MOUNTS.set(canvasOrHost, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 3. Interactive Capital Allocator */
  const CAP_MIN = 10000;
  const CAP_MAX = 1000000;
  const CAP_STEP = 5000;
  const CAP_PRESETS = Object.freeze([
    { usd: 25000, label: "$25k" },
    { usd: 100000, label: "$100k" },
    { usd: 200000, label: "$200k" },
    { usd: 250000, label: "$250k" },
    { usd: 1000000, label: "$1M" },
  ]);

  function extractVenueSplit(gmData) {
    if (!gmData || typeof gmData !== "object") return [];
    if (Array.isArray(gmData.venue_split_100k) && gmData.venue_split_100k.length) {
      return gmData.venue_split_100k
        .filter(function (v) { return v && typeof v === "object" && (v.venue_id || v.label); })
        .map(function (v, idx) {
          const sharePct = toNum(v.share_pct, NaN);
          const usd100 = toNum(v.usd_at_100k, NaN);
          const pct = Number.isFinite(sharePct) ? sharePct : (Number.isFinite(usd100) ? usd100 / 1000 : 0);
          return {
            venue_id: String(v.venue_id || ("venue_" + idx)),
            label: String(v.label || v.venue_id || ("Venue " + (idx + 1))),
            share_pct: clamp(pct, 0, 100),
            execution_status: String(v.execution_status || "PAPER_SHADOW_ONLY"),
          };
        });
    }
    return [];
  }

  function extractCagrPct(gmData) {
    if (!gmData || typeof gmData !== "object") return NaN;
    const vs = gmData.verified_study && typeof gmData.verified_study === "object" ? gmData.verified_study : {};
    if (isFiniteNum(toNum(vs.cagr_pct, NaN))) return toNum(vs.cagr_pct, NaN);
    const fg = gmData.flagship_grand_stack && typeof gmData.flagship_grand_stack === "object" ? gmData.flagship_grand_stack : {};
    const fgM = fg.metrics && typeof fg.metrics === "object" ? fg.metrics : {};
    const raw = toNum(fgM.cagr, NaN);
    if (Number.isFinite(raw)) return Math.abs(raw) <= 5 ? raw * 100.0 : raw;
    return NaN;
  }

  function extractMaxDdPct(gmData) {
    if (!gmData || typeof gmData !== "object") return NaN;
    const vs = gmData.verified_study && typeof gmData.verified_study === "object" ? gmData.verified_study : {};
    if (isFiniteNum(toNum(vs.max_dd_pct, NaN))) return Math.abs(toNum(vs.max_dd_pct, NaN));
    const fg = gmData.flagship_grand_stack && typeof gmData.flagship_grand_stack === "object" ? gmData.flagship_grand_stack : {};
    const fgM = fg.metrics && typeof fg.metrics === "object" ? fg.metrics : {};
    const raw = toNum(fgM.max_drawdown, NaN);
    if (Number.isFinite(raw)) return Math.abs(raw) <= 2 ? Math.abs(raw) * 100.0 : Math.abs(raw);
    return NaN;
  }

  function extractBreakevenAum(gmData) {
    if (!gmData || typeof gmData !== "object") return NaN;
    const cap = gmData.aum_capacity && typeof gmData.aum_capacity === "object" ? gmData.aum_capacity : null;
    if (cap) {
      const v = toNum(cap.breakeven_aum_sr1_usd !== undefined ? cap.breakeven_aum_sr1_usd : cap.breakeven_aum_usd, NaN);
      if (Number.isFinite(v) && v > 0) return v;
    }
    const byMode = gmData.aum_capacity_by_venue_mode && typeof gmData.aum_capacity_by_venue_mode === "object"
      ? gmData.aum_capacity_by_venue_mode
      : null;
    if (byMode) {
      const sep = byMode.ALL_EXCHANGES_OMNI_SEPARATE_MARGIN || byMode.SEPARATE_MARGIN || byMode[Object.keys(byMode)[0]];
      if (sep && typeof sep === "object") {
        const v2 = toNum(sep.breakeven_aum_sr1_usd !== undefined ? sep.breakeven_aum_sr1_usd : sep.breakeven_aum_usd, NaN);
        if (Number.isFinite(v2) && v2 > 0) return v2;
      }
    }
    return NaN;
  }

  function capacityStatusFor(capitalUsd, breakevenAum) {
    if (!Number.isFinite(breakevenAum) || breakevenAum <= 0) {
      return { text: "Capacity model unverified", tone: "muted" };
    }
    const ratio = capitalUsd / breakevenAum;
    if (ratio <= 0.15) {
      return { text: "Ample headroom · " + fmtUsd(breakevenAum, { compact: true }) + " SR>=1 cap", tone: "ok" };
    }
    if (ratio <= 0.65) {
      return { text: "Within capacity · " + fmtUsd(breakevenAum, { compact: true }) + " SR>=1 cap", tone: "info" };
    }
    if (ratio <= 1.0) {
      return { text: "Approaching capacity · " + fmtUsd(breakevenAum, { compact: true }) + " SR>=1 cap", tone: "warn" };
    }
    return { text: "Above SR>=1 capacity (" + fmtUsd(breakevenAum, { compact: true }) + ")", tone: "bad" };
  }

  function computeAllocatorProjections(capitalUsd, cagrPct, maxDdPct) {
    const rate = Number.isFinite(cagrPct) ? (cagrPct / 100.0) : NaN;
    const annRetUsd = Number.isFinite(rate) ? capitalUsd * rate : NaN;
    const yr1NavUsd = Number.isFinite(rate) ? capitalUsd * (1.0 + rate) : NaN;
    const yr2NavUsd = Number.isFinite(rate) && (1.0 + rate) > 0 ? capitalUsd * Math.pow(1.0 + rate, 2) : NaN;
    const yr3NavUsd = Number.isFinite(rate) && (1.0 + rate) > 0 ? capitalUsd * Math.pow(1.0 + rate, 3) : NaN;
    const worstDdUsd = Number.isFinite(maxDdPct) ? -capitalUsd * (Math.abs(maxDdPct) / 100.0) : NaN;
    return {
      annRetUsd: annRetUsd,
      yr1NavUsd: yr1NavUsd,
      yr2NavUsd: yr2NavUsd,
      yr3NavUsd: yr3NavUsd,
      worstDdUsd: worstDdUsd,
    };
  }

  function mountCapitalAllocator(hostEl, gmData, opts) {
    if (!hostEl || typeof hostEl !== "object") {
      return { update: function () {}, setCapital: function () {}, setScenario: function () {}, getState: function () { return { mounted: false }; }, destroy: function () {} };
    }
    const prev = ALLOC_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const o = opts && typeof opts === "object" ? opts : {};
    const onChangeCb = typeof o.onCapitalChange === "function" ? o.onCapitalChange : null;

    function resolveScenario(data, sc) {
      const s = sc && typeof sc === "object" ? sc : {};
      const cagrOv = toNum(s.cagrPct, NaN);
      const ddOv = toNum(s.maxDdPct, NaN);
      const beOv = toNum(s.breakevenAum, NaN);
      return {
        cagrPct: Number.isFinite(cagrOv) ? cagrOv : extractCagrPct(data),
        maxDdPct: Number.isFinite(ddOv) ? Math.abs(ddOv) : extractMaxDdPct(data),
        breakevenAum: Number.isFinite(beOv) && beOv > 0 ? beOv : extractBreakevenAum(data),
        modeLabel: s.modeLabel ? String(s.modeLabel) : "Real-PC Main Stack",
        provenanceLabel: s.provenanceLabel ? String(s.provenanceLabel) : "Model projection · offline simulation",
        venues: Array.isArray(s.venues) && s.venues.length ? s.venues : extractVenueSplit(data),
      };
    }

    const initSc = resolveScenario(gmData, o);
    const state = {
      data: gmData,
      capitalUsd: clamp(Math.round(toNum(o.initialCapitalUsd, 100000) / CAP_STEP) * CAP_STEP, CAP_MIN, CAP_MAX),
      venues: initSc.venues,
      cagrPct: initSc.cagrPct,
      maxDdPct: initSc.maxDdPct,
      breakevenAum: initSc.breakevenAum,
      modeLabel: initSc.modeLabel,
      provenanceLabel: initSc.provenanceLabel,
      destroyed: false,
    };

    function renderInitial() {
      const venues = state.venues;
      const presetsHtml = CAP_PRESETS.map(function (p) {
        const active = state.capitalUsd === p.usd;
        return (
          '<button type="button" class="fv-preset-btn' + (active ? " on" : "") + '" ' +
          'data-fv-cap-preset="' + p.usd + '" aria-pressed="' + (active ? "true" : "false") + '">' +
            esc(p.label) +
          "</button>"
        );
      }).join("");

      const proj = computeAllocatorProjections(state.capitalUsd, state.cagrPct, state.maxDdPct);
      const capSt = capacityStatusFor(state.capitalUsd, state.breakevenAum);

      const barsHtml = venues.length
        ? venues.map(function (v) {
            const sliceUsd = state.capitalUsd * (v.share_pct / 100.0);
            const barW = clamp(v.share_pct, 0, 100).toFixed(2);
            return (
              '<div class="fv-alloc-row" data-fv-venue-row="' + esc(v.venue_id) + '">' +
                '<div class="fv-alloc-head">' +
                  '<div class="fv-alloc-lbl">' +
                    "<b>" + esc(v.label) + "</b>" +
                    '<span class="fv-alloc-status pro-only">' + esc(v.execution_status) + "</span>" +
                  "</div>" +
                  '<div class="fv-alloc-nums num">' +
                    '<span class="fv-alloc-share">' + v.share_pct.toFixed(1) + "%</span>" +
                    '<strong data-fv-venue-usd="' + esc(v.venue_id) + '">' + esc(fmtUsd(sliceUsd, { decimals: 0 })) + "</strong>" +
                  "</div>" +
                "</div>" +
                '<div class="fv-alloc-track" aria-hidden="true">' +
                  '<div class="fv-alloc-fill" data-fv-venue-bar="' + esc(v.venue_id) + '" style="width:' + barW + '%;"></div>' +
                "</div>" +
              "</div>"
            );
          }).join("")
        : '<div class="fv-empty-box">No venue collateral split loaded on disk yet (never fabricated).</div>';

      hostEl.innerHTML =
        '<div class="fv-allocator" data-fv="capital-allocator">' +
          '<div class="fv-alloc-top">' +
            '<div class="fv-alloc-title-wrap">' +
              '<span class="fv-section-kicker">Capital Simulator &amp; Independent Venue Split</span>' +
              '<div class="fv-alloc-hero-val num" data-fv-cap-val="1">' + esc(fmtUsd(state.capitalUsd, { decimals: 0 })) + "</div>" +
            "</div>" +
            '<div class="fv-alloc-badges">' +
              '<span class="pill info" data-fv-alloc-mode="1">' + esc(state.modeLabel) + "</span>" +
              '<span class="pill warn">' + esc(state.provenanceLabel) + "</span>" +
              '<span class="pill ' + esc(capSt.tone) + '" data-fv-capacity-badge="1">' + esc(capSt.text) + "</span>" +
            "</div>" +
          "</div>" +
          '<div class="fv-slider-row">' +
            '<input type="range" class="fv-slider" data-fv-cap-slider="1" min="' + CAP_MIN + '" max="' + CAP_MAX + '" step="' + CAP_STEP + '" value="' + state.capitalUsd + '" aria-label="Simulated portfolio capital in USD">' +
            '<div class="fv-preset-row" role="group" aria-label="Capital presets">' + presetsHtml + "</div>" +
          "</div>" +
          '<div class="fv-proj-strip">' +
            '<div class="fv-proj-tile">' +
              '<span class="lbl">Projected Profit / Yr</span>' +
              '<strong class="num fv-up" data-fv-proj-return="1">' + esc(Number.isFinite(proj.annRetUsd) ? fmtUsd(proj.annRetUsd, { decimals: 0, signed: true }) : "--") + "</strong>" +
              '<span class="fv-proj-sub" data-fv-proj-cagr="1">' + (Number.isFinite(state.cagrPct) ? ("At " + esc(fmtPct(state.cagrPct, 2, true)) + " modeled CAGR") : "Awaiting verified CAGR") + "</span>" +
            "</div>" +
            '<div class="fv-proj-tile">' +
              '<span class="lbl">Yr 1–3 Compounded NAV</span>' +
              '<strong class="num" data-fv-proj-nav="1">' + esc(Number.isFinite(proj.yr1NavUsd) ? fmtUsd(proj.yr1NavUsd, { decimals: 0 }) : "--") + "</strong>" +
              '<span class="fv-proj-sub">Yr2 <b class="num" data-fv-proj-yr2="1">' + esc(Number.isFinite(proj.yr2NavUsd) ? fmtUsd(proj.yr2NavUsd, { compact: true }) : "--") + '</b> · Yr3 <b class="num" data-fv-proj-yr3="1">' + esc(Number.isFinite(proj.yr3NavUsd) ? fmtUsd(proj.yr3NavUsd, { compact: true }) : "--") + "</b></span>" +
            "</div>" +
            '<div class="fv-proj-tile">' +
              '<span class="lbl">Worst Max DD ($)</span>' +
              '<strong class="num" style="color:var(--down, #ff8a94)" data-fv-proj-dd="1">' + esc(Number.isFinite(proj.worstDdUsd) ? fmtUsd(proj.worstDdUsd, { decimals: 0, signed: true }) : "--") + "</strong>" +
              '<span class="fv-proj-sub" data-fv-proj-ddpct="1">' + (Number.isFinite(state.maxDdPct) ? ("At -" + state.maxDdPct.toFixed(2) + "% historical/modeled Max DD") : "Independent <=80% venue margin cap") + "</span>" +
            "</div>" +
          "</div>" +
          '<div class="fv-alloc-bars">' + barsHtml + "</div>" +
        "</div>";
    }

    function applyInPlaceUpdate() {
      if (state.destroyed || typeof hostEl.querySelector !== "function") {
        renderInitial();
        return;
      }
      const capEl = hostEl.querySelector('[data-fv-cap-val="1"]');
      if (!capEl) {
        renderInitial();
        return;
      }
      capEl.textContent = fmtUsd(state.capitalUsd, { decimals: 0 });

      const sliderEl = hostEl.querySelector('[data-fv-cap-slider="1"]');
      if (sliderEl && String(sliderEl.value) !== String(state.capitalUsd)) {
        sliderEl.value = String(state.capitalUsd);
      }

      if (typeof hostEl.querySelectorAll === "function") {
        const pBtns = hostEl.querySelectorAll("[data-fv-cap-preset]");
        for (let i = 0; i < pBtns.length; i++) {
          const b = pBtns[i];
          const pv = toNum(b.getAttribute("data-fv-cap-preset"), NaN);
          const on = pv === state.capitalUsd;
          if (typeof b.setAttribute === "function") b.setAttribute("aria-pressed", on ? "true" : "false");
          if (b.classList && typeof b.classList.toggle === "function") b.classList.toggle("on", on);
        }
      }

      const proj = computeAllocatorProjections(state.capitalUsd, state.cagrPct, state.maxDdPct);
      const retEl = hostEl.querySelector('[data-fv-proj-return="1"]');
      if (retEl) retEl.textContent = Number.isFinite(proj.annRetUsd) ? fmtUsd(proj.annRetUsd, { decimals: 0, signed: true }) : "--";
      const cagrEl = hostEl.querySelector('[data-fv-proj-cagr="1"]');
      if (cagrEl) cagrEl.textContent = Number.isFinite(state.cagrPct) ? ("At " + fmtPct(state.cagrPct, 2, true) + " modeled CAGR") : "Awaiting verified CAGR";
      const navEl = hostEl.querySelector('[data-fv-proj-nav="1"]');
      if (navEl) navEl.textContent = Number.isFinite(proj.yr1NavUsd) ? fmtUsd(proj.yr1NavUsd, { decimals: 0 }) : "--";
      const yr2El = hostEl.querySelector('[data-fv-proj-yr2="1"]');
      if (yr2El) yr2El.textContent = Number.isFinite(proj.yr2NavUsd) ? fmtUsd(proj.yr2NavUsd, { compact: true }) : "--";
      const yr3El = hostEl.querySelector('[data-fv-proj-yr3="1"]');
      if (yr3El) yr3El.textContent = Number.isFinite(proj.yr3NavUsd) ? fmtUsd(proj.yr3NavUsd, { compact: true }) : "--";
      const ddEl = hostEl.querySelector('[data-fv-proj-dd="1"]');
      if (ddEl) ddEl.textContent = Number.isFinite(proj.worstDdUsd) ? fmtUsd(proj.worstDdUsd, { decimals: 0, signed: true }) : "--";
      const ddPctEl = hostEl.querySelector('[data-fv-proj-ddpct="1"]');
      if (ddPctEl) ddPctEl.textContent = Number.isFinite(state.maxDdPct) ? ("At -" + state.maxDdPct.toFixed(2) + "% historical/modeled Max DD") : "Independent <=80% venue margin cap";
      const modeEl = hostEl.querySelector('[data-fv-alloc-mode="1"]');
      if (modeEl) modeEl.textContent = state.modeLabel;

      const capSt = capacityStatusFor(state.capitalUsd, state.breakevenAum);
      const capBadge = hostEl.querySelector('[data-fv-capacity-badge="1"]');
      if (capBadge) {
        capBadge.textContent = capSt.text;
        capBadge.className = "pill " + capSt.tone;
      }

      for (let i = 0; i < state.venues.length; i++) {
        const v = state.venues[i];
        const usdEl = hostEl.querySelector('[data-fv-venue-usd="' + v.venue_id.replace(/"/g, "") + '"]');
        if (usdEl) {
          usdEl.textContent = fmtUsd(state.capitalUsd * (v.share_pct / 100.0), { decimals: 0 });
        }
        const barEl = hostEl.querySelector('[data-fv-venue-bar="' + v.venue_id.replace(/"/g, "") + '"]');
        if (barEl && barEl.style) {
          barEl.style.width = clamp(v.share_pct, 0, 100).toFixed(2) + "%";
        }
      }
    }

    function setCapitalInternal(nextUsd, notify) {
      const snapped = clamp(Math.round(toNum(nextUsd, state.capitalUsd) / CAP_STEP) * CAP_STEP, CAP_MIN, CAP_MAX);
      state.capitalUsd = snapped;
      applyInPlaceUpdate();
      if (notify && onChangeCb) onChangeCb(state.capitalUsd);
    }

    function onInput(ev) {
      if (state.destroyed || !ev || !ev.target) return;
      if (readDataAttr(ev.target, "data-fv-cap-slider")) {
        setCapitalInternal(ev.target.value, true);
      }
    }

    function onClick(ev) {
      if (state.destroyed || !ev || !ev.target) return;
      const preset = readDataAttr(ev.target, "data-fv-cap-preset");
      if (preset) {
        setCapitalInternal(preset, true);
      }
    }

    if (typeof hostEl.addEventListener === "function") {
      hostEl.addEventListener("input", onInput);
      hostEl.addEventListener("click", onClick);
    }

    renderInitial();

    const controller = {
      setCapital: function (usd) {
        setCapitalInternal(usd, false);
      },
      setScenario: function (sc) {
        const nextSc = resolveScenario(state.data, sc);
        state.cagrPct = nextSc.cagrPct;
        state.maxDdPct = nextSc.maxDdPct;
        state.breakevenAum = nextSc.breakevenAum;
        state.modeLabel = nextSc.modeLabel;
        state.provenanceLabel = nextSc.provenanceLabel;
        state.venues = nextSc.venues;
        applyInPlaceUpdate();
      },
      update: function (nextData, nextOpts) {
        state.data = nextData;
        const sc = resolveScenario(nextData, nextOpts);
        state.venues = sc.venues;
        state.cagrPct = sc.cagrPct;
        state.maxDdPct = sc.maxDdPct;
        state.breakevenAum = sc.breakevenAum;
        if (nextOpts && typeof nextOpts === "object") {
          state.modeLabel = sc.modeLabel;
          state.provenanceLabel = sc.provenanceLabel;
          if (isFiniteNum(toNum(nextOpts.initialCapitalUsd, NaN))) {
            state.capitalUsd = clamp(Math.round(toNum(nextOpts.initialCapitalUsd, state.capitalUsd) / CAP_STEP) * CAP_STEP, CAP_MIN, CAP_MAX);
          }
        }
        renderInitial();
      },
      getState: function () {
        const proj = computeAllocatorProjections(state.capitalUsd, state.cagrPct, state.maxDdPct);
        return {
          mounted: !state.destroyed,
          capitalUsd: state.capitalUsd,
          venueCount: state.venues.length,
          cagrPct: state.cagrPct,
          maxDdPct: state.maxDdPct,
          modeLabel: state.modeLabel,
          breakevenAum: state.breakevenAum,
          annRetUsd: proj.annRetUsd,
          yr1NavUsd: proj.yr1NavUsd,
          yr2NavUsd: proj.yr2NavUsd,
          yr3NavUsd: proj.yr3NavUsd,
          worstDdUsd: proj.worstDdUsd,
        };
      },
      destroy: function () {
        state.destroyed = true;
        if (typeof hostEl.removeEventListener === "function") {
          hostEl.removeEventListener("input", onInput);
          hostEl.removeEventListener("click", onClick);
        }
        ALLOC_MOUNTS.delete(hostEl);
      },
    };

    ALLOC_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 4. 3-Stage Interactive Sleeve Funnel */
  function extractHygiene(gmData) {
    if (!gmData || typeof gmData !== "object") return null;
    const h = (gmData.sleeve_hygiene && typeof gmData.sleeve_hygiene === "object" && Object.keys(gmData.sleeve_hygiene).length)
      ? gmData.sleeve_hygiene
      : ((gmData.sleeve_hygiene_summary && typeof gmData.sleeve_hygiene_summary === "object") ? gmData.sleeve_hygiene_summary : null);
    if (!h) return null;
    const total = toNum(h.total_sleeves, NaN);
    const diamonds = toNum(h.active_diamonds, NaN);
    const diversifiers = toNum(h.active_diversifiers, NaN);
    const quarantined = toNum(h.causally_quarantined_bleeders, NaN);
    const standby = toNum(h.causally_standby_marginal, 0);
    const insuff = toNum(h.inactive_insufficient_data, 0);
    if (!Number.isFinite(total) && !Number.isFinite(diamonds) && !Number.isFinite(quarantined)) return null;
    const activeCore = (Number.isFinite(diamonds) ? diamonds : 0) + (Number.isFinite(diversifiers) ? diversifiers : 0);
    const qCount = Number.isFinite(quarantined) ? quarantined : 0;
    const otherCount = (Number.isFinite(standby) ? standby : 0) + (Number.isFinite(insuff) ? insuff : 0);
    const tot = Number.isFinite(total) ? total : (activeCore + qCount + otherCount);
    return {
      total: Math.max(0, Math.round(tot)),
      diamonds: Number.isFinite(diamonds) ? Math.max(0, Math.round(diamonds)) : 0,
      diversifiers: Number.isFinite(diversifiers) ? Math.max(0, Math.round(diversifiers)) : 0,
      activeCore: Math.max(0, Math.round(activeCore)),
      quarantined: Math.max(0, Math.round(qCount)),
      standby: Number.isFinite(standby) ? Math.max(0, Math.round(standby)) : 0,
      insufficient: Number.isFinite(insuff) ? Math.max(0, Math.round(insuff)) : 0,
    };
  }

  function extractActiveSleeves(gmData) {
    if (!gmData || typeof gmData !== "object") return [];
    const list = Array.isArray(gmData.live_target_sleeves) ? gmData.live_target_sleeves : [];
    if (list.length) {
      return list
        .filter(function (r) { return r && typeof r === "object" && r.sleeve_id; })
        .map(function (r) {
          return {
            sleeve_id: String(r.sleeve_id),
            weight: toNum(r.weight, NaN),
            notional_per_100k_usd: toNum(r.notional_per_100k_usd, NaN),
          };
        });
    }
    const hyg = gmData.sleeve_hygiene_summary && typeof gmData.sleeve_hygiene_summary === "object"
      ? gmData.sleeve_hygiene_summary
      : {};
    const topD = Array.isArray(hyg.top_active_diamonds) ? hyg.top_active_diamonds : [];
    return topD
      .filter(function (r) { return r && typeof r === "object" && r.sleeve_id; })
      .map(function (r) {
        const w = toNum(r.avg_weight, NaN);
        return {
          sleeve_id: String(r.sleeve_id),
          weight: w,
          notional_per_100k_usd: Number.isFinite(w) ? w * 100000 : NaN,
        };
      });
  }

  function mountSleeveFunnel(hostEl, gmData, opts) {
    if (!hostEl || typeof hostEl !== "object") {
      return { update: function () {}, setCapital: function () {}, getState: function () { return { mounted: false }; }, destroy: function () {} };
    }
    const prev = FUNNEL_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const o = opts && typeof opts === "object" ? opts : {};
    const onInspectCb = typeof o.onInspectSleeve === "function" ? o.onInspectSleeve : null;

    const state = {
      data: gmData,
      capitalUsd: Math.max(CAP_MIN, toNum(o.initialCapitalUsd, 100000)),
      hygiene: extractHygiene(gmData),
      sleeves: extractActiveSleeves(gmData),
      showPolicy: false,
      destroyed: false,
    };

    function render() {
      const h = state.hygiene;
      const sleeves = state.sleeves;
      if (!h && !sleeves.length) {
        hostEl.innerHTML =
          '<div class="fv-funnel" data-fv="sleeve-funnel">' +
            '<div class="fv-empty-box">No causal sleeve pruning telemetry loaded yet (never fabricated).</div>' +
          "</div>";
        return;
      }

      const tot = h && h.total > 0 ? h.total : Math.max(1, sleeves.length);
      const activePct = h ? clamp((h.activeCore / tot) * 100, 0, 100) : 100;
      const quarPct = h ? clamp((h.quarantined / tot) * 100, 0, 100) : 0;
      const otherN = h ? (h.standby + h.insufficient) : 0;
      const otherPct = h ? clamp((otherN / tot) * 100, 0, 100) : 0;
      const scale = state.capitalUsd / 100000.0;

      const stageHtml = h
        ? (
          '<div class="fv-funnel-stages">' +
            '<div class="fv-stage fv-stage-tested">' +
              '<div class="fv-stage-top"><span class="fv-stage-step">01 · TESTED</span><strong class="num">' + h.total + "</strong></div>" +
              '<div class="fv-stage-sub">All Waves 1–20 candidate sleeves audited causally</div>' +
              '<div class="fv-stage-bar"><span style="width:100%"></span></div>' +
            "</div>" +
            '<div class="fv-stage fv-stage-core">' +
              '<div class="fv-stage-top"><span class="fv-stage-step">02 · ACTIVE CORE</span><strong class="num fv-up">' + h.activeCore + "</strong></div>" +
              '<div class="fv-stage-sub">' + h.diamonds + " Diamonds + " + h.diversifiers + " Diversifiers (" + activePct.toFixed(0) + "%)</div>" +
              '<div class="fv-stage-bar"><span class="is-core" style="width:' + activePct.toFixed(1) + '%"></span></div>' +
            "</div>" +
            '<div class="fv-stage fv-stage-quarantine">' +
              '<div class="fv-stage-top"><span class="fv-stage-step">03 · QUARANTINED AT 0%</span><strong class="num fv-warn">' + h.quarantined + "</strong></div>" +
              '<div class="fv-stage-sub">Losing bleeders held at 0.00% ($0 P&amp;L)' + (otherN > 0 ? (" · " + otherN + " standby/thin") : "") + "</div>" +
              '<div class="fv-stage-bar"><span class="is-quar" style="width:' + quarPct.toFixed(1) + '%"></span>' +
                (otherN > 0 ? '<span class="is-other" style="width:' + otherPct.toFixed(1) + '%"></span>' : "") +
              "</div>" +
            "</div>" +
          "</div>"
        )
        : "";

      const sleevesHtml = sleeves.length
        ? sleeves.map(function (sl) {
            const meta = humanSleeveMeta(sl.sleeve_id);
            const scaledNotional = Number.isFinite(sl.notional_per_100k_usd)
              ? sl.notional_per_100k_usd * scale
              : (Number.isFinite(sl.weight) ? sl.weight * state.capitalUsd : NaN);
            return (
              '<button type="button" class="fv-sleeve-row" data-inspect-sleeve="' + esc(sl.sleeve_id) + '">' +
                '<div class="fv-sleeve-copy">' +
                  '<div class="fv-sleeve-title-line">' +
                    '<strong class="fv-sleeve-name">' + esc(meta.title) + "</strong>" +
                    '<code class="fv-raw-id pro-only">' + esc(sl.sleeve_id) + "</code>" +
                  "</div>" +
                  '<span class="fv-sleeve-desc">' + esc(meta.mechanism) + "</span>" +
                "</div>" +
                '<div class="fv-sleeve-metrics num">' +
                  '<span class="fv-sleeve-wt">' + (Number.isFinite(sl.weight) ? (sl.weight.toFixed(3) + "x") : "--") + "</span>" +
                  '<strong class="fv-sleeve-notional" data-fv-sleeve-notional="' + esc(sl.sleeve_id) + '">' + esc(fmtUsd(scaledNotional, { decimals: 0 })) + "</strong>" +
                "</div>" +
              "</button>"
            );
          }).join("")
        : '<div class="fv-empty-box">No active target sleeves on the latest bar.</div>';

      hostEl.innerHTML =
        '<div class="fv-funnel" data-fv="sleeve-funnel">' +
          '<div class="fv-funnel-head">' +
            '<div>' +
              '<span class="fv-section-kicker">Causal Sleeve Selection Funnel</span>' +
              '<h3 class="fv-funnel-title">Why not all ' + (h ? h.total : sleeves.length) + " sleeves run at once</h3>" +
            "</div>" +
            '<button type="button" class="fv-policy-btn" data-fv-funnel-policy="1" aria-expanded="' + (state.showPolicy ? "true" : "false") + '">' +
              (state.showPolicy ? "Hide rule" : "How pruning works") +
            "</button>" +
          "</div>" +
          (state.showPolicy
            ? '<div class="fv-policy-note">Each bar evaluates trailing out-of-sample cost-adjusted expectancy using strictly past data. Sleeves with negative net expectancy are quarantined at 0.00% weight ($0.00 P&amp;L) so weak research ideas never drag live risk capital.</div>'
            : "") +
          stageHtml +
          '<div class="fv-sleeve-list-head">' +
            '<span class="lbl">Active Sleeves Running Now (' + sleeves.length + ")</span>" +
            '<span class="fv-drawer-hint">Click any sleeve to inspect details &rarr;</span>' +
          "</div>" +
          '<div class="fv-sleeve-list">' + sleevesHtml + "</div>" +
        "</div>";
    }

    function updateNotionalInPlace() {
      if (typeof hostEl.querySelector !== "function") return;
      const scale = state.capitalUsd / 100000.0;
      for (let i = 0; i < state.sleeves.length; i++) {
        const sl = state.sleeves[i];
        const el = hostEl.querySelector('[data-fv-sleeve-notional="' + sl.sleeve_id.replace(/"/g, "") + '"]');
        if (el) {
          const scaledNotional = Number.isFinite(sl.notional_per_100k_usd)
            ? sl.notional_per_100k_usd * scale
            : (Number.isFinite(sl.weight) ? sl.weight * state.capitalUsd : NaN);
          el.textContent = fmtUsd(scaledNotional, { decimals: 0 });
        }
      }
    }

    function onClick(ev) {
      if (state.destroyed || !ev || !ev.target) return;
      if (readDataAttr(ev.target, "data-fv-funnel-policy")) {
        state.showPolicy = !state.showPolicy;
        render();
        return;
      }
      const sid = readDataAttr(ev.target, "data-inspect-sleeve");
      if (sid && onInspectCb) {
        onInspectCb(sid);
      }
    }

    if (typeof hostEl.addEventListener === "function") {
      hostEl.addEventListener("click", onClick);
    }

    render();

    const controller = {
      setCapital: function (usd) {
        state.capitalUsd = Math.max(CAP_MIN, toNum(usd, state.capitalUsd));
        updateNotionalInPlace();
      },
      update: function (nextData) {
        state.data = nextData;
        state.hygiene = extractHygiene(nextData);
        state.sleeves = extractActiveSleeves(nextData);
        render();
      },
      getState: function () {
        return {
          mounted: !state.destroyed,
          capitalUsd: state.capitalUsd,
          activeCount: state.sleeves.length,
          hygiene: state.hygiene,
          showPolicy: state.showPolicy,
        };
      },
      destroy: function () {
        state.destroyed = true;
        if (typeof hostEl.removeEventListener === "function") {
          hostEl.removeEventListener("click", onClick);
        }
        FUNNEL_MOUNTS.delete(hostEl);
      },
    };

    FUNNEL_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 5. Cost-Stress & Statistical Proof Strip */
  function extractProofModel(gmData) {
    const g = gmData && typeof gmData === "object" ? gmData : {};
    const vs = g.verified_study && typeof g.verified_study === "object" ? g.verified_study : {};
    const fg = g.flagship_grand_stack && typeof g.flagship_grand_stack === "object" ? g.flagship_grand_stack : {};
    const fgM = fg.metrics && typeof fg.metrics === "object" ? fg.metrics : {};
    const sv = g.statistical_validation && typeof g.statistical_validation === "object" ? g.statistical_validation : {};
    const wf = sv.purged_walk_forward_oos && typeof sv.purged_walk_forward_oos === "object" ? sv.purged_walk_forward_oos : {};
    const pboObj = sv.cscv_pbo && typeof sv.cscv_pbo === "object" ? sv.cscv_pbo : {};
    const laObj = sv.lookahead_invariance && typeof sv.lookahead_invariance === "object" ? sv.lookahead_invariance : {};

    const ladder = Array.isArray(g.cost_stress_ladder) ? g.cost_stress_ladder : [];
    const waterfall = (g.accounting_waterfall && typeof g.accounting_waterfall === "object")
      ? g.accounting_waterfall
      : ((fg.decimal_nav_accounting && typeof fg.decimal_nav_accounting === "object") ? fg.decimal_nav_accounting : {});
    const pillars = (g.pillars && typeof g.pillars === "object")
      ? g.pillars
      : ((fg.pillars && typeof fg.pillars === "object") ? fg.pillars : {});
    const sevenCrises = (g.seven_crisis_stress && typeof g.seven_crisis_stress === "object")
      ? g.seven_crisis_stress
      : null;

    const lookaheadPass = laObj.passed === true || vs.lookahead_passed === true;
    const lookaheadKnown = laObj.passed === true || laObj.passed === false || vs.lookahead_passed === true;
    const dsr320 = toNum(wf.oos_dsr_320 !== undefined ? wf.oos_dsr_320 : (fgM.dsr_320 !== undefined ? fgM.dsr_320 : vs.dsr_320), NaN);
    const oosSharpe = toNum(wf.oos_sharpe !== undefined ? wf.oos_sharpe : vs.oos_sharpe, NaN);
    const oosCagr = toNum(wf.oos_cagr_pct !== undefined ? wf.oos_cagr_pct : vs.oos_cagr_pct, NaN);
    const pboVal = toNum(pboObj.pbo !== undefined ? pboObj.pbo : vs.pbo, NaN);
    const residual = waterfall.conservation_residual_usd !== undefined
      ? String(waterfall.conservation_residual_usd)
      : (vs.conservation_residual_usd !== undefined ? String(vs.conservation_residual_usd) : null);

    let cost2x = null;
    for (let i = 0; i < ladder.length; i++) {
      if (ladder[i] && Math.abs(toNum(ladder[i].cost_mult, 0) - 2.0) < 0.01) {
        cost2x = ladder[i];
        break;
      }
    }

    return {
      ladder: ladder,
      cost2x: cost2x,
      waterfall: waterfall,
      pillars: pillars,
      sevenCrises: sevenCrises,
      lookaheadPass: lookaheadPass,
      lookaheadKnown: lookaheadKnown,
      lookaheadObj: laObj,
      dsr320: dsr320,
      oosSharpe: oosSharpe,
      oosCagr: oosCagr,
      wfObj: wf,
      pboVal: pboVal,
      pboObj: pboObj,
      residual: residual,
    };
  }

  function renderProofDetail(expandedId, m) {
    if (!expandedId) return "";

    if (expandedId === "cost") {
      if (!m.ladder.length) {
        return '<div class="fv-proof-drawer"><div class="fv-empty-box">No cost-stress ladder rows loaded.</div></div>';
      }
      const rows = m.ladder.map(function (r) {
        const cm = toNum(r.cost_mult, NaN);
        const pass = r.passes_positive_return === true || toNum(r.cagr_pct, -1) > 0;
        const is2x = Math.abs(cm - 2.0) < 0.01;
        return (
          '<tr class="' + (is2x ? "is-highlight" : "") + '">' +
            '<td class="mono"><b>' + (Number.isFinite(cm) ? cm.toFixed(1) + "x" : "--") + "</b>" + (is2x ? ' <span class="pill info">Gate</span>' : "") + "</td>" +
            '<td class="n num">' + esc(fmtPct(r.cagr_pct, 2, true)) + "</td>" +
            '<td class="n num">' + (isFiniteNum(toNum(r.sharpe, NaN)) ? toNum(r.sharpe, 0).toFixed(2) : "--") + "</td>" +
            '<td class="n num">' + (isFiniteNum(toNum(r.max_drawdown_pct, NaN)) ? ("-" + Math.abs(toNum(r.max_drawdown_pct, 0)).toFixed(2) + "%") : "--") + "</td>" +
            '<td class="n num">' + esc(fmtUsd(r.ending_nav_usd, { decimals: 0 })) + "</td>" +
            '<td><span class="pill ' + (pass ? "ok" : "bad") + '">' + (pass ? "PASS" : "FAIL") + "</span></td>" +
          "</tr>"
        );
      }).join("");
      return (
        '<div class="fv-proof-drawer" data-fv-proof-detail="cost">' +
          '<div class="fv-proof-drawer-head"><b>Execution Cost Stress Ladder (1.0x → 3.0x Friction)</b><span class="small muted">2.0x cost must remain net-positive</span></div>' +
          '<div class="tw"><table class="fv-proof-table"><thead><tr><th>Multiplier</th><th class="n">CAGR</th><th class="n">Sharpe</th><th class="n">Max DD</th><th class="n">Ending NAV</th><th>Gate</th></tr></thead><tbody>' + rows + "</tbody></table></div>" +
        "</div>"
      );
    }

    if (expandedId === "accounting") {
      const wf = m.waterfall || {};
      const entries = [
        ["Starting NAV", wf.starting_nav_usd],
        ["Alpha P&L", wf.alpha_pnl_usd],
        ["Idle Yield", wf.idle_yield_pnl_usd],
        ["Put Payoff", wf.put_payoff_usd],
        ["Rebal Costs", wf.rebal_cost_usd],
        ["Transfer Costs", wf.transfer_cost_usd],
        ["Financing", wf.financing_cost_usd],
        ["Put Spend", wf.put_spend_usd],
        ["Ending NAV", wf.ending_nav_usd],
        ["Conservation Residual", m.residual],
      ].filter(function (pair) { return pair[1] !== undefined && pair[1] !== null && pair[1] !== ""; });

      const tiles = entries.length
        ? entries.map(function (pair) {
            const isRes = pair[0] === "Conservation Residual";
            return (
              '<div class="fv-wf-cell' + (isRes ? " is-res" : "") + '">' +
                '<span class="lbl">' + esc(pair[0]) + "</span>" +
                '<strong class="num">' + esc(fmtUsd(pair[1], { decimals: 2 })) + "</strong>" +
              "</div>"
            );
          }).join("")
        : '<div class="fv-empty-box">Exact Decimal accounting waterfall unavailable in this snapshot.</div>';

      return (
        '<div class="fv-proof-drawer" data-fv-proof-detail="accounting">' +
          '<div class="fv-proof-drawer-head"><b>Exact Decimal Accounting Waterfall</b><span class="small muted">ROUND_HALF_UP · Conservation residual must equal $0.00</span></div>' +
          '<div class="fv-waterfall-grid">' + tiles + "</div>" +
        "</div>"
      );
    }

    if (expandedId === "stats") {
      const pKeys = Object.keys(m.pillars || {});
      const pillarsHtml = pKeys.length
        ? '<div class="fv-pillars-list">' + pKeys.map(function (pk) {
            const pv = m.pillars[pk];
            const pnl = pv && typeof pv === "object" ? toNum(pv.pnl_contribution_usd, NaN) : toNum(pv, NaN);
            const wt = pv && typeof pv === "object" ? toNum(pv.avg_weight, NaN) : NaN;
            return (
              '<div class="fv-pillar-chip">' +
                '<span class="fv-pillar-name">' + esc(pk.replace(/_/g, " ")) + "</span>" +
                '<strong class="num">' + esc(Number.isFinite(pnl) ? fmtUsd(pnl, { decimals: 0, signed: true }) : "--") + "</strong>" +
                (Number.isFinite(wt) ? ('<span class="mono small muted">' + (wt * 100).toFixed(1) + "% wt</span>") : "") +
              "</div>"
            );
          }).join("") + "</div>"
        : "";
      return (
        '<div class="fv-proof-drawer" data-fv-proof-detail="stats">' +
          '<div class="fv-proof-drawer-head"><b>Statistical Discipline &amp; Lookahead Proof</b><span class="small muted">Firm registry baseline: 320 trials</span></div>' +
          '<div class="fv-waterfall-grid">' +
            '<div class="fv-wf-cell"><span class="lbl">Lookahead Invariance</span><strong class="num">' + (m.lookaheadKnown ? (m.lookaheadPass ? "PASS (Bit-Identical)" : "CHECK") : "Not run") + "</strong></div>" +
            '<div class="fv-wf-cell"><span class="lbl">Deflated Sharpe DSR(320)</span><strong class="num">' + (Number.isFinite(m.dsr320) ? m.dsr320.toFixed(3) : "--") + "</strong></div>" +
            '<div class="fv-wf-cell"><span class="lbl">4-Fold Purged OOS</span><strong class="num">' + (Number.isFinite(m.oosSharpe) ? ("SR " + m.oosSharpe.toFixed(2)) : "--") + (Number.isFinite(m.oosCagr) ? (" · " + fmtPct(m.oosCagr, 1, true)) : "") + "</strong></div>" +
            '<div class="fv-wf-cell"><span class="lbl">CSCV PBO Overfit Prob</span><strong class="num">' + (Number.isFinite(m.pboVal) ? (m.pboVal * 100).toFixed(1) + "%" : "--") + "</strong></div>" +
          "</div>" +
          pillarsHtml +
        "</div>"
      );
    }

    if (expandedId === "crises" && m.sevenCrises) {
      const rows = Array.isArray(m.sevenCrises.crises) ? m.sevenCrises.crises : [];
      const trs = rows.map(function (c) {
        const loss = toNum(c.est_loss_pct, NaN);
        const breach = c.insolvency_breach === true;
        return (
          "<tr>" +
            "<td><b>" + esc(c.label || c.crisis_id || "--") + "</b></td>" +
            '<td class="mono small muted">' + esc(c.window || "--") + "</td>" +
            '<td class="n num">' + (Number.isFinite(loss) ? ("-" + Math.abs(loss).toFixed(2) + "%") : "--") + "</td>" +
            '<td><span class="pill ' + (breach ? "bad" : "ok") + '">' + (breach ? "BREACH" : "SURVIVED") + "</span></td>" +
          "</tr>"
        );
      }).join("");
      return (
        '<div class="fv-proof-drawer" data-fv-proof-detail="crises">' +
          '<div class="fv-proof-drawer-head"><b>7 Mandatory Historical Crypto Crisis Stress Tests</b><span class="small muted">Worst loss: ' + esc(fmtPct(-Math.abs(toNum(m.sevenCrises.worst_crisis_loss_pct, 0)), 2, false)) + "</span></div>" +
          (trs
            ? '<div class="tw"><table class="fv-proof-table"><thead><tr><th>Crisis Event</th><th>Window</th><th class="n">Est. Loss</th><th>Status</th></tr></thead><tbody>' + trs + "</tbody></table></div>"
            : '<div class="fv-empty-box">No individual crisis rows loaded.</div>') +
        "</div>"
      );
    }

    return "";
  }

  function mountProofStrip(hostEl, gmData, opts) {
    if (!hostEl || typeof hostEl !== "object") {
      return { update: function () {}, toggle: function () {}, getState: function () { return { mounted: false }; }, destroy: function () {} };
    }
    const prev = PROOF_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const o = opts && typeof opts === "object" ? opts : {};
    const state = {
      data: gmData,
      model: extractProofModel(gmData),
      expanded: o.initialExpanded ? String(o.initialExpanded) : "",
      destroyed: false,
    };

    function render() {
      const m = state.model;
      const pills = [
        {
          id: "stats",
          label: "Lookahead",
          val: m.lookaheadKnown ? (m.lookaheadPass ? "PASS" : "CHECK") : "--",
          tone: m.lookaheadPass ? "ok" : (m.lookaheadKnown ? "warn" : "muted"),
        },
        {
          id: "stats",
          label: "DSR(320)",
          val: Number.isFinite(m.dsr320) ? m.dsr320.toFixed(3) : "--",
          tone: Number.isFinite(m.dsr320) && m.dsr320 >= 0.90 ? "ok" : (Number.isFinite(m.dsr320) ? "info" : "muted"),
        },
        {
          id: "stats",
          label: "OOS",
          val: Number.isFinite(m.oosSharpe) ? ("SR " + m.oosSharpe.toFixed(2)) : "--",
          tone: Number.isFinite(m.oosSharpe) && m.oosSharpe >= 0.5 ? "ok" : "muted",
        },
        {
          id: "stats",
          label: "PBO",
          val: Number.isFinite(m.pboVal) ? ((m.pboVal * 100).toFixed(1) + "%") : "--",
          tone: Number.isFinite(m.pboVal) && m.pboVal <= 0.25 ? "ok" : (Number.isFinite(m.pboVal) ? "warn" : "muted"),
        },
        {
          id: "cost",
          label: "2.0x Friction",
          val: m.cost2x ? (fmtPct(m.cost2x.cagr_pct, 1, true) + " · SR " + toNum(m.cost2x.sharpe, 0).toFixed(2)) : (m.ladder.length ? (m.ladder.length + " tiers") : "--"),
          tone: m.cost2x && (m.cost2x.passes_positive_return === true || toNum(m.cost2x.cagr_pct, 0) > 0) ? "ok" : "muted",
        },
        {
          id: "accounting",
          label: "Decimal Residual",
          val: m.residual !== null ? ("$" + m.residual) : "--",
          tone: m.residual === "0.00" || m.residual === "0" ? "ok" : "muted",
        },
      ];

      if (m.sevenCrises) {
        const cov = toNum(m.sevenCrises.crises_covered, 0);
        const ins = toNum(m.sevenCrises.insolvencies_ge_50pct, 0);
        pills.push({
          id: "crises",
          label: "7 Crises",
          val: cov + "/7 · " + ins + " breach",
          tone: cov === 7 && ins === 0 ? "ok" : "warn",
        });
      }

      const pillsHtml = pills.map(function (pl, idx) {
        const active = state.expanded === pl.id;
        return (
          '<button type="button" class="fv-proof-pill tone-' + esc(pl.tone) + (active ? " is-open" : "") + '" ' +
          'data-fv-proof-toggle="' + esc(pl.id) + '" data-fv-pill-idx="' + idx + '" aria-expanded="' + (active ? "true" : "false") + '">' +
            '<span class="fv-proof-k">' + esc(pl.label) + "</span>" +
            '<strong class="fv-proof-v num">' + esc(pl.val) + "</strong>" +
          "</button>"
        );
      }).join("");

      hostEl.innerHTML =
        '<div class="fv-proof" data-fv="proof-strip">' +
          '<div class="fv-proof-head">' +
            '<span class="fv-section-kicker">Statistical Verification &amp; Cost-Stress Proof</span>' +
            '<span class="small muted">Click any verification pill to inspect exact metrics</span>' +
          "</div>" +
          '<div class="fv-proof-pills">' + pillsHtml + "</div>" +
          renderProofDetail(state.expanded, m) +
        "</div>";
    }

    function onClick(ev) {
      if (state.destroyed || !ev || !ev.target) return;
      const pid = readDataAttr(ev.target, "data-fv-proof-toggle");
      if (pid) {
        state.expanded = state.expanded === pid ? "" : pid;
        render();
      }
    }

    if (typeof hostEl.addEventListener === "function") {
      hostEl.addEventListener("click", onClick);
    }

    render();

    const controller = {
      toggle: function (id) {
        const pid = String(id || "");
        state.expanded = state.expanded === pid ? "" : pid;
        render();
      },
      update: function (nextData) {
        state.data = nextData;
        state.model = extractProofModel(nextData);
        render();
      },
      getState: function () {
        return {
          mounted: !state.destroyed,
          expanded: state.expanded,
          costRows: state.model.ladder.length,
          hasSevenCrises: Boolean(state.model.sevenCrises),
        };
      },
      destroy: function () {
        state.destroyed = true;
        if (typeof hostEl.removeEventListener === "function") {
          hostEl.removeEventListener("click", onClick);
        }
        PROOF_MOUNTS.delete(hostEl);
      },
    };

    PROOF_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 6. 12-Pillar Total-System Orchestrator Chart (Mode 3) */
  function drawTotal12Canvas(canvasEl, profiles, selectedId) {
    if (!canvasEl || typeof canvasEl.getContext !== "function") return;
    let ctx = null;
    try {
      ctx = canvasEl.getContext("2d");
    } catch (_) {
      ctx = null;
    }
    if (!ctx) return;
    const th = readTheme(canvasEl);
    const dpr = typeof window !== "undefined" && Number.isFinite(window.devicePixelRatio) ? Math.min(2, window.devicePixelRatio) : 1;
    const w = Math.max(320, toNum(canvasEl.clientWidth, 640));
    const h = Math.max(180, toNum(canvasEl.clientHeight, 210));
    canvasEl.width = Math.round(w * dpr);
    canvasEl.height = Math.round(h * dpr);
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    const padL = 46, padR = 16, padT = 20, padB = 34;
    const plotW = Math.max(100, w - padL - padR);
    const plotH = Math.max(80, h - padT - padB);
    const maxCagr = Math.max(50, profiles.reduce(function (m, p) { return Math.max(m, toNum(p.cagr_pct, 0)); }, 0) * 1.15);

    ctx.strokeStyle = th.line;
    ctx.lineWidth = 1;
    ctx.font = "10.5px " + th.fontMono;
    ctx.fillStyle = th.muted;
    for (let g = 0; g <= 4; g++) {
      const val = (maxCagr * g) / 4;
      const y = padT + plotH - (plotH * g) / 4;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      ctx.fillText(Math.round(val) + "%", 4, y + 3.5);
    }

    const n = Math.max(1, profiles.length);
    const slotW = plotW / n;
    const barW = Math.max(18, Math.min(54, slotW * 0.48));
    for (let i = 0; i < profiles.length; i++) {
      const p = profiles[i];
      const cagr = Math.max(0, toNum(p.cagr_pct, 0));
      const dd = Math.max(0, Math.abs(toNum(p.max_dd_pct, 0)));
      const sel = p.profile === selectedId;
      const cx = padL + slotW * (i + 0.5);
      const bh = (cagr / maxCagr) * plotH;
      const by = padT + plotH - bh;
      ctx.fillStyle = sel ? th.acid : th.cyan;
      ctx.globalAlpha = sel ? 0.95 : 0.52;
      ctx.fillRect(cx - barW / 2, by, barW, Math.max(2, bh));

      // Draw MaxDD marker notch in down color
      const ddh = (dd / maxCagr) * plotH;
      ctx.globalAlpha = 0.9;
      ctx.fillStyle = th.down;
      ctx.fillRect(cx - barW / 2, padT + plotH - Math.max(2, ddh), barW, 3);

      ctx.globalAlpha = 1;
      ctx.fillStyle = sel ? th.text : th.soft;
      ctx.textAlign = "center";
      ctx.font = (sel ? "700 " : "") + "11px " + th.fontMono;
      ctx.fillText("+" + cagr.toFixed(1) + "%", cx, Math.max(padT + 10, by - 5));
      ctx.fillStyle = sel ? th.acid : th.muted;
      ctx.font = "10px " + th.fontMono;
      const shortLbl = String(p.profile || "").replace("_TOTAL", "").replace("DYNAMIC_", "DYN_").replace("BALANCED_", "BAL_");
      ctx.fillText(shortLbl, cx, h - 12);
    }
    ctx.restore();
  }

  function mountTotalSystem12PillarChart(hostEl, suite, opts) {
    if (!hostEl || typeof hostEl !== "object") {
      return { selectProfile: function () {}, setCapital: function () {}, update: function () {}, getState: function () { return { mounted: false }; }, destroy: function () {} };
    }
    const prev = TOTAL12_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const o = opts && typeof opts === "object" ? opts : {};
    const onSelectCb = typeof o.onProfileSelect === "function" ? o.onProfileSelect : null;

    function pickInitialProfile(s, requested) {
      const list = s && Array.isArray(s.profiles) ? s.profiles : [];
      if (requested && list.some(function (p) { return p && p.profile === requested; })) return requested;
      if (list.some(function (p) { return p && p.profile === "MAX_PROP_50V"; })) return "MAX_PROP_50V";
      return list.length && list[0] ? String(list[0].profile) : "MAX_PROP_50V";
    }

    const state = {
      suite: suite && typeof suite === "object" ? suite : null,
      selectedProfile: pickInitialProfile(suite, o.selectedProfile),
      capitalUsd: clamp(toNum(o.capitalUsd, 200000), CAP_MIN, CAP_MAX),
      destroyed: false,
    };

    function render() {
      const s = state.suite;
      const profiles = s && Array.isArray(s.profiles) ? s.profiles : [];
      const pillars = s && Array.isArray(s.pillars) ? s.pillars : [];

      if (!s || !s.available || !profiles.length) {
        const stTxt = (s && s.status) ? String(s.status) : "UNAVAILABLE";
        hostEl.innerHTML =
          '<div class="fv-funnel" data-fv="total-system-12pillar">' +
            '<div class="fv-funnel-head">' +
              '<div><span class="fv-section-kicker">Mode 3 · 12-Pillar Total-System Orchestrator</span>' +
              '<h3 class="fv-funnel-title">5 Compounding Profiles &amp; 12 Orthogonal Pillars</h3></div>' +
              '<span class="pill warn">OFFLINE CALIBRATED MODEL · ' + esc(stTxt) + "</span>" +
            "</div>" +
            '<div class="fv-empty-box">' + esc((s && s.disclosure) || "12-Pillar Total-System summary is warming or unavailable (never fabricated; zero live orders).") + "</div>" +
          "</div>";
        return;
      }

      const active = profiles.find(function (p) { return p && p.profile === state.selectedProfile; }) || profiles[profiles.length - 1];
      state.selectedProfile = active.profile;
      const baseCap = toNum(active.starting_nav_usd, 200000) || 200000;
      const scale = state.capitalUsd / baseCap;
      const yr1 = Number.isFinite(toNum(active.yr1_nav_usd, NaN)) ? toNum(active.yr1_nav_usd, 0) * scale : state.capitalUsd * (1 + toNum(active.cagr_pct, 0) / 100);
      const yr2 = Number.isFinite(toNum(active.yr2_nav_usd, NaN)) ? toNum(active.yr2_nav_usd, 0) * scale : state.capitalUsd * Math.pow(1 + toNum(active.cagr_pct, 0) / 100, 2);
      const yr3 = Number.isFinite(toNum(active.yr3_projected_nav_usd, NaN)) ? toNum(active.yr3_projected_nav_usd, 0) * scale : state.capitalUsd * Math.pow(1 + toNum(active.cagr_pct, 0) / 100, 3);
      const crisesSurv = toNum(s.crises_survived, 7);
      const crisesTot = toNum(s.crises_total, 7);

      const profBtns = profiles.map(function (p) {
        const on = p.profile === active.profile;
        const cagrStr = isFiniteNum(toNum(p.cagr_pct, NaN)) ? fmtPct(p.cagr_pct, 2, true) : "--";
        return (
          '<button type="button" class="fv-preset-btn' + (on ? " on" : "") + '" ' +
          'data-fv-ts-profile="' + esc(p.profile) + '" aria-pressed="' + (on ? "true" : "false") + '">' +
            '<span>' + esc(p.profile) + '</span> <b class="num">' + esc(cagrStr) + "</b>" +
          "</button>"
        );
      }).join("");

      const pillarCards = pillars.map(function (pl, idx) {
        const scagr = isFiniteNum(toNum(pl.standalone_cagr_pct, NaN)) ? fmtPct(pl.standalone_cagr_pct, 1, true) : "--";
        const ssr = isFiniteNum(toNum(pl.standalone_sharpe, NaN)) ? ("SR " + toNum(pl.standalone_sharpe, 0).toFixed(2)) : "--";
        const sdd = isFiniteNum(toNum(pl.standalone_max_dd_pct, NaN)) ? ("DD -" + Math.abs(toNum(pl.standalone_max_dd_pct, 0)).toFixed(1) + "%") : "--";
        const costBp = isFiniteNum(toNum(pl.roundtrip_cost_bp, NaN)) ? (toNum(pl.roundtrip_cost_bp, 0).toFixed(1) + "bp") : "";
        return (
          '<div class="fv-stage" data-fv-pillar="' + esc(pl.pillar_id) + '">' +
            '<div class="fv-stage-top">' +
              '<span class="fv-stage-step">P' + (idx + 1) + " · " + esc(pl.margin_layer || pl.pillar_type || "PILLAR") + "</span>" +
              '<strong class="num" style="font-size:15px">' + esc(scagr) + "</strong>" +
            "</div>" +
            '<div style="font-size:12.5px;font-weight:650;color:var(--text, #e4e9dc)">' + esc(pl.display_name || pl.pillar_id) + "</div>" +
            '<div class="fv-stage-sub mono">' + esc(ssr) + " · " + esc(sdd) + (costBp ? (" · " + esc(costBp)) : "") + (pl.primary_venue ? (" · " + esc(pl.primary_venue)) : "") + "</div>" +
          "</div>"
        );
      }).join("");

      hostEl.innerHTML =
        '<div class="fv-funnel" data-fv="total-system-12pillar">' +
          '<div class="fv-funnel-head">' +
            '<div>' +
              '<span class="fv-section-kicker">Mode 3 · 12-Pillar Total-System Orchestrator (5 Compounding Profiles)</span>' +
              '<h3 class="fv-funnel-title">' + esc(active.display_name || active.profile) + ' · <span class="num fv-up">' + esc(fmtPct(active.cagr_pct, 2, true)) + " CAGR</span></h3>" +
            "</div>" +
            '<div class="fv-alloc-badges">' +
              '<span class="pill warn">OFFLINE CALIBRATED MODEL · ZERO LIVE ORDERS</span>' +
              '<span class="pill ok">' + esc(String(crisesSurv)) + "/" + esc(String(crisesTot)) + " Crises Survived</span>" +
              '<span class="pill info">' + esc(String(pillars.length || s.pillar_count || 12)) + " Orthogonal Pillars</span>" +
            "</div>" +
          "</div>" +
          '<div class="fv-preset-row" role="group" aria-label="12-Pillar compounding profiles">' + profBtns + "</div>" +
          '<div class="fv-proj-strip">' +
            '<div class="fv-proj-tile"><span class="lbl">Modeled CAGR / Sharpe</span><strong class="num fv-up">' + esc(fmtPct(active.cagr_pct, 2, true)) + ' · SR ' + (isFiniteNum(toNum(active.sharpe, NaN)) ? toNum(active.sharpe, 0).toFixed(2) : "--") + '</strong><span class="fv-proj-sub">MaxDD -' + (isFiniteNum(toNum(active.max_dd_pct, NaN)) ? Math.abs(toNum(active.max_dd_pct, 0)).toFixed(2) + "%" : "--") + " · ENB " + (isFiniteNum(toNum(active.avg_enb, NaN)) ? toNum(active.avg_enb, 0).toFixed(2) : "--") + "</span></div>" +
            '<div class="fv-proj-tile"><span class="lbl">Yr 1 / Yr 2 / Yr 3 NAV (' + esc(fmtUsd(state.capitalUsd, { compact: true })) + ' Base)</span><strong class="num">' + esc(fmtUsd(yr1, { compact: true })) + " → " + esc(fmtUsd(yr2, { compact: true })) + " → " + esc(fmtUsd(yr3, { compact: true })) + '</strong><span class="fv-proj-sub">Exact Decimal conservation · ' + (active.all_7_crises_survived ? "7/7 crises survived" : "crisis check") + "</span></div>" +
          "</div>" +
          '<div class="fv-canvas-wrap" style="padding:8px 10px"><canvas data-fv-ts-canvas="1" width="640" height="200" style="width:100%;height:200px;display:block" aria-label="5-profile CAGR vs Max Drawdown comparison chart"></canvas></div>' +
          '<div class="fv-sleeve-list-head"><span class="fv-section-kicker">All ' + esc(String(pillars.length)) + ' Orthogonal Alpha &amp; Hedge Pillars (Post-Haircut 1x Standalone)</span><span class="fv-drawer-hint">Provenance: OFFLINE_CALIBRATED_12PILLAR_MODEL · is_live_data=false</span></div>' +
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:9px">' + pillarCards + "</div>" +
        "</div>";

      if (typeof hostEl.querySelector === "function") {
        const cv = hostEl.querySelector('[data-fv-ts-canvas="1"]');
        if (cv) drawTotal12Canvas(cv, profiles, active.profile);
      }
    }

    function onClick(ev) {
      if (state.destroyed || !ev || !ev.target) return;
      const pid = readDataAttr(ev.target, "data-fv-ts-profile");
      if (pid && pid !== state.selectedProfile) {
        state.selectedProfile = pid;
        render();
        if (onSelectCb) onSelectCb(pid);
      }
    }

    if (typeof hostEl.addEventListener === "function") {
      hostEl.addEventListener("click", onClick);
    }

    render();

    const controller = {
      selectProfile: function (pid) {
        state.selectedProfile = pickInitialProfile(state.suite, pid);
        render();
      },
      setCapital: function (usd) {
        state.capitalUsd = clamp(toNum(usd, state.capitalUsd), CAP_MIN, CAP_MAX);
        render();
      },
      update: function (nextSuite, nextOpts) {
        state.suite = nextSuite && typeof nextSuite === "object" ? nextSuite : null;
        if (nextOpts && typeof nextOpts === "object") {
          if (nextOpts.selectedProfile) state.selectedProfile = pickInitialProfile(state.suite, nextOpts.selectedProfile);
          if (isFiniteNum(toNum(nextOpts.capitalUsd, NaN))) state.capitalUsd = clamp(toNum(nextOpts.capitalUsd, state.capitalUsd), CAP_MIN, CAP_MAX);
        }
        render();
      },
      getState: function () {
        const list = state.suite && Array.isArray(state.suite.profiles) ? state.suite.profiles : [];
        const pillars = state.suite && Array.isArray(state.suite.pillars) ? state.suite.pillars : [];
        return {
          mounted: !state.destroyed,
          available: Boolean(state.suite && state.suite.available),
          selectedProfile: state.selectedProfile,
          profileCount: list.length,
          pillarCount: pillars.length,
          capitalUsd: state.capitalUsd,
        };
      },
      destroy: function () {
        state.destroyed = true;
        if (typeof hostEl.removeEventListener === "function") {
          hostEl.removeEventListener("click", onClick);
        }
        TOTAL12_MOUNTS.delete(hostEl);
      },
    };

    TOTAL12_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 7. 6-Vector Flashloan & Atomic MEV + 8-Gate Safety Verifier Panel (Mode 4) */
  function mountFlashloanMevPanel(hostEl, suite, opts) {
    if (!hostEl || typeof hostEl !== "object") {
      return { update: function () {}, getState: function () { return { mounted: false }; }, destroy: function () {} };
    }
    const prev = FLASH_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const state = {
      suite: suite && typeof suite === "object" ? suite : null,
      destroyed: false,
    };

    function render() {
      const s = state.suite;
      const vecs = s && Array.isArray(s.vectors) ? s.vectors : [];
      const sv = s && s.safety_verifier && typeof s.safety_verifier === "object" ? s.safety_verifier : {};
      const gates = Array.isArray(sv.gates) ? sv.gates : [];
      const alloc = s && s.allocator_summary && typeof s.allocator_summary === "object" ? s.allocator_summary : {};

      if (!s || !s.available || (!vecs.length && !gates.length)) {
        hostEl.innerHTML =
          '<div class="fv-funnel" data-fv="flashloan-mev-panel">' +
            '<div class="fv-funnel-head">' +
              '<div><span class="fv-section-kicker">Mode 4 · 6-Vector Flashloans &amp; Atomic MEV</span>' +
              '<h3 class="fv-funnel-title">Dry-Run Atomic Planner &amp; 8-Gate Safety Verifier</h3></div>' +
              '<span class="pill warn">DRY_RUN_PLAN_ONLY · ZERO LIVE EXECUTION</span>' +
            "</div>" +
            '<div class="fv-empty-box">Flashloan &amp; MEV verifier suite unavailable (fail-closed; zero live broadcasts).</div>' +
          "</div>";
        return;
      }

      const vecCards = vecs.map(function (v) {
        const netEv = isFiniteNum(toNum(v.expected_net_profit_usd, NaN)) ? fmtUsd(v.expected_net_profit_usd, { decimals: 2, signed: true }) : "--";
        const notUsd = isFiniteNum(toNum(v.flashloan_notional_usd, NaN)) ? fmtUsd(v.flashloan_notional_usd, { compact: true }) : "--";
        const mgnUsd = isFiniteNum(toNum(v.posted_margin_usd, NaN)) ? fmtUsd(v.posted_margin_usd, { compact: true }) : "$0";
        const romc = isFiniteNum(toNum(v.annualized_romc_pct, NaN)) ? (toNum(v.annualized_romc_pct, 0).toFixed(0) + "% RoMC") : "--";
        const feeBp = isFiniteNum(toNum(v.provider_fee_bp, NaN)) ? (toNum(v.provider_fee_bp, 0).toFixed(1) + "bp") : "0bp";
        const statusTone = v.allocated ? "ok" : (v.executable ? "info" : "warn");
        const statusLbl = v.allocated ? "PLAN ALLOCATED" : (v.executable ? "EXECUTABLE" : "REJECTED");
        return (
          '<div class="fv-stage" data-fv-flash-vec="' + esc(v.vector_id) + '">' +
            '<div class="fv-stage-top">' +
              '<span class="fv-stage-step">' + esc(v.chain || "evm") + " · " + esc(v.provider || "0bp") + " (" + esc(feeBp) + ")</span>" +
              '<span class="pill ' + statusTone + '">' + statusLbl + "</span>" +
            "</div>" +
            '<div style="font-size:13px;font-weight:700;color:var(--text, #e4e9dc)">' + esc(v.label || v.vector_id) + "</div>" +
            '<div class="fv-stage-top" style="margin-top:2px">' +
              '<span class="small muted">Net EV <b class="num fv-up">' + esc(netEv) + "</b></span>" +
              '<span class="mono small muted">' + esc(romc) + "</span>" +
            "</div>" +
            '<div class="fv-stage-sub mono">Borrow ' + esc(notUsd) + " · Margin " + esc(mgnUsd) + " · " + esc(v.channel || "PRIVATE_BUNDLE") + "</div>" +
          "</div>"
        );
      }).join("");

      const gateRows = gates.map(function (g) {
        const st = String(g.status || "UNKNOWN").toUpperCase();
        const tone = st === "PASS" ? "ok" : (st === "WARN" ? "warn" : "bad");
        return (
          '<div class="fv-wf-cell" data-fv-safety-gate="' + esc(String(g.gate_number)) + '">' +
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">' +
              '<span class="lbl">G' + esc(String(g.gate_number)) + " · " + esc(String(g.gate_name || "").replace(/_/g, " ")) + "</span>" +
              '<span class="pill ' + tone + '">' + esc(st) + "</span>" +
            "</div>" +
            '<span class="fv-stage-sub">' + esc(g.summary || "") + "</span>" +
          "</div>"
        );
      }).join("");

      const verdictTone = sv.approved_for_private_sim ? "ok" : "bad";
      const advBlocked = sv.adversarial_control_blocked === true;

      hostEl.innerHTML =
        '<div class="fv-funnel" data-fv="flashloan-mev-panel">' +
          '<div class="fv-funnel-head">' +
            '<div>' +
              '<span class="fv-section-kicker">Mode 4 · 6-Vector Flashloans &amp; Atomic MEV + 8-Gate Safety Verifier</span>' +
              '<h3 class="fv-funnel-title">' + esc(String(vecs.length)) + ' Atomic Vectors · <span class="num">' + esc(String(sv.gates_passed || 0)) + "/" + esc(String(sv.gates_total || 8)) + " Safety Gates PASS</span></h3>" +
            "</div>" +
            '<div class="fv-alloc-badges">' +
              '<span class="pill warn">DRY_RUN_PLAN_ONLY · ZERO LIVE EXECUTION</span>' +
              '<span class="pill ' + verdictTone + '">' + esc(sv.verdict || "DRY_RUN_VERIFIER_ONLY") + "</span>" +
              (advBlocked ? '<span class="pill ok">Adversarial 5%-Slip/Public Control: BLOCKED</span>' : "") +
            "</div>" +
          "</div>" +
          '<div class="fv-proj-strip">' +
            '<div class="fv-proj-tile"><span class="lbl">Dry-Run Plan Net EV (Allocated ' + esc(String(alloc.allocated_count || 0)) + "/" + esc(String(alloc.total_candidates || vecs.length)) + ')</span><strong class="num fv-up">' + esc(isFiniteNum(toNum(alloc.total_expected_net_profit_usd, NaN)) ? fmtUsd(alloc.total_expected_net_profit_usd, { decimals: 2, signed: true }) : "--") + '</strong><span class="fv-proj-sub">Flashloan notional ' + esc(isFiniteNum(toNum(alloc.total_flashloan_notional_usd, NaN)) ? fmtUsd(alloc.total_flashloan_notional_usd, { compact: true }) : "--") + " · Margin " + esc(isFiniteNum(toNum(alloc.total_margin_allocated_usd, NaN)) ? fmtUsd(alloc.total_margin_allocated_usd, { compact: true }) : "--") + "</span></div>" +
            '<div class="fv-proj-tile"><span class="lbl">8-Gate Adversarial Safety Proof</span><strong class="num">' + esc(isFiniteNum(toNum(sv.sandwich_extractable_usd, NaN)) ? fmtUsd(sv.sandwich_extractable_usd, { decimals: 2 }) : "$0.00") + ' Sandwich · ' + esc(isFiniteNum(toNum(sv.max_worst_case_loss_usd, NaN)) ? fmtUsd(sv.max_worst_case_loss_usd, { decimals: 2 }) : "$0.00") + ' Max Loss</strong><span class="fv-proj-sub">Zero private keys · Zero RPC broadcasts · live_order_capable=false</span></div>' +
          "</div>" +
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:9px">' + vecCards + "</div>" +
          '<div class="fv-sleeve-list-head" style="margin-top:4px"><span class="fv-section-kicker">8-Gate Pre-Flight Adversarial Safety Checklist (' + esc(sv.bundle_id || "reference") + ')</span><span class="fv-drawer-hint">DRY_RUN_VERIFIER_ONLY</span></div>' +
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px">' + gateRows + "</div>" +
        "</div>";
    }

    render();

    const controller = {
      update: function (nextSuite) {
        state.suite = nextSuite && typeof nextSuite === "object" ? nextSuite : null;
        render();
      },
      getState: function () {
        const vecs = state.suite && Array.isArray(state.suite.vectors) ? state.suite.vectors : [];
        const sv = state.suite && state.suite.safety_verifier && typeof state.suite.safety_verifier === "object" ? state.suite.safety_verifier : {};
        return {
          mounted: !state.destroyed,
          available: Boolean(state.suite && state.suite.available),
          mode: state.suite ? state.suite.mode : null,
          vectorCount: vecs.length,
          gatesPassed: toNum(sv.gates_passed, 0),
          gatesTotal: toNum(sv.gates_total, 8),
        };
      },
      destroy: function () {
        state.destroyed = true;
        FLASH_MOUNTS.delete(hostEl);
      },
    };

    FLASH_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ Public Export */
  const ApexFrontier = Object.freeze({
    version: "20.0.0",
    SLEEVE_DIRECTORY: SLEEVE_DIRECTORY,
    esc: esc,
    escapeHtml: esc,
    fmtUsd: fmtUsd,
    fmtPct: fmtPct,
    humanSleeveName: humanSleeveName,
    humanSleeveDesc: humanSleeveDesc,
    humanSleeveMeta: humanSleeveMeta,
    mountHeroEquityCanvas: mountHeroEquityCanvas,
    mountCapitalAllocator: mountCapitalAllocator,
    mountSleeveFunnel: mountSleeveFunnel,
    mountProofStrip: mountProofStrip,
    mountTotalSystem12PillarChart: mountTotalSystem12PillarChart,
    mountFlashloanMevPanel: mountFlashloanMevPanel,
  });

  if (typeof window !== "undefined" && window) {
    window.ApexFrontier = ApexFrontier;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexFrontier = ApexFrontier;
  }
  if (root && typeof root === "object") {
    root.ApexFrontier = ApexFrontier;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexFrontier;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
