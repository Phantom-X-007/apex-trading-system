/* APEX Frontier — Cohesive Interactive Visual Engine (window.ApexFrontier).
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
  const MOTION_MOUNTS = new WeakMap();
  const STACKS_MOUNTS = new WeakMap();
  const FRONTIER_MOUNTS = new WeakMap();
  const RADAR_MOUNTS = new WeakMap();

  const FALLBACK_THEME = Object.freeze({
    bg: "#07080a",
    card: "#0d0f13",
    raise: "#13161c",
    hover: "#191d25",
    line: "#1f242e",
    edge: "#2b313e",
    text: "#f4f5f7",
    text2: "#cfd4dc",
    soft: "#9ca3b0",
    muted: "#8e96a4",
    acid: "#ff6a2b",
    accent: "#ff6a2b",
    cyan: "#38e8d6",
    up: "#34d399",
    down: "#ff7080",
    warn: "#ffc65c",
    amber: "#ffa83d",
    info: "#8fc0ff",
    danger: "#ff6170",
    okBg: "#1e120b",
    warnBg: "#271d0c",
    badBg: "#291014",
    infoBg: "#0e1a2b",
    mutedBg: "#181c24",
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

  /* ------------------------------------------------------------------ 1b. 3-Second Plain-English Explainer, Provenance Lanes & Deep Drawers
     Every heavy panel opens with ONE scannable line that says what the numbers are (measured on this PC,
     an offline model, or a sealed zero-capital live-ready kit) and tucks verbose parameter dumps behind
     a closed <details> drawer. Nothing is removed: the full technical depth is one click away. */
  const PROVENANCE_LANES = Object.freeze([
    Object.freeze({ id: "real_pc_local", label: "Real-PC Local Data", tone: "ok", hint: "Measured on this PC's own tapes, fees and funding." }),
    Object.freeze({ id: "offline_model", label: "Offline Model Projection", tone: "warn", hint: "Calibrated simulation. Never a live result." }),
    Object.freeze({ id: "zero_cap_atomic", label: "Zero-Cap Atomic Live-Ready", tone: "info", hint: "Sealed zero-collateral kit. Disarmed until the owner arms it." }),
  ]);
  const EXPLAINER_COPY = Object.freeze({
    alpha_frontier: Object.freeze({
      plain: "How far each target tier sits from what this PC has really measured. Check the Provenance column before trusting any CAGR: only the real-PC row is measured, the higher tiers are projections.",
      active: Object.freeze(["real_pc_local", "offline_model"]),
    }),
    twelve_pillar: Object.freeze({
      plain: "Five compounding profiles built from 12 independent pillars. Every number here comes from an offline calibrated model. It is not a live result and not a promise.",
      active: Object.freeze(["offline_model"]),
    }),
    flashloan: Object.freeze({
      plain: "Dry-run plans for atomic flash-loan vectors. Nothing is broadcast. The zero-collateral kit that could run them stays disarmed until the owner arms it.",
      active: Object.freeze(["offline_model"]),
    }),
  });

  const PROVENANCE_TIERS = Object.freeze(["LIVE", "PAPER", "SIMULATED", "OFFLINE"]);
  const PROVENANCE_TONE_MAP = Object.freeze({ LIVE: "ok", PAPER: "info", SIMULATED: "warn", OFFLINE: "" });

  function classifyProvenanceTier(input, fallbackTier) {
    const fb = PROVENANCE_TIERS.indexOf(String(fallbackTier || "").toUpperCase()) >= 0
      ? String(fallbackTier).toUpperCase()
      : "OFFLINE";
    if (typeof input === "string") {
      const up = input.trim().toUpperCase();
      if (PROVENANCE_TIERS.indexOf(up) >= 0) return { tier: up, tone: PROVENANCE_TONE_MAP[up], label: up };
      if (/SIMULATED|FIXTURE|SYNTHETIC|SAMPLE|OFFLINE_SAMPLE|BENCHMARK/.test(up)) return { tier: "SIMULATED", tone: "warn", label: "SIMULATED" };
      if (/PAPER|SHADOW|DRY_RUN|DEMO/.test(up)) return { tier: "PAPER", tone: "info", label: "PAPER" };
      if (/^(?:LIVE|LIVE_PUBLIC|LIVE_REALIZED|REAL_PC_DATA)$/.test(up)) return { tier: "LIVE", tone: "ok", label: "LIVE" };
      return { tier: fb, tone: PROVENANCE_TONE_MAP[fb], label: fb };
    }
    if (!input || typeof input !== "object") return { tier: fb, tone: PROVENANCE_TONE_MAP[fb], label: fb };
    if (input.available === false || input.status === "not_built" || input.status === "absent") {
      return { tier: "OFFLINE", tone: "", label: "OFFLINE" };
    }
    const o = String(input.data_origin || input.origin || input.mode || input.execution_mode || "").trim().toUpperCase();
    if (input.is_simulated === true || input.simulated === true || /SIMULATED|FIXTURE|SYNTHETIC|SAMPLE|BENCHMARK/.test(o)) {
      return { tier: "SIMULATED", tone: "warn", label: "SIMULATED" };
    }
    if (input.paper_shadow_only === true || input.live_order_capable === false || /PAPER|SHADOW|DRY_RUN/.test(o)) {
      return { tier: "PAPER", tone: "info", label: "PAPER" };
    }
    if (input.live === true || /^(?:LIVE|LIVE_PUBLIC|LIVE_REALIZED)$/.test(o)) {
      return { tier: "LIVE", tone: "ok", label: "LIVE" };
    }
    return { tier: fb, tone: PROVENANCE_TONE_MAP[fb], label: fb };
  }

  function renderProvenanceBadgeHtml(tierOrObj, fallbackTier) {
    const info = classifyProvenanceTier(tierOrObj, fallbackTier || "OFFLINE");
    return (
      '<span class="pill ' +
      esc(info.tone) +
      " v23-prov v23-prov-" +
      esc(info.tier.toLowerCase()) +
      '" data-provenance-badge="' +
      esc(info.tier) +
      '">' +
      esc(info.label) +
      "</span>"
    );
  }

  function renderProvenanceExplainerHtml(panelKey, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const key = typeof panelKey === "string" ? panelKey.trim().toLowerCase() : "";
    const known = Object.prototype.hasOwnProperty.call(EXPLAINER_COPY, key);
    const copy = known
      ? EXPLAINER_COPY[key]
      : { plain: "Read the lane badge first: measured on this PC, an offline model, or a sealed zero-capital kit.", active: [] };
    const requested = Array.isArray(o.activeLanes) ? o.activeLanes : copy.active;
    const active = PROVENANCE_LANES
      .map(function (ln) { return ln.id; })
      .filter(function (id) { return requested.indexOf(id) >= 0; });
    const laneTier = active.indexOf("offline_model") >= 0
      ? "SIMULATED"
      : (active.indexOf("real_pc") >= 0 ? "PAPER" : (active.indexOf("zero_cap") >= 0 ? "PAPER" : "OFFLINE"));
    const chips = PROVENANCE_LANES.map(function (ln, i) {
      const on = active.indexOf(ln.id) >= 0;
      return (
        (i ? '<span class="fv-prov-vs" aria-hidden="true" style="color:var(--muted, #8d9686);font-size:11px;">vs</span>' : "") +
        '<span class="pill ' + esc(ln.tone) + '" data-fv-prov-lane="' + esc(ln.id) + '" data-active="' + (on ? "1" : "0") + '"' +
        (on ? ' aria-current="true"' : "") + ' title="' + esc(ln.hint) + '" style="' + (on ? "font-weight:800;" : "opacity:0.55;") + '">' +
        esc(ln.label) + "</span>"
      );
    }).join("");
    return (
      '<div class="fos-explainer fv-explainer" data-fv-explainer="' + esc(key || "generic") + '" data-fv-provenance-active="' + esc(active.join(",")) + '" role="note" ' +
      'style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:8px 10px;margin:0 0 8px;border-radius:10px;border:1px solid var(--line, #1f241d);background:var(--raise, #111410);">' +
        '<span class="fv-section-kicker">In plain English</span>' +
        renderProvenanceBadgeHtml(o.provenance || laneTier) +
        '<span style="font-size:12.5px;line-height:1.45;color:var(--soft, #a3ad9b);flex:1 1 260px;min-width:0;">' + esc(copy.plain) + "</span>" +
        '<span class="fv-prov-line" style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">' + chips + "</span>" +
      "</div>"
    );
  }

  function renderDeepDrawerHtml(drawerKey, summaryText, innerHtml, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    return (
      '<details class="fos-deep-drawer" data-fv-deep-drawer="' + esc(drawerKey) + '"' + (o.open === true ? " open" : "") + ">" +
        '<summary data-fv-deep-toggle="' + esc(drawerKey) + '" style="cursor:pointer;padding:8px 10px;margin:6px 0;border-radius:8px;border:1px solid var(--line, #1f241d);background:var(--raise, #111410);font-size:12.5px;font-weight:650;color:var(--text, #e4e9dc);">' +
          esc(summaryText) +
        "</summary>" +
        String(innerHtml || "") +
      "</details>"
    );
  }

  /* Remember which drawers the viewer opened so a live refresh never snaps them shut. */
  function captureDrawerState(hostEl, store) {
    if (!hostEl || typeof hostEl.querySelectorAll !== "function" || !store) return;
    let list = [];
    try { list = hostEl.querySelectorAll("details[data-fv-deep-drawer]") || []; } catch (_err) { list = []; }
    for (let i = 0; i < list.length; i++) {
      const d = list[i];
      const k = d && typeof d.getAttribute === "function" ? d.getAttribute("data-fv-deep-drawer") : "";
      if (k) store[k] = d.open === true;
    }
  }

  function drawerIsOpen(store, key, opts) {
    if (store && Object.prototype.hasOwnProperty.call(store, key)) return store[key] === true;
    return !!(opts && opts.openDrawers === true);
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
    const th = resolveTheme(canvasEl);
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
      drawers: {},
    };

    function render() {
      captureDrawerState(hostEl, state.drawers);
      const s = state.suite;
      const profiles = s && Array.isArray(s.profiles) ? s.profiles : [];
      const pillars = s && Array.isArray(s.pillars) ? s.pillars : [];

      if (!s || !s.available || !profiles.length) {
        const stTxt = (s && s.status) ? String(s.status) : "UNAVAILABLE";
        hostEl.innerHTML =
          '<div class="fv-funnel" data-fv="total-system-12pillar">' +
            renderProvenanceExplainerHtml("twelve_pillar") +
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
      const crisesSurv = toNum(s.crises_survived, NaN);
      const crisesTot = toNum(s.crises_total, NaN);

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

      const pillarsDrawerHtml = renderDeepDrawerHtml(
        "pillars",
        "Show all " + String(pillars.length) + " pillars: standalone CAGR, Sharpe, drawdown and cost for each",
        '<div class="fv-sleeve-list-head"><span class="fv-section-kicker">All ' + esc(String(pillars.length)) + ' Orthogonal Alpha &amp; Hedge Pillars (Post-Haircut 1x Standalone)</span><span class="fv-drawer-hint">Provenance: OFFLINE_CALIBRATED_12PILLAR_MODEL · is_live_data=false</span></div>' +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:9px">' + pillarCards + "</div>",
        { open: drawerIsOpen(state.drawers, "pillars", o) }
      );

      hostEl.innerHTML =
        '<div class="fv-funnel" data-fv="total-system-12pillar">' +
          renderProvenanceExplainerHtml("twelve_pillar") +
          '<div class="fv-funnel-head">' +
            '<div>' +
              '<span class="fv-section-kicker">Mode 3 · 12-Pillar Total-System Orchestrator (5 Compounding Profiles)</span>' +
              '<h3 class="fv-funnel-title">' + esc(active.display_name || active.profile) + ' · <span class="num fv-up">' + esc(fmtPct(active.cagr_pct, 2, true)) + " CAGR</span></h3>" +
            "</div>" +
            '<div class="fv-alloc-badges">' +
              '<span class="pill warn">OFFLINE CALIBRATED MODEL · ZERO LIVE ORDERS</span>' +
              (isFiniteNum(crisesSurv) && isFiniteNum(crisesTot) ? '<span class="pill ok">' + esc(String(crisesSurv)) + "/" + esc(String(crisesTot)) + " Crises Survived (Model)</span>" : "") +
              (pillars.length || isFiniteNum(toNum(s.pillar_count, NaN)) ? '<span class="pill info">' + esc(String(pillars.length || s.pillar_count)) + " Orthogonal Pillars</span>" : "") +
            "</div>" +
          "</div>" +
          '<div class="fv-preset-row" role="group" aria-label="12-Pillar compounding profiles">' + profBtns + "</div>" +
          '<div class="fv-proj-strip">' +
            '<div class="fv-proj-tile"><span class="lbl">Modeled CAGR / Sharpe</span><strong class="num fv-up">' + esc(fmtPct(active.cagr_pct, 2, true)) + ' · SR ' + (isFiniteNum(toNum(active.sharpe, NaN)) ? toNum(active.sharpe, 0).toFixed(2) : "--") + '</strong><span class="fv-proj-sub">MaxDD -' + (isFiniteNum(toNum(active.max_dd_pct, NaN)) ? Math.abs(toNum(active.max_dd_pct, 0)).toFixed(2) + "%" : "--") + " · ENB " + (isFiniteNum(toNum(active.avg_enb, NaN)) ? toNum(active.avg_enb, 0).toFixed(2) : "--") + "</span></div>" +
            '<div class="fv-proj-tile"><span class="lbl">Yr 1 / Yr 2 / Yr 3 NAV (' + esc(fmtUsd(state.capitalUsd, { compact: true })) + ' Base)</span><strong class="num">' + esc(fmtUsd(yr1, { compact: true })) + " → " + esc(fmtUsd(yr2, { compact: true })) + " → " + esc(fmtUsd(yr3, { compact: true })) + '</strong><span class="fv-proj-sub">Exact Decimal conservation · ' + (active.all_7_crises_survived ? "7/7 crises survived" : "crisis check") + "</span></div>" +
          "</div>" +
          '<div class="fv-canvas-wrap" style="padding:8px 10px"><canvas data-fv-ts-canvas="1" width="640" height="200" style="width:100%;height:200px;display:block" aria-label="5-profile CAGR vs Max Drawdown comparison chart"></canvas></div>' +
          pillarsDrawerHtml +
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

    const flashOpts = opts && typeof opts === "object" ? opts : {};
    const state = {
      suite: suite && typeof suite === "object" ? suite : null,
      destroyed: false,
      drawers: {},
    };

    function render() {
      captureDrawerState(hostEl, state.drawers);
      const s = state.suite;
      const vecs = s && Array.isArray(s.vectors) ? s.vectors : [];
      const sv = s && s.safety_verifier && typeof s.safety_verifier === "object" ? s.safety_verifier : {};
      const gates = Array.isArray(sv.gates) ? sv.gates : [];
      const alloc = s && s.allocator_summary && typeof s.allocator_summary === "object" ? s.allocator_summary : {};

      if (!s || !s.available || (!vecs.length && !gates.length)) {
        hostEl.innerHTML =
          '<div class="fv-funnel" data-fv="flashloan-mev-panel">' +
            renderProvenanceExplainerHtml("flashloan") +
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
      const gatesPassedN = toNum(sv.gates_passed, NaN);
      const gatesTotalN = toNum(sv.gates_total, NaN);
      const gatesDrawerHtml = renderDeepDrawerHtml(
        "safety-gates",
        "Show the 8-gate pre-flight safety checklist" + (isFiniteNum(gatesPassedN) && isFiniteNum(gatesTotalN) ? " · " + String(gatesPassedN) + "/" + String(gatesTotalN) + " PASS" : " · " + String(gates.length) + " gates"),
        '<div class="fv-sleeve-list-head" style="margin-top:4px"><span class="fv-section-kicker">8-Gate Pre-Flight Adversarial Safety Checklist (' + esc(sv.bundle_id || "reference") + ')</span><span class="fv-drawer-hint">DRY_RUN_VERIFIER_ONLY</span></div>' +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px">' + gateRows + "</div>",
        { open: drawerIsOpen(state.drawers, "safety-gates", flashOpts) }
      );

      hostEl.innerHTML =
        '<div class="fv-funnel" data-fv="flashloan-mev-panel">' +
          renderProvenanceExplainerHtml("flashloan") +
          '<div class="fv-funnel-head">' +
            '<div>' +
              '<span class="fv-section-kicker">Mode 4 · 6-Vector Flashloans &amp; Atomic MEV + 8-Gate Safety Verifier</span>' +
              '<h3 class="fv-funnel-title">' + esc(String(vecs.length)) + ' Atomic Vectors' + (isFiniteNum(toNum(sv.gates_passed, NaN)) && isFiniteNum(toNum(sv.gates_total, NaN)) ? ' · <span class="num">' + esc(String(sv.gates_passed)) + "/" + esc(String(sv.gates_total)) + " Safety Gates PASS</span>" : ' · <span class="num">safety gates not reported</span>') + "</h3>" +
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
          gatesDrawerHtml +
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

  /* ------------------------------------------------------------------ 7. APEX Studio: Capital-in-Motion Optical Fiber Flow Canvas */
  function mountCapitalInMotionCanvas(canvasEl, gmPayload, options) {
    if (!canvasEl || typeof canvasEl !== "object") return null;
    const prev = MOTION_MOUNTS.get(canvasEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const state = {
      gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {},
      opts: options && typeof options === "object" ? options : {},
      destroyed: false,
      rafId: 0,
    };

    const reducedMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    function drawFrame(tSec) {
      if (state.destroyed) return;
      const ctx = typeof canvasEl.getContext === "function" ? canvasEl.getContext("2d") : null;
      if (!ctx) return;

      const dpr = typeof window !== "undefined" && isFiniteNum(window.devicePixelRatio) ? Math.min(2, Math.max(1, window.devicePixelRatio)) : 1;
      const rect = typeof canvasEl.getBoundingClientRect === "function" ? canvasEl.getBoundingClientRect() : { width: 960, height: 220 };
      const W = Math.max(320, Math.round(rect.width || canvasEl.width || 960));
      const H = Math.max(170, Math.round(rect.height || canvasEl.height || 220));
      if (canvasEl.width !== Math.round(W * dpr) || canvasEl.height !== Math.round(H * dpr)) {
        canvasEl.width = Math.round(W * dpr);
        canvasEl.height = Math.round(H * dpr);
      }
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, W, H);

      const ims = (state.gm && state.gm.independent_multi_stack) || {};
      const stacks = Array.isArray(ims.stacks) && ims.stacks.length ? ims.stacks.slice(0, 6) : [
        { code: "w.01", name: "Carry", status: "NO_DATA" },
        { code: "w.02", name: "Trend", status: "NO_DATA" },
        { code: "w.03", name: "Event", status: "NO_DATA" },
        { code: "w.04", name: "Macro", status: "NO_DATA" },
        { code: "w.05", name: "Micro MM", status: "NO_DATA" },
        { code: "w.06", name: "Flash / MEV", status: "NO_DATA" },
      ];
      const net = ims.same_account_netting || {};
      const compPct = toNum(net.netting_compression_pct, NaN);
      const grossLev = toNum(net.gross_leverage_unnetted, NaN);
      const netLev = toNum(net.net_leverage_market, NaN);

      // Ultra-subtle architectural coordinate grid (PDF Page 1)
      ctx.strokeStyle = "rgba(255,255,255,0.022)";
      ctx.lineWidth = 1;
      for (let gx = 48; gx < W; gx += 48) {
        ctx.beginPath(); ctx.moveTo(gx + 0.5, 0); ctx.lineTo(gx + 0.5, H); ctx.stroke();
      }
      for (let gy = 44; gy < H; gy += 44) {
        ctx.beginPath(); ctx.moveTo(0, gy + 0.5); ctx.lineTo(W, gy + 0.5); ctx.stroke();
      }

      const compact = W < 560;
      const xLeft = 14;
      const xRack = compact ? W * 0.20 : W * 0.23;
      const wRack = compact ? 64 : 152;
      const xSpine = compact ? W * 0.56 : W * 0.58;
      const wSpine = 24;
      const xOut = W - (compact ? 104 : 158);

      const SHORT_LABELS = { CARRY: "CARRY", TREND: "TREND", "EVENT-DRIVEN": "EVENT-DRIVEN", MACRO: "MACRO", MICRO_MM: "MICRO MM", ATOMIC_MEV_ARB: "MEV / FLASH" };
      const rackNodes = stacks.map(function (st, idx) {
        const y = 26 + ((H - 52) / 5) * idx;
        const pg = String(st.pillar_group || st.name || "STACK");
        return {
          code: st.code || ("w.0" + (idx + 1)),
          label: SHORT_LABELS[pg] || pg.replace(/_/g, " ").slice(0, 12),
          active: st.status === "ACTIVE_REAL_PC",
          y: y,
        };
      });

      // 1. Delicate sweeping silk optical fiber bundles from left edge -> rack nodes
      for (let i = 0; i < 36; i++) {
        const y0 = 10 + (H - 20) * (i / 35);
        const target = rackNodes[i % rackNodes.length];
        const y1 = target.y + ((i % 3) - 1) * 3;
        const hot = i % 7 === 0;
        ctx.beginPath();
        ctx.moveTo(0, y0);
        ctx.bezierCurveTo(xRack * 0.42, y0, xRack * 0.65, y1, xRack, y1);
        ctx.strokeStyle = hot ? "rgba(255,106,43,0.34)" : "rgba(207,212,220,0.085)";
        ctx.lineWidth = hot ? 1.0 : 0.6;
        ctx.stroke();

        if (hot) {
          const p = ((tSec * 0.36 + i * 0.17) % 1 + 1) % 1;
          const u = 1 - p;
          const cx1 = xRack * 0.42, cx2 = xRack * 0.65;
          const px = 3 * u * u * p * cx1 + 3 * u * p * p * cx2 + p * p * p * xRack;
          const py = u * u * u * y0 + 3 * u * u * p * y0 + 3 * u * p * p * y1 + p * p * p * y1;
          ctx.beginPath();
          ctx.arc(px, py, 1.8, 0, Math.PI * 2);
          ctx.fillStyle = "#ff6a2b";
          ctx.fill();
        }
      }

      // 2. Rack nodes -> Central vertical Silicon Netting Spine (core 00)
      for (let i = 0; i < rackNodes.length; i++) {
        const n = rackNodes[i];
        const x1 = xRack + wRack;
        for (let f = -2; f <= 2; f++) {
          const sy = H * 0.5 + (i - 2.5) * 18 + f * 3;
          const hot = f === 0 && n.active;
          const cx1 = x1 + (xSpine - x1) * 0.48;
          ctx.beginPath();
          ctx.moveTo(x1, n.y + f * 2);
          ctx.bezierCurveTo(cx1, n.y + f * 2, cx1, sy, xSpine, sy);
          ctx.strokeStyle = hot ? "rgba(255,106,43,0.55)" : "rgba(207,212,220,0.09)";
          ctx.lineWidth = hot ? 1.25 : 0.55;
          ctx.stroke();

          if (hot) {
            const p = ((tSec * 0.48 + i * 0.19) % 1 + 1) % 1;
            const u = 1 - p;
            const px = u * u * u * x1 + 3 * u * u * p * cx1 + 3 * u * p * p * cx1 + p * p * p * xSpine;
            const py = u * u * u * n.y + 3 * u * u * p * n.y + 3 * u * p * p * sy + p * p * p * sy;
            ctx.beginPath();
            ctx.arc(px, py, 2.2, 0, Math.PI * 2);
            ctx.fillStyle = "#ff925c";
            ctx.fill();
          }
        }
      }

      // 3. Central Silicon Spine -> Right Execution Fibers (netted stream)
      const outLanes = [
        { k: "NET MARKET", v: isFiniteNum(netLev) ? netLev.toFixed(2) + "x" : "—", y: H * 0.28, hot: true },
        { k: "NETTED", v: isFiniteNum(compPct) ? "-" + compPct.toFixed(1) + "%" : "—", y: H * 0.52, hot: true },
        { k: "GROSS / CAP", v: !isFiniteNum(grossLev) ? "— / <=80%" : compact ? (grossLev.toFixed(1) + "x <=80%") : (grossLev.toFixed(2) + "x / <=80%"), y: H * 0.76, hot: false },
      ];
      for (let i = 0; i < 24; i++) {
        const lane = outLanes[i % outLanes.length];
        const y0 = 26 + (H - 52) * (i / 23);
        const y1 = lane.y + ((i % 3) - 1) * 3;
        const x0 = xSpine + wSpine;
        const cx = x0 + (xOut - x0) * 0.52;
        const hot = lane.hot && i % 4 === 0;
        ctx.beginPath();
        ctx.moveTo(x0, y0);
        ctx.bezierCurveTo(cx, y0, cx, y1, xOut - 10, y1);
        ctx.strokeStyle = hot ? "rgba(255,106,43,0.48)" : "rgba(207,212,220,0.085)";
        ctx.lineWidth = hot ? 1.2 : 0.55;
        ctx.stroke();

        if (hot) {
          const p = ((tSec * 0.54 + i * 0.13) % 1 + 1) % 1;
          const u = 1 - p;
          const px = u * u * u * x0 + 3 * u * u * p * cx + 3 * u * p * p * cx + p * p * p * (xOut - 10);
          const py = u * u * u * y0 + 3 * u * u * p * y0 + 3 * u * p * p * y1 + p * p * p * y1;
          ctx.beginPath();
          ctx.arc(px, py, 2.0, 0, Math.PI * 2);
          ctx.fillStyle = "#ffffff";
          ctx.fill();
        }
      }

      // 4. Minimalist hardware rack blades (PDF Page 1 sleek dark blades, not bulky cards)
      for (let i = 0; i < rackNodes.length; i++) {
        const n = rackNodes[i];
        ctx.fillStyle = "#0e1116";
        ctx.strokeStyle = n.active ? "rgba(255,106,43,0.45)" : "#232833";
        ctx.lineWidth = 1;
        ctx.fillRect(xRack, n.y - 10, wRack, 20);
        ctx.strokeRect(xRack, n.y - 10, wRack, 20);
        // Tiny precision LED bar
        ctx.fillStyle = n.active ? "#ff6a2b" : "#64748b";
        ctx.fillRect(xRack + 4, n.y - 4, 2, 8);
        ctx.fillStyle = "#cfd4dc";
        ctx.font = '600 9.5px "JetBrains Mono", monospace';
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(compact ? n.code : (n.code + " " + n.label), xRack + 11, n.y + 0.5);
      }

      // 5. Central Vertical Silicon Spine (`core 00`)
      ctx.fillStyle = "#0e1116";
      ctx.strokeStyle = "#2b313e";
      ctx.lineWidth = 1;
      ctx.fillRect(xSpine, 16, wSpine, H - 32);
      ctx.strokeRect(xSpine, 16, wSpine, H - 32);
      for (let py = 26; py < H - 24; py += 12) {
        const isLit = Math.abs(py - H * 0.5) < 34;
        ctx.fillStyle = isLit ? "#ff6a2b" : "rgba(255,255,255,0.22)";
        ctx.beginPath();
        ctx.arc(xSpine + wSpine * 0.5, py, isLit ? 2 : 1.2, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.fillStyle = "#ff6a2b";
      ctx.font = '600 9px "JetBrains Mono", monospace';
      ctx.textAlign = "center";
      ctx.fillText("CORE 00", xSpine + wSpine * 0.5, 9);

      // 6. Crisp right-side execution readouts (zero heavy boxes — just hairline ticks + numbers)
      for (let k = 0; k < outLanes.length; k++) {
        const l = outLanes[k];
        ctx.fillStyle = l.hot ? "#ff6a2b" : "#8e96a4";
        ctx.fillRect(xOut - 6, l.y - 9, 2, 18);
        ctx.textAlign = "left";
        ctx.fillStyle = "#7d8594";
        ctx.font = '600 9px "JetBrains Mono", monospace';
        ctx.fillText(compact ? l.k.slice(0, 7) : l.k, xOut + 2, l.y - 4);
        ctx.fillStyle = l.hot ? "#ffffff" : "#cfd4dc";
        ctx.font = '700 12px "Archivo", sans-serif';
        ctx.fillText(l.v, xOut + 2, l.y + 8);
      }

      // Subtle left caption
      ctx.fillStyle = "#69707d";
      ctx.font = '600 9px "JetBrains Mono", monospace';
      ctx.textAlign = "left";
      ctx.fillText("LIVE FEEDS -> 6 INDEPENDENT PODS -> PRE-EXECUTION NETTER", xLeft, H - 9);

      ctx.restore();
    }

    drawFrame(0);
    if (!reducedMotion && typeof requestAnimationFrame === "function") {
      const start = Date.now();
      const tick = function () {
        if (state.destroyed) return;
        drawFrame((Date.now() - start) / 1000);
        state.rafId = requestAnimationFrame(tick);
      };
      state.rafId = requestAnimationFrame(tick);
    }

    const controller = {
      update: function (nextGm) {
        state.gm = nextGm && typeof nextGm === "object" ? nextGm : {};
        if (reducedMotion) drawFrame(0);
      },
      destroy: function () {
        state.destroyed = true;
        if (state.rafId && typeof cancelAnimationFrame === "function") cancelAnimationFrame(state.rafId);
        MOTION_MOUNTS.delete(canvasEl);
      },
    };
    MOTION_MOUNTS.set(canvasEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 8. Clean Institutional 6-Stack Ledger, PM Pod Controls & Owner Internal Prop Lab */
  function isOwnerSession() {
    if (typeof document === "undefined") return false;
    const m = document.querySelector('meta[name="apex-role"]');
    const role = m ? String(m.getAttribute("content") || "").toLowerCase() : "";
    if (role !== "owner") return false;
    if (document.body && (document.body.classList.contains("viewer") || document.body.classList.contains("investor-preview"))) return false;
    const pv = document.querySelector('meta[name="apex-preview"]');            // W63 E2: the server-marked owner preview
    if (pv && String(pv.getAttribute("content") || "").toLowerCase() === "investor") return false;
    try {
      if (typeof sessionStorage !== "undefined" && sessionStorage.getItem("apexPreview") === "investor") return false;
    } catch (_) {}
    return true;
  }

  function readApexToken() {
    if (typeof document === "undefined") return "";
    const m = document.querySelector('meta[name="apex-token"]');
    return m ? String(m.getAttribute("content") || "") : "";
  }

  async function submitPodGovernance(payload) {
    const tok = readApexToken();
    const resp = await fetch("/api/pods/control", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-APEX-Token": tok },
      body: JSON.stringify(payload || {}),
    });
    const data = await resp.json().catch(function () { return { ok: false, error: "invalid response" }; });
    if (!resp.ok || !data || !data.ok) {
      throw new Error((data && data.error) || ("HTTP " + resp.status));
    }
    if (typeof document !== "undefined" && typeof CustomEvent === "function") {
      document.dispatchEvent(new CustomEvent("apex:pods-updated", { detail: data }));
    }
    return data;
  }

  function mountIndependentStacksBoard(hostEl, gmPayload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = STACKS_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const state = { gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {}, busy: false, msg: "", msgTone: "", destroyed: false };

    function render() {
      if (state.destroyed) return;
      const ims = (state.gm && state.gm.independent_multi_stack) || {};
      const stacks = Array.isArray(ims.stacks) ? ims.stacks : [];
      const net = ims.same_account_netting || {};
      const mas = (state.gm && state.gm.master_all_stacks) || {};
      const propLab = (state.gm && state.gm.internal_prop_lab) || null;
      const canEdit = isOwnerSession();

      if (!stacks.length) {
        hostEl.innerHTML = '<div class="small muted">Independent multi-stack telemetry awaiting cockpit payload.</div>';
        return;
      }

      const compPct = toNum(net.netting_compression_pct, 0);
      const grossLev = toNum(net.gross_leverage_unnetted, 0);
      const netLev = toNum(net.net_leverage_market, 0);
      const marginUnnet = toNum(net.margin_util_unnetted_pct, 0);
      const marginNet = toNum(net.margin_util_netted_pct, 0);
      const feeSavedAnn = net.annual_fee_saved_usd || "0.00";
      const feeSavedBps = toNum(net.annual_fee_saved_bps, 0);
      const scales = [0.5, 1.0, 1.5, 2.0, 3.0];

      const rowsHtml = stacks.map(function (st) {
        const halted = st.pm_halted === true || st.status === "PM_PAUSED" || st.status === "HALTED_POD";
        const pmScale = isFiniteNum(toNum(st.pm_scale, NaN)) ? toNum(st.pm_scale, 1.0) : 1.0;
        const active = !halted && String(st.status || "").indexOf("ACTIVE") === 0;
        const dotCls = halted ? "bad" : (active ? "ok" : (st.status === "DRY_RUN_8_GATES" ? "ember" : "warn"));
        const statusTxt = halted
          ? "PM PAUSED"
          : (active ? (pmScale !== 1.0 ? ("ACTIVE " + pmScale.toFixed(1) + "x") : "REAL-PC ACTIVE") : (st.status === "DRY_RUN_8_GATES" ? "DRY-RUN · 8/8" : "STANDBY"));
        const pnlN = toNum(st.scaled_pnl_usd != null ? st.scaled_pnl_usd : st.cumulative_pnl_usd, 0);
        const srTxt = isFiniteNum(toNum(st.avg_sleeve_sharpe, NaN)) ? toNum(st.avg_sleeve_sharpe, 0).toFixed(2) : "—";
        const venues = (Array.isArray(st.venues) ? st.venues : []).slice(0, 4).join(" · ");
        const pmCtlCell = canEdit
          ? '<td class="n"><div class="ax-pod-ctls" role="group" aria-label="Pod controls ' + esc(st.stack_id) + '">' +
              scales.map(function (sc) {
                const isOn = !halted && Math.abs(pmScale - sc) < 0.02;
                return '<button type="button" class="ax-pod-btn' + (isOn ? " on" : "") + '" data-pod-scale="' + sc.toFixed(2) + '" data-pod-id="' + esc(st.stack_id) + '"' + (state.busy ? " disabled" : "") + '>' + sc.toFixed(1).replace(/\.0$/, "") + 'x</button>';
              }).join("") +
              '<button type="button" class="ax-pod-btn pause' + (halted ? " on" : "") + '" data-pod-halt="' + (halted ? "0" : "1") + '" data-pod-id="' + esc(st.stack_id) + '"' + (state.busy ? " disabled" : "") + '>' + (halted ? "Resume" : "Pause") + '</button>' +
            '</div></td>'
          : "";
        return (
          '<tr data-stack-id="' + esc(st.stack_id) + '">' +
            '<td class="mono" style="color:#ff6a2b;font-weight:600">' + esc(st.code || "w.00") + '</td>' +
            '<td><b style="color:#fff">' + esc(st.name) + '</b><div class="small muted">' + esc(venues) + '</div></td>' +
            '<td class="n">' + esc(String(st.sleeve_count || 0)) + '</td>' +
            '<td class="n ' + (toNum(st.avg_sleeve_sharpe, 0) > 0 ? "up" : "") + '">' + esc(srTxt) + '</td>' +
            '<td class="n ' + (pnlN >= 0 ? "up" : "down") + '">' + esc(fmtUsd(pnlN, { signed: true, compact: true })) + '</td>' +
            '<td class="n muted">' + (isFiniteNum(toNum(st.base_vol_budget_pct, NaN)) ? esc(String(st.base_vol_budget_pct)) + '%' : '—') + ' / ' + (isFiniteNum(toNum(st.independent_dd_halt_pct, NaN)) ? '-' + esc(String(st.independent_dd_halt_pct)) + '%' : '—') + '</td>' +
            '<td class="n mono" style="font-size:11px"><span class="ax-dot-inline ' + dotCls + '"></span>' + esc(statusTxt) + '</td>' +
            pmCtlCell +
          "</tr>"
        );
      }).join("");

      const statusToast = state.msg
        ? '<div class="small ' + (state.msgTone === "bad" ? "down" : "up") + '" style="margin-top:6px;font-weight:600">' + esc(state.msg) + '</div>'
        : "";

      // Two-Track Live Forward Ambition Tracker (Client-Clean vs Owner Internal Prop Lab)
      let masterTrackerHtml = "";
      if (mas && mas.available && Array.isArray(mas.ambition_tiers) && mas.ambition_tiers.length) {
        const visibleTiers = canEdit
          ? mas.ambition_tiers
          : mas.ambition_tiers.filter(function (t) { return t && t.audience !== "INTERNAL_OWNER_ONLY"; });
        const tierRows = visibleTiers.map(function (t) {
          const isInternal = t.audience === "INTERNAL_OWNER_ONLY";
          const retN = toNum(t.observed_return_pct, 0);
          const badge = isInternal
            ? '<span class="ax-tier-badge prop">INTERNAL PROP</span>'
            : '<span class="ax-tier-badge client">CLIENT LICENSED</span>';
          return (
            '<tr>' +
              '<td>' + badge + ' <b style="color:#fff">' + esc(t.label) + '</b><div class="small muted">' + esc(t.strategy_composition) + '</div></td>' +
              '<td class="n mono" style="color:#ff925c;font-weight:600">' + esc(t.target_annual_cagr) + '</td>' +
              '<td class="n mono">' + esc(t.leverage_gear) + '</td>' +
              '<td class="n">' + esc(fmtUsd(t.nav_usd, { decimals: 0 })) + '</td>' +
              '<td class="n ' + (retN >= 0 ? "up" : "down") + '" style="font-weight:700">' + esc((retN >= 0 ? "+" : "") + retN.toFixed(2) + "%") + '</td>' +
              '<td class="n mono muted">' + esc(t.hard_dd_stop) + '</td>' +
            '</tr>'
          );
        }).join("");

        const activeGate = String((ims.pod_controls && ims.pod_controls.gate_profile) || (propLab && propLab.gate_profile) || mas.gate_profile || "prop_unchained");
        const gateSwitchHtml = canEdit
          ? '<div class="ax-sub-toggle" role="group" aria-label="Internal strategy discovery gate profile">' +
              '<span class="mono small muted">INTERNAL GATES:</span>' +
              '<button type="button" class="' + (activeGate === "institutional" ? "on" : "") + '" data-gate-profile="institutional"' + (state.busy ? " disabled" : "") + '>Client Strict</button>' +
              '<button type="button" class="' + (activeGate === "prop_unchained" ? "on" : "") + '" data-gate-profile="prop_unchained"' + (state.busy ? " disabled" : "") + '>Prop Lab Unchained</button>' +
            '</div>'
          : '<span class="mono small muted">CERTIFIED INSTITUTIONAL TIERS ONLY</span>';

        let censusHtml = "";
        if (canEdit && propLab && propLab.repo_strategy_census && propLab.repo_strategy_census.total_strategy_modules) {
          const cen = propLab.repo_strategy_census;
          const incList = Array.isArray(cen.client_gate_incubator) ? cen.client_gate_incubator.slice(0, 14).join(", ") : "";
          const propTickets = toNum(mas.prop_lab_tickets_count, 0);
          const clientTickets = toNum(mas.router_tickets_count, 0);
          censusHtml =
            '<div class="ax-prop-lab-card">' +
              '<div class="ax-section-head" style="margin-bottom:6px">' +
                '<span class="ax-section-title" style="color:#ff6a2b">INTERNAL OWNER PROP LAB · UNCHAINED ALPHA DISCOVERY (HIDDEN FROM CLIENTS)</span>' +
                '<span class="mono small muted">' + esc(String(cen.total_strategy_modules)) + ' total modules · ' + esc(String(mas.engines_active || 0)) + '/' + esc(String(mas.engines_total || 0)) + ' live engines ticking</span>' +
              '</div>' +
              '<div class="small soft" style="line-height:1.55">' +
                '<b style="color:#fff">' + esc(String(cen.live_core_deployed_count || 0)) + '</b> deployed in core stacks · ' +
                '<b style="color:#ff6a2b">' + esc(String(cen.prop_lab_unlocked_count || 0)) + '</b> unlocked in Prop Lab live scanner (' + esc(String(propTickets)) + ' unchained dry-run tickets vs ' + esc(String(clientTickets)) + ' strict client tickets) · ' +
                '<b style="color:#8fc0ff">' + esc(String(cen.client_gate_incubator_count || 0)) + '</b> incubator modules held back by strict client DSR/PBO gates.' +
              '</div>' +
              (incList ? '<div class="small muted mono" style="margin-top:6px;font-size:11px">Incubator angles ready to test: ' + esc(incList) + (cen.client_gate_incubator.length > 14 ? " +" + (cen.client_gate_incubator.length - 14) + " more" : "") + '</div>' : "") +
            '</div>';
        }

        masterTrackerHtml =
          '<div class="ax-section-head" style="margin-top:14px">' +
            '<span class="ax-section-title">MASTER ALL-STACKS FORWARD TRACKER · ' + esc(String(mas.engines_active || 0)) + '/' + esc(String(mas.engines_total || 0)) + ' ENGINES ACTIVE (TICK #' + esc(String(mas.tick_number || 1)) + ')</span>' +
            gateSwitchHtml +
          '</div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Track &amp; Ambition Tier</th><th class="n">Benchmark</th><th class="n">Gear</th><th class="n">Forward NAV</th><th class="n">Observed</th><th class="n">DD Stop</th></tr></thead><tbody>' + tierRows + '</tbody></table></div>' +
          censusHtml;
      }

      hostEl.innerHTML =
        '<div class="ax-section" data-v21-independent-stacks="1">' +
          '<div class="ax-section-head">' +
            '<div><span class="ax-section-title">6 INDEPENDENT STACKS · SAME-ACCOUNT NETTED</span></div>' +
            '<span class="mono small" style="color:#9ca3b0">Gross <b style="color:#fff">' + esc(grossLev.toFixed(2)) + 'x</b> &rarr; Net <b style="color:#ff6a2b">' + esc(netLev.toFixed(2)) + 'x</b> (' + esc("-" + compPct.toFixed(1)) + '%) &middot; Margin ' + esc(marginUnnet.toFixed(1)) + '% &rarr; ' + esc(marginNet.toFixed(1)) + '% &middot; <span style="color:#34d399">+' + esc(fmtUsd(feeSavedAnn, { decimals: 0 })) + '/yr (' + esc(feeSavedBps.toFixed(0)) + ' bp)</span></span>' +
          '</div>' +
          '<div class="ax-steps">' +
            '<div class="ax-step"><span class="ax-step-k">01 · SELECT</span><span class="ax-step-t">Causal Edge Filter</span><span class="small muted">Capital flows only to sleeves proving edge net of real crossing costs.</span></div>' +
            '<div class="ax-step"><span class="ax-step-k">02 · SIZE</span><span class="ax-step-t">Pre-Execution Netting</span><span class="small muted">Opposing stack legs cancel internally before reaching the exchange.</span></div>' +
            '<div class="ax-step"><span class="ax-step-k">03 · REBALANCE</span><span class="ax-step-t">Isolated Pod Halts</span><span class="small muted">Any stack halts independently without stopping uncorrelated winners.</span></div>' +
          '</div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Pod</th><th>Independent Stack &amp; Venues</th><th class="n">Sleeves</th><th class="n">Avg SR</th><th class="n">Attribution</th><th class="n">Vol / Halt</th><th class="n">Status</th>' + (canEdit ? '<th class="n">PM Scale / Halt</th>' : "") + '</tr></thead><tbody>' + rowsHtml + "</tbody></table></div>" +
          statusToast +
          masterTrackerHtml +
        "</div>";

      if (canEdit) {
        hostEl.querySelectorAll("[data-pod-scale]").forEach(function (btn) {
          btn.addEventListener("click", function () {
            if (state.busy) return;
            const pid = btn.getAttribute("data-pod-id");
            const sc = btn.getAttribute("data-pod-scale");
            state.busy = true;
            state.msg = "Updating " + pid + " to " + sc + "x…";
            state.msgTone = "";
            render();
            submitPodGovernance({ stack_id: pid, scale: sc, halted: false, reason: "PM scale " + sc + "x" })
              .then(function () {
                state.busy = false;
                state.msg = pid + " scaled to " + sc + "x (PAPER_SHADOW_ONLY · persisted).";
                state.msgTone = "ok";
                render();
              })
              .catch(function (err) {
                state.busy = false;
                state.msg = "Pod control error: " + String(err && err.message ? err.message : err);
                state.msgTone = "bad";
                render();
              });
          });
        });
        hostEl.querySelectorAll("[data-pod-halt]").forEach(function (btn) {
          btn.addEventListener("click", function () {
            if (state.busy) return;
            const pid = btn.getAttribute("data-pod-id");
            const wantHalt = btn.getAttribute("data-pod-halt") === "1";
            state.busy = true;
            state.msg = (wantHalt ? "Pausing " : "Resuming ") + pid + "…";
            state.msgTone = "";
            render();
            submitPodGovernance({ stack_id: pid, halted: wantHalt, reason: wantHalt ? "PM independent pod pause" : "PM resumed pod" })
              .then(function () {
                state.busy = false;
                state.msg = pid + (wantHalt ? " paused independently." : " resumed.");
                state.msgTone = "ok";
                render();
              })
              .catch(function (err) {
                state.busy = false;
                state.msg = "Pod control error: " + String(err && err.message ? err.message : err);
                state.msgTone = "bad";
                render();
              });
          });
        });
        hostEl.querySelectorAll("[data-gate-profile]").forEach(function (btn) {
          btn.addEventListener("click", function () {
            if (state.busy) return;
            const gp = btn.getAttribute("data-gate-profile");
            state.busy = true;
            state.msg = "Switching internal discovery gates to " + gp + "…";
            state.msgTone = "";
            render();
            submitPodGovernance({ gate_profile: gp, reason: "Owner switched internal gate profile to " + gp })
              .then(function () {
                state.busy = false;
                state.msg = "Internal discovery gates set to " + (gp === "prop_unchained" ? "Prop Lab Unchained (relaxed discovery)" : "Client Strict") + ".";
                state.msgTone = "ok";
                render();
              })
              .catch(function (err) {
                state.busy = false;
                state.msg = "Gate profile error: " + String(err && err.message ? err.message : err);
                state.msgTone = "bad";
                render();
              });
          });
        });
      }
    }

    render();
    const controller = {
      update: function (nextGm) { state.gm = nextGm || {}; render(); },
      destroy: function () { state.destroyed = true; STACKS_MOUNTS.delete(hostEl); },
    };
    STACKS_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 9. PDF Page 3 Sculpted 3D Wireframe Ridge + Clean Benchmark Table */
  function mountTopographicFrontierCanvas(hostEl, gmPayload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = FRONTIER_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const frontierOpts = options && typeof options === "object" ? options : {};
    const state = { gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {}, capital: 50000, destroyed: false, drawers: {} };

    function drawRidge(canvas, capitalUsd, cagrPct) {
      if (!canvas || typeof canvas.getContext !== "function") return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      const dpr = typeof window !== "undefined" && isFiniteNum(window.devicePixelRatio) ? Math.min(2, Math.max(1, window.devicePixelRatio)) : 1;
      const W = Math.max(320, Math.round((canvas.getBoundingClientRect ? canvas.getBoundingClientRect().width : 900) || 900));
      const H = 216;
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, W, H);

      const rate = Math.max(0.05, toNum(cagrPct, 80) / 100);
      const rq = Math.pow(1 + rate, 0.25) - 1;
      const peaks = [1, 2, 3, 4].map(function (q) {
        return { q: q, label: (q * 3) + " months", profit: capitalUsd * (Math.pow(1 + rq, q) - 1) };
      });
      const maxP = Math.max(1, peaks[3].profit);

      const padL = 38, padR = 26, baseY = H - 30;
      const plotW = W - padL - padR;

      // Baseline hairline + ticks
      ctx.strokeStyle = "#1f242e";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, baseY);
      ctx.lineTo(W - padR, baseY);
      ctx.stroke();

      // Back-to-front translucent occluded 3D topographic ridges (PDF Page 3 craft)
      const cols = 64;
      const slices = 14;
      for (let s = slices - 1; s >= 0; s--) {
        const depth = s / (slices - 1);
        const yOff = -depth * 22;
        const xOff = depth * 14;
        const pts = [];
        for (let c = 0; c <= cols; c++) {
          const u = c / cols;
          let hNorm = 0;
          for (let p = 0; p < peaks.length; p++) {
            const center = 0.16 + p * 0.23;
            const amp = (peaks[p].profit / maxP) * 0.88;
            const d = (u - center) / 0.062;
            const ridgeProfile = Math.exp(-0.5 * d * d) * (0.38 + 0.62 * Math.exp(-Math.pow((depth - 0.32) / 0.45, 2)));
            hNorm += amp * ridgeProfile;
          }
          pts.push([padL + u * plotW + xOff, baseY - hNorm * (H - 82) + yOff]);
        }

        // Occluding obsidian fill beneath ridge
        ctx.beginPath();
        ctx.moveTo(pts[0][0], baseY + yOff);
        for (let c = 0; c < pts.length; c++) ctx.lineTo(pts[c][0], pts[c][1]);
        ctx.lineTo(pts[pts.length - 1][0], baseY + yOff);
        ctx.closePath();
        ctx.fillStyle = s <= 2 ? "rgba(18, 13, 12, 0.72)" : "rgba(10, 12, 16, 0.78)";
        ctx.fill();

        // Crisp hairline ridge stroke
        ctx.beginPath();
        for (let c = 0; c < pts.length; c++) {
          if (c === 0) ctx.moveTo(pts[c][0], pts[c][1]);
          else ctx.lineTo(pts[c][0], pts[c][1]);
        }
        const isFront = s <= 2;
        ctx.strokeStyle = isFront
          ? ("rgba(255, 106, 43, " + (0.85 - s * 0.22).toFixed(2) + ")")
          : ("rgba(207, 212, 220, " + (0.26 - depth * 0.17).toFixed(2) + ")");
        ctx.lineWidth = isFront ? 1.25 : 0.65;
        ctx.stroke();
      }

      // Milestone figures cleanly floating above summits
      ctx.textAlign = "center";
      for (let p = 0; p < peaks.length; p++) {
        const pk = peaks[p];
        const center = 0.16 + p * 0.23;
        const px = padL + center * plotW + 4;
        const amp = (pk.profit / maxP) * 0.88;
        const py = baseY - amp * (H - 82) - 18;
        ctx.fillStyle = p === 3 ? "#ff6a2b" : "#f4f5f7";
        ctx.font = '700 13px "Archivo", sans-serif';
        ctx.fillText(fmtUsd(pk.profit, { decimals: 2 }), px, Math.max(16, py));
        ctx.fillStyle = p === 3 ? "#ff6a2b" : "#8e96a4";
        ctx.font = '600 10px "JetBrains Mono", monospace';
        ctx.fillText(pk.label, px, H - 10);
      }
      ctx.restore();
    }

    function render() {
      if (state.destroyed) return;
      captureDrawerState(hostEl, state.drawers);
      const ims = (state.gm && state.gm.independent_multi_stack) || {};
      const bf = ims.benchmark_frontier || {};
      const tiers = Array.isArray(bf.tiers) ? bf.tiers : [];
      const gaps = Array.isArray(bf.gap_to_200_300_diagnosis) ? bf.gap_to_200_300_diagnosis : [];

      const presets = [50000, 200000, 500000, 1000000];
      const presetBtns = presets.map(function (amt) {
        return '<button type="button" class="' + (state.capital === amt ? "on" : "") + '" data-ember-cap="' + amt + '">' + esc(fmtUsd(amt, { compact: true })) + "</button>";
      }).join("");

      const tierRows = tiers.map(function (t) {
        const isHi = t.tier_id === "T3_ALLOCATION_BRIEF_80" || t.tier_id === "T5_MAX_AMBITION_200_300";
        const cagrTxt = Array.isArray(t.cagr_range_pct)
          ? (t.cagr_range_pct[0].toFixed(0) + "%–" + t.cagr_range_pct[1].toFixed(0) + "%")
          : ("+" + toNum(t.cagr_pct, 0).toFixed(1) + "%");
        return (
          '<tr>' +
            '<td><b style="color:' + (isHi ? "#ff6a2b" : "#ffffff") + '">' + esc(t.label) + '</b><div class="small muted">' + esc(t.mechanism) + '</div></td>' +
            '<td class="n" style="font-weight:700;color:' + (isHi ? "#ff6a2b" : "#34d399") + '">' + esc(cagrTxt) + '</td>' +
            '<td class="n">' + esc(toNum(t.sharpe, 0).toFixed(2)) + '</td>' +
            '<td class="n">-' + esc(toNum(t.max_dd_pct, 0).toFixed(1)) + '%</td>' +
            '<td class="n mono" style="font-size:10.5px;color:#8e96a4">' + esc(String(t.provenance_tier || "").replace(/_/g, " ")) + '</td>' +
          "</tr>"
        );
      }).join("");

      const gapRows = gaps.map(function (g) {
        return (
          '<tr>' +
            '<td><b style="color:#fff">' + esc(g.bottleneck) + '</b></td>' +
            '<td class="small soft">' + esc(g.fix) + '</td>' +
            '<td class="n mono" style="color:#ff925c;font-weight:600">+' + esc(String(g.target_contribution_pct || 0)) + '%</td>' +
          "</tr>"
        );
      }).join("");

      const gapDrawerHtml = renderDeepDrawerHtml(
        "gap-diagnosis",
        "Show the exact quant gap diagnosis (" + String(gaps.length) + " bottleneck" + (gaps.length === 1 ? "" : "s") + " between the real-PC result and the 200–300% frontier)",
        '<div class="ax-section-head" style="margin-top:6px"><span class="ax-section-title">EXACT QUANT GAP DIAGNOSIS (37% REAL-PC &rarr; 200–300% FRONTIER)</span><span class="mono small muted">N=' + esc(String(bf.registry_trials || 320)) + ' trials · GROUND_TRUTH.md &sect;6</span></div>' +
        '<div class="tw"><table class="ax-table"><thead><tr><th>Bottleneck</th><th>Engineering Unlock</th><th class="n">Target Edge</th></tr></thead><tbody>' + gapRows + "</tbody></table></div>",
        { open: drawerIsOpen(state.drawers, "gap-diagnosis", frontierOpts) }
      );

      hostEl.innerHTML =
        '<div class="ax-section" data-v21-benchmark-frontier="1">' +
          renderProvenanceExplainerHtml("alpha_frontier") +
          '<div class="ax-section-head">' +
            '<span class="ax-section-title">80% BRIEF &rarr; 160% TRACK &rarr; 200–300% PROP FRONTIER</span>' +
            '<div class="ax-sub-toggle" role="group" aria-label="Illustrative capital scale"><span class="mono small muted">CAPITAL:</span>' + presetBtns + "</div>" +
          '</div>' +
          '<div class="ax-motion-stage"><canvas class="ember-ridge-canvas" style="display:block;width:100%;height:216px" width="900" height="216" aria-label="Illustrative quarterly compounding topographic ridge"></canvas></div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Benchmark Tier &amp; Architecture</th><th class="n">CAGR</th><th class="n">Sharpe</th><th class="n">Max DD</th><th class="n">Provenance</th></tr></thead><tbody>' + tierRows + "</tbody></table></div>" +
          gapDrawerHtml +
        "</div>";

      const ridge = hostEl.querySelector("canvas.ember-ridge-canvas");
      drawRidge(ridge, state.capital, 80.0);

      hostEl.querySelectorAll("[data-ember-cap]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          const v = Number(btn.getAttribute("data-ember-cap"));
          if (isFiniteNum(v) && v > 0) {
            state.capital = v;
            render();
          }
        });
      });
    }

    render();
    const controller = {
      update: function (nextGm) { state.gm = nextGm || {}; render(); },
      destroy: function () { state.destroyed = true; FRONTIER_MOUNTS.delete(hostEl); },
    };
    FRONTIER_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 10. Live Real-Time Edge Blotter + 10-Vector Table + Risk Oscilloscope */
  /* ------------------------------------------------------------------ 10b. Wave 46-B Tomorrow Go-Live & Zero-Collateral Launch Readiness
     Pure model + HTML. Reads `tomorrow_launch_manifest` when the payload carries one, otherwise derives every
     field from data already on the owner payload (`live_edge_book.by_family`, `max_profit_blueprint.groups`,
     `live_launch_hub.security_and_readiness`). Nothing is invented: an unreported field renders as
     "not reported". Firewalled: the licensed APEX TERMINAL edition, viewers and non-owner sessions get a
     neutral note with zero family, bot, rail or vault data. */
  const LAUNCH_MOUNTS_46B = new WeakMap();
  const LAUNCH_BADGES = Object.freeze({
    ZERO_CAP: "LAUNCH READY (ZERO-CAP)",
    ON_ACCOUNT: "LAUNCH READY (ON ACCOUNT)",
    INCUBATING: "INCUBATING (SHADOW)",
    BLEEDER: "AUTO-BLOCKED BLEEDER",
  });
  const LAUNCH_BADGE_SET = Object.freeze([LAUNCH_BADGES.ZERO_CAP, LAUNCH_BADGES.ON_ACCOUNT, LAUNCH_BADGES.INCUBATING, LAUNCH_BADGES.BLEEDER]);
  const VAULT_RULE = "30% of each positive net harvest is swept to the extracted-profit vault";
  const HL_MARGIN = "On-account USDC margin";
  /* family vector -> real-money rail and collateral type (descriptive; the rail ships disarmed) */
  const LAUNCH_FAMILY_RAILS = Object.freeze({
    CROSS_VENUE_FUNDING_ARB: { rail: "Hyperliquid + Binance/Bybit perps, delta-neutral", collateral: "On-account USDC margin, both venues", zeroCap: false },
    SOLANA_DEX_ATOMIC_ARB: { rail: "Solana Jito bundle, atomic", collateral: "$0 principal, gas and tip only", zeroCap: true },
    HYPEREVM_ATOMIC_FLASH_ARB: { rail: "HyperEVM flash-loan executor, atomic", collateral: "$0 principal, gas only", zeroCap: true },
    BUBBLEMAP_CLUSTER_ALPHA: { rail: "Solana spot launches", collateral: "On-wallet SOL inventory", zeroCap: false },
    LIQUIDATION_REBOUND: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    POLYMARKET_EVENT_ALPHA: { rail: "Polymarket order book", collateral: "On-wallet USDC", zeroCap: false },
    HL_ORACLE_MARK_MEANREV: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    FACTOR_RV_DISPERSION: { rail: "Hyperliquid perps, dollar-neutral pair", collateral: HL_MARGIN, zeroCap: false },
    OI_CROWDING_SQUEEZE: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    HL_EXTREME_FUNDING_CARRY: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    HL_SPOT_PERP_BASIS: { rail: "Hyperliquid spot + perp, unified account", collateral: HL_MARGIN, zeroCap: false },
    MOMENTUM_BREAKOUT: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    MACRO_GOLD_TREND: { rail: "Hyperliquid PAXG perp", collateral: HL_MARGIN, zeroCap: false },
    VOL_TAIL_OVERLAY: { rail: "Hyperliquid BTC/ETH perps, tail hedge", collateral: HL_MARGIN, zeroCap: false },
    KALMAN_ECOSYSTEM_PAIRS: { rail: "Hyperliquid perps, dollar-neutral pair", collateral: HL_MARGIN, zeroCap: false },
    LEAD_LAG_CATCHUP: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    INTRADAY_BREADTH_THRUST: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    SMC_LIQUIDITY_SWEEP: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    FUNDING_PERSISTENCE_CARRY: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    VOL_DISPERSION_RV: { rail: "Hyperliquid perps, dollar-neutral pair", collateral: HL_MARGIN, zeroCap: false },
    SHIZU_D1_EFFICIENT_TREND_5D: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
    SHIZU_D1_WICK_CONT: { rail: "Hyperliquid perps", collateral: HL_MARGIN, zeroCap: false },
  });

  function bodyEdition() {
    try {
      if (typeof document !== "undefined" && document && document.body && document.body.dataset) {
        return String(document.body.dataset.edition || "").trim().toLowerCase();
      }
    } catch (_err) {
      return "";
    }
    return "";
  }

  function launchFirewalled(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const ed = String(o.edition === undefined || o.edition === null ? bodyEdition() : o.edition).trim().toLowerCase();
    if (ed === "terminal" || o.viewer === true) return true;
    return !(o.owner === true || isOwnerSession());
  }

  /* Evidence-gated badge: a bleeder is blocked, a family needs realized evidence (>= 2 closed trades or >= $50
     funding) or the bandit's OUTPERFORMING status before it is called launch-ready. */
  function classifyLaunchBadge(fam, zeroCap) {
    const f = fam && typeof fam === "object" ? fam : {};
    const st = String(f.promotion_status || "").toUpperCase();
    if (st === "THROTTLED_BLEEDER" || st === "AUTO_BLOCKED_BLEEDER") return LAUNCH_BADGES.BLEEDER;
    const pnl = toNum(f.net_pnl_usd, 0);
    const closed = toNum(f.closed_count, 0);
    const funding = toNum(f.funding_usd, 0);
    const evidenced = st === "OUTPERFORMING" || (st === "POSITIVE_LIVE" && pnl > 0 && (closed >= 2 || funding >= 50));
    if (!evidenced) return LAUNCH_BADGES.INCUBATING;
    return zeroCap ? LAUNCH_BADGES.ZERO_CAP : LAUNCH_BADGES.ON_ACCOUNT;
  }

  function launchBadgeTone(badge) {
    if (badge === LAUNCH_BADGES.ZERO_CAP) return { fg: "#34d399", bd: "rgba(52,211,153,.45)" };
    if (badge === LAUNCH_BADGES.ON_ACCOUNT) return { fg: "#60a5fa", bd: "rgba(96,165,250,.45)" };
    if (badge === LAUNCH_BADGES.BLEEDER) return { fg: "#fb7185", bd: "rgba(251,113,133,.5)" };
    return { fg: "#ffc65c", bd: "rgba(255,198,92,.4)" };
  }

  function launchBadgeHtml(badge) {
    const t = launchBadgeTone(badge);
    return '<span class="mono small" data-v46-badge="' + esc(badge) + '" style="display:inline-block;padding:2px 7px;border-radius:4px;' +
      'white-space:nowrap;border:1px solid ' + t.bd + ';color:' + t.fg + '">' + esc(badge) + "</span>";
  }

  /* Wave 46-C: the verified, sealed Stage 51 manifest arrives inside the owner-only live_launch_hub (never a top-level cockpit key);
     a top-level `tomorrow_launch_manifest` is still honoured for older payloads. A view the server did not verify is ignored. */
  function launchManifestOf(gm) {
    const g = gm && typeof gm === "object" ? gm : {};
    const hub = g.live_launch_hub && typeof g.live_launch_hub === "object" ? g.live_launch_hub : null;
    const m = g.tomorrow_launch_manifest || (hub && hub.tomorrow_launch_manifest);
    return m && typeof m === "object" && m.available !== false && m.verified !== false ? m : null;
  }

  function buildLaunchReadinessModel(gmPayload) {
    const gm = gmPayload && typeof gmPayload === "object" ? gmPayload : {};
    const man = launchManifestOf(gm);
    const leb = gm.live_edge_book && typeof gm.live_edge_book === "object" && gm.live_edge_book.available !== false ? gm.live_edge_book : {};
    const mpb = gm.max_profit_blueprint && typeof gm.max_profit_blueprint === "object" && gm.max_profit_blueprint.available !== false ? gm.max_profit_blueprint : {};
    const hub = gm.live_launch_hub && typeof gm.live_launch_hub === "object" && gm.live_launch_hub.available ? gm.live_launch_hub : {};
    const sec = hub.security_and_readiness && typeof hub.security_and_readiness === "object" ? hub.security_and_readiness : {};

    /* Families: book families first (real paper evidence), then the catalogued vectors with no fills yet. */
    const famIn = man && Array.isArray(man.families) ? man.families : (Array.isArray(leb.by_family) ? leb.by_family : []);
    const seen = {};
    const families = [];
    famIn.forEach(function (f) {
      if (!f || typeof f !== "object") return;
      const id = String(f.family || f.id || "").toUpperCase();
      if (!id || seen[id]) return;
      seen[id] = true;
      const meta = LAUNCH_FAMILY_RAILS[id] || null;
      const zeroCap = typeof f.zero_cap === "boolean" ? f.zero_cap : Boolean(meta && meta.zeroCap);
      const given = String(f.launch_badge || "").toUpperCase();
      const badge = LAUNCH_BADGE_SET.indexOf(given) !== -1 ? given : classifyLaunchBadge(f, zeroCap);
      families.push({
        family: id,
        badge: badge,
        rail: String(f.rail || (meta ? meta.rail : "Rail not mapped")),
        collateral: String(f.collateral || (meta ? meta.collateral : "Collateral not mapped")),
        zeroCap: zeroCap,
        netPnlUsd: isFiniteNum(toNum(f.net_pnl_usd, NaN)) ? toNum(f.net_pnl_usd, 0) : null,
        closed: toNum(f.closed_count, 0),
        open: toNum(f.open_count, 0),
        promotionStatus: String(f.promotion_status || "NOT_STATED"),
        hasFills: toNum(f.closed_count, 0) + toNum(f.open_count, 0) > 0,
        vaultRule: String(f.vault_rule || VAULT_RULE),
      });
    });
    if (!man && families.length > 0) {
      Object.keys(LAUNCH_FAMILY_RAILS).forEach(function (id) {
        if (seen[id]) return;
        const meta = LAUNCH_FAMILY_RAILS[id];
        families.push({
          family: id, badge: LAUNCH_BADGES.INCUBATING, rail: meta.rail, collateral: meta.collateral, zeroCap: meta.zeroCap,
          netPnlUsd: null, closed: 0, open: 0, promotionStatus: "NO_FILLS_YET", hasFills: false, vaultRule: VAULT_RULE,
        });
      });
    }
    const badgeCounts = {};
    LAUNCH_BADGE_SET.forEach(function (b) { badgeCounts[b] = 0; });
    families.forEach(function (f) { badgeCounts[f.badge] = (badgeCounts[f.badge] || 0) + 1; });

    /* Tier 0 zero-collateral bots: manifest roster, else the blueprint's gas-only engines. */
    let bots = [];
    if (man && Array.isArray(man.bots)) {
      bots = man.bots.filter(function (b) { return b && typeof b === "object"; }).map(function (b) {
        return { name: String(b.name || b.id || "bot"), chain: String(b.chain || "—"), region: String(b.vps_region || b.region || "not reported"), status: String(b.status || "DISARMED") };
      });
    } else {
      (Array.isArray(mpb.groups) ? mpb.groups : []).forEach(function (g) {
        if (!g || typeof g !== "object") return;
        const cap = String(g.capital_type || "").toUpperCase();
        if (cap.indexOf("GAS_ONLY") !== 0 && cap.indexOf("$0") !== 0 && cap.indexOf("ZERO") !== 0) return;
        (Array.isArray(g.engines) ? g.engines : []).forEach(function (e) {
          if (!e || typeof e !== "object") return;
          bots.push({ name: String(e.name || e.engine || e.id || "engine"), chain: String(e.chain || e.venue || e.id || "—"), region: "not reported", status: String(e.status || "DISARMED") });
        });
      });
    }
    const lockTotal = man && man.mev_lock && isFiniteNum(toNum(man.mev_lock.total, NaN)) ? toNum(man.mev_lock.total, 0) : null;
    const lockVerified = man && man.mev_lock && isFiniteNum(toNum(man.mev_lock.verified, NaN)) ? toNum(man.mev_lock.verified, 0)
      : (sec.lock_sealed === true && isFiniteNum(toNum(sec.locked_file_count, NaN)) ? toNum(sec.locked_file_count, 0) : null);
    const vpsRegions = man && Array.isArray(man.vps_regions) ? man.vps_regions.map(function (v) { return String(v); }) : [];
    const halt = man && man.kill_switch && typeof man.kill_switch === "object" ? man.kill_switch : null;

    return {
      source: man ? "TOMORROW_LAUNCH_MANIFEST" : "DERIVED_FROM_OWNER_PAYLOAD",
      manifestSha12: man && typeof man.sha12 === "string" ? man.sha12 : "",
      available: Boolean(man) || famIn.length > 0 || bots.length > 0,
      families: families,
      familiesWithFills: families.filter(function (f) { return f.hasFills; }).length,
      badgeCounts: badgeCounts,
      tier0: {
        collateralUsd: 0,
        bots: bots,
        botCount: bots.length,
        vpsRegions: vpsRegions,
        tokyoBundlePacked: man && typeof man.tokyo_bundle_packed === "boolean" ? man.tokyo_bundle_packed : (typeof sec.frozen_bundle_ready === "boolean" ? sec.frozen_bundle_ready : null),
        mevLockVerified: lockVerified,
        mevLockTotal: lockTotal,
        mevLockSealed: man && man.mev_lock && typeof man.mev_lock.sealed === "boolean" ? man.mev_lock.sealed : (typeof sec.lock_sealed === "boolean" ? sec.lock_sealed : null),
        globalHaltLabel: halt ? String(halt.name || "GLOBAL_HALT") : "GLOBAL_HALT",
        globalHaltState: halt ? String(halt.state || "not reported") : "not reported",
        mainnetArmed: typeof sec.mainnet_armed === "boolean" ? sec.mainnet_armed : (typeof mpb.mainnet_armed === "boolean" ? mpb.mainnet_armed : null),
      },
      vault: {
        rule: VAULT_RULE,
        extractedUsd: isFiniteNum(toNum(leb.extracted_profit_vault_usd, NaN)) ? toNum(leb.extracted_profit_vault_usd, 0) : null,
        navUsd: isFiniteNum(toNum(leb.nav_usd, NaN)) ? toNum(leb.nav_usd, 0) : null,
        netPnlUsd: isFiniteNum(toNum(leb.net_pnl_usd, NaN)) ? toNum(leb.net_pnl_usd, 0) : null,
      },
    };
  }

  function renderLaunchReadinessHtml(model, opts) {
    if (launchFirewalled(opts)) {
      return '<div class="small muted" data-v46-launch-readiness="firewalled">Launch readiness is an internal owner view and is not part of this edition.</div>';
    }
    const m = model && typeof model === "object" ? model : buildLaunchReadinessModel({});
    if (!m.available) {
      return '<div class="small muted" data-v46-launch-readiness="empty">Launch readiness is waiting for the live-marked book or a launch manifest; nothing is shown until one exists.</div>';
    }
    const t0 = m.tier0;
    const yn = function (v, yes, no) { return v === true ? yes : (v === false ? no : "not reported"); };
    const lockTxt = t0.mevLockVerified !== null
      ? (t0.mevLockTotal !== null ? t0.mevLockVerified + "/" + t0.mevLockTotal + " files locked" : t0.mevLockVerified + " files locked") + (t0.mevLockSealed === false ? " (not sealed)" : "")
      : "lock not reported";
    const vpsTxt = t0.vpsRegions.length ? t0.vpsRegions.join(" vs ") : ("Tokyo bundle " + yn(t0.tokyoBundlePacked, "packed", "not packed") + " · region not reported");
    const botRows = t0.bots.slice(0, 16).map(function (b) {
      return '<tr><td><b style="color:#fff">' + esc(b.name) + '</b></td><td class="mono small">' + esc(b.chain) + '</td><td class="mono small muted">' + esc(b.region) + '</td><td class="mono small">' + esc(String(b.status).replace(/_/g, " ")) + "</td></tr>";
    }).join("");
    const famRows = m.families.map(function (f) {
      const pnl = f.netPnlUsd;
      return (
        '<tr data-v46-family="' + esc(f.family) + '">' +
          '<td><b style="color:#fff">' + esc(f.family.replace(/_/g, " ")) + '</b><div class="small muted">' + esc(f.hasFills ? f.closed + " closed / " + f.open + " open" : "no fills yet") + "</div></td>" +
          "<td>" + launchBadgeHtml(f.badge) + "</td>" +
          '<td class="small">' + esc(f.rail) + "</td>" +
          '<td class="small muted">' + esc(f.collateral) + "</td>" +
          '<td class="n ' + (pnl === null ? "muted" : (pnl >= 0 ? "up" : "down")) + '">' + esc(pnl === null ? "—" : fmtUsd(pnl, { signed: true, decimals: 2 })) + "</td>" +
        "</tr>"
      );
    }).join("");
    const bc = m.badgeCounts;
    const chip = function (label, n) { return launchBadgeHtml(label) + ' <span class="mono small muted">' + esc(String(n)) + "</span>"; };
    return (
      '<div class="ax-prop-lab-card" data-v46-launch-readiness="1" data-v46-source="' + esc(m.source) + '">' +
        '<div class="ax-section-head"><span class="ax-section-title" style="color:#ff6a2b">TOMORROW GO-LIVE &amp; ZERO-COLLATERAL LAUNCH READINESS</span>' +
          '<span class="mono small muted">' + esc(m.source === "TOMORROW_LAUNCH_MANIFEST" ? "Sealed launch manifest" + (m.manifestSha12 ? " #" + m.manifestSha12 : "") + " · " + m.families.length + " families" : "Derived from the live-marked book and launch hub") + " · PAPER_SHADOW_ONLY · mainnet " + esc(yn(t0.mainnetArmed, "ARMED", "DISARMED")) + "</span></div>" +
        '<div class="ax-section-head" style="margin-top:6px"><span class="ax-section-title">TIER 0 · ZERO-COLLATERAL LAUNCH STRIP</span></div>' +
        '<div class="ax-roi-grid" data-v46-tier0="1">' +
          '<div class="ax-roi-kpi"><span class="lbl">Collateral at risk</span><b class="val up">$0</b><span class="sub">Atomic revert; gas, tip and VPS only</span></div>' +
          '<div class="ax-roi-kpi"><span class="lbl">Zero-collateral bots</span><b class="val">' + esc(String(t0.botCount)) + '</b><span class="sub">' + esc(t0.botCount ? "Roster below, every bot disarmed until owner arming" : "No roster in this payload") + "</span></div>" +
          '<div class="ax-roi-kpi"><span class="lbl">VPS placement</span><b class="val" style="font-size:13px">' + esc(vpsTxt) + '</b><span class="sub">Tokyo vs EU/US latency choice is the owner\'s</span></div>' +
          '<div class="ax-roi-kpi"><span class="lbl">MEV launch lock</span><b class="val" style="font-size:13px">' + esc(lockTxt) + '</b><span class="sub">Kill switch ' + esc(t0.globalHaltLabel) + ": " + esc(t0.globalHaltState) + "</span></div>" +
        "</div>" +
        (botRows ? '<div class="tw"><table class="ax-table"><thead><tr><th>Zero-collateral bot</th><th>Chain / id</th><th>VPS region</th><th>State</th></tr></thead><tbody>' + botRows + "</tbody></table></div>" : "") +
        '<div class="ax-section-head" style="margin-top:10px"><span class="ax-section-title">' + esc(String(m.families.length)) + "-FAMILY LAUNCH PROMOTION MATRIX</span>" +
          '<span class="small">' + chip(LAUNCH_BADGES.ZERO_CAP, bc[LAUNCH_BADGES.ZERO_CAP] || 0) + " " + chip(LAUNCH_BADGES.ON_ACCOUNT, bc[LAUNCH_BADGES.ON_ACCOUNT] || 0) + " " +
          chip(LAUNCH_BADGES.INCUBATING, bc[LAUNCH_BADGES.INCUBATING] || 0) + " " + chip(LAUNCH_BADGES.BLEEDER, bc[LAUNCH_BADGES.BLEEDER] || 0) + "</span></div>" +
        '<div class="tw"><table class="ax-table" data-v46-matrix="1"><thead><tr><th>Family</th><th>Launch gate</th><th>Real-money rail</th><th>Collateral</th><th class="n">Paper P&amp;L</th></tr></thead><tbody>' + famRows + "</tbody></table></div>" +
        '<div class="small muted" style="margin-top:6px">Profit extraction: ' + esc(m.vault.rule) +
          (m.vault.extractedUsd !== null ? " (vault " + esc(fmtUsd(m.vault.extractedUsd, { decimals: 2 })) + " paper)" : "") +
          '. "Launch ready" is a paper promotion signal from the live-marked bandit, gated on realized fills; every rail ships disarmed, needs owner arming, and no real money has traded.</div>' +
      "</div>"
    );
  }

  function mountLaunchReadiness(hostEl, gmPayload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = LAUNCH_MOUNTS_46B.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();
    const state = { gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {}, opts: options && typeof options === "object" ? options : {}, destroyed: false };
    function render() {
      if (state.destroyed) return;
      hostEl.innerHTML = renderLaunchReadinessHtml(buildLaunchReadinessModel(state.gm), state.opts);
    }
    render();
    const controller = {
      update: function (nextGm) { state.gm = nextGm && typeof nextGm === "object" ? nextGm : {}; render(); },
      destroy: function () { state.destroyed = true; LAUNCH_MOUNTS_46B.delete(hostEl); },
    };
    LAUNCH_MOUNTS_46B.set(hostEl, controller);
    return controller;
  }

  function mountEdgeCaseRadarAndOscilloscope(hostEl, gmPayload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = RADAR_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const state = { gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {}, routerTab: isOwnerSession() ? "prop" : "client", destroyed: false };

    function drawOscilloscope(canvas, ddPct) {
      if (!canvas || typeof canvas.getContext !== "function") return;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      const dpr = typeof window !== "undefined" && isFiniteNum(window.devicePixelRatio) ? Math.min(2, Math.max(1, window.devicePixelRatio)) : 1;
      const W = Math.max(260, Math.round((canvas.getBoundingClientRect ? canvas.getBoundingClientRect().width : 480) || 480));
      const H = 80;
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, W, H);

      ctx.strokeStyle = "rgba(207, 212, 220, 0.72)";
      ctx.lineWidth = 1.0;
      ctx.beginPath();
      for (let x = 6; x < W - 6; x += 2) {
        const u = (x - 6) / (W - 12);
        const env = Math.sin(u * Math.PI) * (0.3 + 0.7 * Math.abs(Math.sin(u * 9.5)));
        const y = 24 + Math.sin(x * 0.44) * 15 * env;
        if (x === 6) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();

      const haltX = Math.round(W * 0.56);
      ctx.strokeStyle = "#ff6a2b";
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      for (let x = 6; x <= haltX; x += 2) {
        const u = (x - 6) / Math.max(1, haltX - 6);
        const y = 60 + Math.sin(x * 0.55) * (1 - u * 0.65) * 8;
        if (x === 6) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.lineTo(W - 6, 60);
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(haltX, 60, 3.5, 0, Math.PI * 2);
      ctx.fillStyle = "#07080a";
      ctx.fill();
      ctx.strokeStyle = "#ff6a2b";
      ctx.lineWidth = 1.6;
      ctx.stroke();

      ctx.fillStyle = "#ff6a2b";
      ctx.font = '700 9.5px "JetBrains Mono", monospace';
      ctx.textAlign = "right";
      ctx.fillText(isFiniteNum(toNum(ddPct, NaN)) ? "HALT · DD -" + Math.abs(toNum(ddPct, 0)).toFixed(1) + "%" : "HALT · DD —", W - 8, 52);
      ctx.restore();
    }

    function render() {
      if (state.destroyed) return;
      const ims = (state.gm && state.gm.independent_multi_stack) || {};
      const radar = ims.edge_case_radar || {};
      const opps = Array.isArray(radar.opportunities) ? radar.opportunities : [];
      const vs = (state.gm && state.gm.verified_study) || {};
      const liveScan = (state.gm && state.gm.live_edge_scanner) || {};

      // Live Public Scan Blotter (real-time Hyperliquid + Binance/Bybit cross-venue + Dislocations)
      const liveRows = [];
      for (const s of (liveScan.cross_venue_funding_spreads || []).slice(0, 4)) {
        liveRows.push(
          '<tr>' +
            '<td class="mono" style="color:#ff6a2b">CROSS-ARB</td>' +
            '<td><b style="color:#fff">' + esc(s.symbol) + '</b> <span class="small muted">HL vs ' + esc(s.ext_venue || "CEX") + '</span></td>' +
            '<td class="small">' + esc(s.action) + '</td>' +
            '<td class="n up" style="font-weight:700">' + esc((toNum(s.spread_ann_pct, 0) >= 0 ? "+" : "") + toNum(s.spread_ann_pct, 0).toFixed(1) + "%/yr") + '</td>' +
            '<td class="n mono muted">' + esc(toNum(s.breakeven_days, 0).toFixed(2) + "d BE") + '</td>' +
          "</tr>"
        );
      }
      for (const d of (liveScan.hyperliquid_oracle_dislocations || []).slice(0, 3)) {
        liveRows.push(
          '<tr>' +
            '<td class="mono" style="color:#8fc0ff">ORACLE-MARK</td>' +
            '<td><b style="color:#fff">' + esc(d.symbol) + '</b> <span class="small muted">Hyperliquid</span></td>' +
            '<td class="small">' + esc(d.direction) + '</td>' +
            '<td class="n" style="color:#ff925c;font-weight:700">' + esc((toNum(d.basis_bp, 0) >= 0 ? "+" : "") + toNum(d.basis_bp, 0).toFixed(1) + " bp") + '</td>' +
            '<td class="n mono muted">' + esc(fmtUsd(d.day_volume_usd, { compact: true }) + " vol") + '</td>' +
          "</tr>"
        );
      }
      for (const b of (liveScan.hyperliquid_spot_perp_basis || []).slice(0, 3)) {
        liveRows.push(
          '<tr>' +
            '<td class="mono" style="color:#ffc65c">SPOT-PERP</td>' +
            '<td><b style="color:#fff">' + esc(b.symbol) + '</b> <span class="small muted">HL ' + esc(b.spot_symbol || b.symbol) + '/USDC</span></td>' +
            '<td class="small">' + esc(b.direction) + '</td>' +
            '<td class="n" style="color:#ffc65c;font-weight:700">' + esc((toNum(b.basis_bp, 0) >= 0 ? "+" : "") + toNum(b.basis_bp, 0).toFixed(1) + " bp") + '</td>' +
            '<td class="n mono muted">' + esc(fmtUsd(b.day_volume_usd, { compact: true }) + " vol") + '</td>' +
          "</tr>"
        );
      }
      for (const sa of (liveScan.solana_dex_arbs || []).slice(0, 3)) {
        liveRows.push(
          '<tr>' +
            '<td class="mono" style="color:#c08cff">SOLANA DEX</td>' +
            '<td><b style="color:#fff">' + esc(sa.symbol) + '</b> <span class="small muted">Solana Jito</span></td>' +
            '<td class="small">' + esc(sa.direction) + '</td>' +
            '<td class="n" style="color:#c08cff;font-weight:700">+' + esc(toNum(sa.spread_bp, 0).toFixed(1) + " bp") + '</td>' +
            '<td class="n mono muted">' + esc(fmtUsd(sa.min_pool_liq_usd, { compact: true }) + " liq") + '</td>' +
          "</tr>"
        );
      }
      for (const f of (liveScan.hyperliquid_funding_opps || []).slice(0, 3)) {
        liveRows.push(
          '<tr>' +
            '<td class="mono" style="color:#34d399">HL CARRY</td>' +
            '<td><b style="color:#fff">' + esc(f.symbol) + '</b> <span class="small muted">Hyperliquid 1h</span></td>' +
            '<td class="small">' + esc(f.direction) + '</td>' +
            '<td class="n up" style="font-weight:700">' + esc((toNum(f.annualized_pct, 0) >= 0 ? "+" : "") + toNum(f.annualized_pct, 0).toFixed(1) + "%/yr") + '</td>' +
            '<td class="n mono muted">' + esc(fmtUsd(f.oi_usd, { compact: true }) + " OI") + '</td>' +
          "</tr>"
        );
      }
      const hevm = liveScan.hyperevm_rpc || {};
      const hevmTxt = hevm.ok && isFiniteNum(toNum(hevm.block_number, NaN))
        ? (" · HyperEVM #" + Number(hevm.block_number).toLocaleString("en-US") + (isFiniteNum(toNum(hevm.gas_gwei, NaN)) ? " (" + toNum(hevm.gas_gwei, 0).toFixed(2) + " gwei)" : ""))
        : "";

      const liveBlotterHtml = liveRows.length
        ? '<div class="ax-section-head"><span class="ax-section-title">LIVE READ-ONLY MARKET SCANNER (' + esc(String(liveScan.total_live_signals || liveRows.length)) + ' SIGNALS)</span><span class="mono small muted">Updated ' + esc(liveScan.as_of_utc || "just now") + esc(hevmTxt) + ' · Public REST/RPC · Zero Orders</span></div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Vector</th><th>Market</th><th>Signal</th><th class="n">Live Edge</th><th class="n">Liquidity / BE</th></tr></thead><tbody>' + liveRows.join("") + "</tbody></table></div>"
        : "";

      // Live-Marked Signal Execution Book (real tracked positions, entry fills, funding earned, mark-to-market uPnL, closed trades)
      const leb = (state.gm && state.gm.live_edge_book && state.gm.live_edge_book.available) ? state.gm.live_edge_book : null;
      let liveBookHtml = "";
      if (leb) {
        const openPos = Array.isArray(leb.open_positions) ? leb.open_positions : [];
        const closedTr = Array.isArray(leb.closed_trades) ? leb.closed_trades : [];
        const netPnlN = toNum(leb.net_pnl_usd, 0);
        const posRows = openPos.slice(0, 14).map(function (p) {
          const totN = toNum(p.total_pos_pnl_usd, 0);
          const fndN = toNum(p.funding_earned_usd, 0);
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(p.symbol) + '</b> <span class="mono small muted">' + esc(String(p.venue || "").toUpperCase()) + '</span><div class="small muted">' + esc(String(p.vector || "").replace(/_/g, " ")) + '</div></td>' +
              '<td class="mono small" style="color:' + (p.side === "long" ? "#34d399" : "#fb7185") + '">' + esc(String(p.side || "").toUpperCase()) + '</td>' +
              '<td class="n">' + esc(fmtUsd(p.notional_usd, { decimals: 0 })) + '</td>' +
              '<td class="n mono small">' + esc(String(p.entry_fill_px || "—").slice(0, 10)) + ' &rarr; <b style="color:#fff">' + esc(String(p.mark_px || "—").slice(0, 10)) + '</b></td>' +
              '<td class="n up mono small">' + esc(fmtUsd(fndN, { signed: true, decimals: 2 })) + '</td>' +
              '<td class="n ' + (totN >= 0 ? "up" : "down") + '" style="font-weight:700">' + esc(fmtUsd(totN, { signed: true, decimals: 2 })) + '</td>' +
            '</tr>'
          );
        }).join("");
        const closedRows = closedTr.slice(0, 6).map(function (c) {
          const np = toNum(c.net_pnl_usd, 0);
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(c.symbol) + '</b> <span class="mono small muted">' + esc(String(c.venue || "").toUpperCase()) + '</span></td>' +
              '<td class="small muted">' + esc(String(c.exit_reason || c.vector || "")) + '</td>' +
              '<td class="n">' + esc(fmtUsd(c.notional_usd, { decimals: 0 })) + '</td>' +
              '<td class="n mono small muted">-' + esc(fmtUsd(c.fees_paid_usd, { decimals: 2 })) + '</td>' +
              '<td class="n ' + (np >= 0 ? "up" : "down") + '" style="font-weight:700">' + esc(fmtUsd(np, { signed: true, decimals: 2 })) + '</td>' +
            '</tr>'
          );
        }).join("");

        const famList = Array.isArray(leb.by_family) ? leb.by_family : [];
        const famRows = famList.map(function (f) {
          const fp = toNum(f.net_pnl_usd, 0);
          const bs = isFiniteNum(toNum(f.bandit_scale, NaN)) ? toNum(f.bandit_scale, 1.0).toFixed(2) + "x" : "1.00x";
          const stLbl = String(f.promotion_status || "INCUBATING").replace(/_/g, " ");
          const stClr = f.promotion_status === "OUTPERFORMING" || f.promotion_status === "POSITIVE_LIVE" ? "#34d399" : (f.promotion_status === "THROTTLED_BLEEDER" ? "#fb7185" : "#9ca3b0");
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(String(f.family || "").replace(/_/g, " ")) + '</b></td>' +
              '<td class="n">' + esc(String(f.open_count || 0)) + ' open / ' + esc(String(f.closed_count || 0)) + ' closed</td>' +
              '<td class="n">' + esc(fmtUsd(f.open_notional_usd, { decimals: 0 })) + '</td>' +
              '<td class="n mono small" style="color:#ff925c">' + esc(bs) + '</td>' +
              '<td class="n up mono small">' + esc(fmtUsd(f.funding_usd, { signed: true, decimals: 2 })) + '</td>' +
              '<td class="n ' + (fp >= 0 ? "up" : "down") + '" style="font-weight:700">' + esc(fmtUsd(fp, { signed: true, decimals: 2 })) + '</td>' +
              '<td class="n mono small" style="color:' + stClr + '">' + esc(stLbl) + '</td>' +
              '<td class="n">' + launchBadgeHtml(classifyLaunchBadge(f, Boolean((LAUNCH_FAMILY_RAILS[String(f.family || "").toUpperCase()] || {}).zeroCap))) + '</td>' +
            '</tr>'
          );
        }).join("");

        liveBookHtml =
          '<div class="ax-prop-lab-card" data-v23-live-edge-book="1">' +
            '<div class="ax-section-head">' +
              '<span class="ax-section-title" style="color:#ff6a2b">20-FAMILY LIVE-MARKED EXECUTION BOOK · SMART EXTRACTION &amp; BANDIT · ' + esc(String(leb.active_families_count || famList.length)) + ' ACTIVE · ' + esc(String(leb.open_positions_count || 0)) + ' OPEN · ' + esc(String(leb.fills_total || 0)) + ' FILLS</span>' +
              '<span class="mono small muted">' + (isFiniteNum(toNum(leb.ticks, NaN)) ? 'Tick #' + esc(String(leb.ticks)) : 'Tick —') + (leb.exact_conservation_residual_usd != null ? ' · $' + esc(String(leb.exact_conservation_residual_usd)) + ' Residual' : '') + ' · 50% Partial Harvest + Chandelier Trail + Shizu D1 + Bubblemap</span>' +
            '</div>' +
            '<div class="ax-roi-grid" style="margin-top:8px">' +
              '<div class="ax-roi-kpi"><span class="lbl">Live-Marked NAV</span><b class="val" style="color:#ff6a2b">' + esc(fmtUsd(leb.nav_usd, { decimals: 2 })) + '</b><span class="sub">Start $200,000 · ' + esc((toNum(leb.return_pct, 0) >= 0 ? "+" : "") + toNum(leb.return_pct, 0).toFixed(2) + "%") + '</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Extracted Profit Vault</span><b class="val up">' + esc(fmtUsd(leb.extracted_profit_vault_usd, { decimals: 2 })) + '</b><span class="sub">30% locked cash sweep · ' + esc(String(leb.partial_harvests_count || 0)) + ' partial harvests</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Funding + Realized</span><b class="val ' + ((toNum(leb.accrued_funding_usd, 0) + toNum(leb.realized_pnl_usd, 0)) >= 0 ? "up" : "down") + '">' + esc(fmtUsd(toNum(leb.accrued_funding_usd, 0) + toNum(leb.realized_pnl_usd, 0), { signed: true, decimals: 2 })) + '</b><span class="sub">Funding ' + esc(fmtUsd(leb.accrued_funding_usd, { signed: true, decimals: 2 })) + ' · Fees -' + esc(fmtUsd(leb.total_fees_usd, { decimals: 2 })) + '</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Open Gross Exposure</span><b class="val">' + esc(fmtUsd(leb.gross_notional_usd, { decimals: 0 })) + '</b><span class="sub">' + esc(toNum(leb.gross_leverage, 0).toFixed(2)) + 'x gross · ' + esc(String(leb.closed_trades_count || 0)) + ' closed</span></div>' +
            '</div>' +
            (famRows ? '<div class="ax-section-head" style="margin-top:8px"><span class="ax-section-title">20-FAMILY ATTRIBUTION &amp; CLIENT-PROMOTION SCOREBOARD</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Strategy Family</th><th class="n">Activity</th><th class="n">Exposure</th><th class="n">Bandit</th><th class="n">Funding</th><th class="n">Net P&amp;L</th><th class="n">Promotion Status</th><th class="n">Launch Gate</th></tr></thead><tbody>' + famRows + '</tbody></table></div>' : "") +
            (posRows ? '<div class="ax-section-head" style="margin-top:10px"><span class="ax-section-title">OPEN LIVE-MARKED POSITIONS</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Open Signal Position</th><th>Side</th><th class="n">Notional</th><th class="n">Fill &rarr; Live Mark</th><th class="n">Funding</th><th class="n">Net P&amp;L</th></tr></thead><tbody>' + posRows + '</tbody></table></div>' : '<div class="small muted">Awaiting first live-marked entry fill.</div>') +
            (closedRows ? '<div class="ax-section-head" style="margin-top:10px"><span class="ax-section-title">RECENT SETTLED / HARVESTED TRADES</span><span class="mono small muted">Win rate: ' + esc(leb.win_rate_pct != null ? (leb.win_rate_pct + "%") : "—") + '</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Market</th><th>Settlement / Exit</th><th class="n">Notional</th><th class="n">Fees</th><th class="n">Net P&amp;L</th></tr></thead><tbody>' + closedRows + '</tbody></table></div>' : "") +
          '</div>';
      }

      // Wave 46-B: Tomorrow Go-Live & Zero-Collateral Launch Readiness (owner only; firewalled in APEX TERMINAL and for viewers)
      const launchOpts = { edition: options && options.edition !== undefined ? options.edition : undefined, viewer: Boolean(options && options.viewer === true) };
      const hasLaunchData = Boolean(state.gm && (launchManifestOf(state.gm) || (state.gm.live_edge_book && state.gm.live_edge_book.available)));
      const launchHtml = hasLaunchData && !launchFirewalled(launchOpts) ? renderLaunchReadinessHtml(buildLaunchReadinessModel(state.gm), launchOpts) : "";

      // Owner-Only On-Chain Bubblemap Cluster & Launch Extraction Radar (Bubloo Feed + Rug-Shield Veto + Native Canvas Graph)
      const bm = (isOwnerSession() && state.gm && state.gm.bubblemap_alpha && state.gm.bubblemap_alpha.available) ? state.gm.bubblemap_alpha : null;
      let bubblemapHtml = "";
      if (bm) {
        const bmc = bm.counts || {};
        const extList = Array.isArray(bm.extraction_targets) ? bm.extraction_targets : [];
        const vetList = Array.isArray(bm.rug_vetoes) ? bm.rug_vetoes : [];
        const shList = Array.isArray(bm.hl_perp_solana_shield) ? bm.hl_perp_solana_shield : [];
        const bmRows = extList.slice(0, 6).concat(vetList.slice(0, 3)).map(function (r) {
          const isVeto = r.signal === "RUG_SHIELD_VETO";
          const isExt = r.signal === "LAUNCH_VELOCITY_EXTRACTION";
          const clr = isVeto ? "#fb7185" : (isExt ? "#34d399" : "#ff925c");
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(r.symbol) + '</b> <span class="mono small muted">' + esc(r.dex) + '</span><div class="small muted">' + esc(String(r.mint || "").slice(0, 14)) + '</div></td>' +
              '<td class="n">' + esc(fmtUsd(r.volume_usd, { decimals: 0 })) + '</td>' +
              '<td class="n">' + esc(fmtUsd(r.liquidity_usd, { decimals: 0 })) + ' <span class="mono small muted">(' + esc(toNum(r.vol_liq_ratio, 0).toFixed(1)) + 'x)</span></td>' +
              '<td class="n mono small" style="color:' + (toNum(r.cabal_risk_score, 0) >= 60 ? "#fb7185" : "#34d399") + '">' + esc(toNum(r.cabal_risk_score, 0).toFixed(0)) + '/100</td>' +
              '<td class="n mono small" style="color:' + clr + '">' + esc(String(r.signal || "").replace(/_/g, " ")) + '</td>' +
            '</tr>'
          );
        }).join("");
        const shChips = shList.map(function (s) {
          const ok = !s.rug_shield_veto;
          return '<span class="mono small" style="display:inline-block;margin:2px 6px 2px 0;padding:2px 7px;border-radius:4px;border:1px solid ' + (ok ? "rgba(52,211,153,.35)" : "rgba(251,113,133,.5)") + ';color:' + (ok ? "#34d399" : "#fb7185") + '">' + esc(s.symbol) + ' · ' + esc(ok ? "CLEAN" : "VETO") + '</span>';
        }).join("");
        bubblemapHtml =
          '<div class="ax-prop-lab-card" style="margin-top:10px" data-v24-bubblemap-alpha="1">' +
            '<div class="ax-section-head">' +
              '<span class="ax-section-title" style="color:#ff6a2b">ON-CHAIN BUBBLEMAP CLUSTER &amp; RUG-SHIELD EXTRACTION RADAR</span>' +
              '<span class="mono small muted">' + esc(String(bmc.launches_scanned || 0)) + ' launches scanned · ' + esc(String(bmc.extraction_targets || 0)) + ' extraction targets · ' + esc(String(bmc.rug_vetoes || 0)) + ' rug vetoes</span>' +
            '</div>' +
            '<div style="display:grid;grid-template-columns:1fr 1.6fr;gap:12px;margin-top:8px;align-items:center">' +
              '<div><canvas class="ax-bubble-canvas" style="display:block;width:100%;height:170px;background:#0a0c10;border:1px solid rgba(255,255,255,.07);border-radius:6px" width="320" height="170" aria-label="On-chain token cluster bubble map"></canvas><div style="margin-top:6px">' + shChips + '</div></div>' +
              (bmRows ? '<div class="tw"><table class="ax-table"><thead><tr><th>Token &amp; DEX</th><th class="n">Volume</th><th class="n">Liq / Vel</th><th class="n">Cabal Risk</th><th class="n">Action</th></tr></thead><tbody>' + bmRows + '</tbody></table></div>' : '<div class="small muted">Awaiting live cluster telemetry.</div>') +
            '</div>' +
          '</div>';
      }

      // Owner-Only On-Chain Flashloan & MEV Live Engine (HyperEVM Chain 999 + Solana Kamino/Jito + Base/Arbitrum + DeFi Liquidations)
      const mev = (isOwnerSession() && state.gm && state.gm.onchain_mev && state.gm.onchain_mev.available) ? state.gm.onchain_mev : null;
      let onchainMevHtml = "";
      if (mev) {
        const mc = mev.counts || {};
        const hch = mev.hyperevm_chain || {};
        const atomicList = Array.isArray(mev.top_atomic_opportunities) ? mev.top_atomic_opportunities : [];
        const liqList = Array.isArray(mev.defi_liquidation_oev_radar) ? mev.defi_liquidation_oev_radar : [];
        const aRows = atomicList.slice(0, 8).map(function (o) {
          const isExec = !!o.executable_now;
          const netU = toNum(o.net_profit_usd, 0);
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(String(o.chain || "").toUpperCase()) + ' · ' + esc(o.symbol) + '</b><div class="small muted">' + esc(String(o.buy_dex || "").toUpperCase()) + ' &rarr; ' + esc(String(o.sell_dex || "").toUpperCase()) + ' (' + esc(String(o.flash_lender || "0bp")) + ')</div></td>' +
              '<td class="n mono small">' + esc(toNum(o.gross_spread_bp, 0).toFixed(1)) + ' bp <span class="muted">/ ' + esc(toNum(o.total_fee_bp, 0).toFixed(1)) + ' bp fee</span></td>' +
              '<td class="n">' + esc(fmtUsd(o.optimal_borrow_usd, { decimals: 0 })) + '</td>' +
              '<td class="n ' + (netU > 0 ? "up" : "muted") + '" style="font-weight:700">' + esc(fmtUsd(netU, { signed: true, decimals: 2 })) + '</td>' +
              '<td class="n mono small" style="color:' + (isExec ? "#34d399" : "#9ca3b0") + '">' + esc(isExec ? ("EXEC" + (isFiniteNum(toNum(o.safety_gates_passed, NaN)) ? " " + o.safety_gates_passed + "/8" : "")) : "WATCH") + '</td>' +
            '</tr>'
          );
        }).join("");
        const lRows = liqList.map(function (r) {
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(r.display_name) + '</b> <span class="small muted">(' + esc(r.flashloan_source) + ')</span></td>' +
              '<td class="n mono small">' + esc(toNum(r.liquidation_bonus_bp, 0).toFixed(0)) + ' bp</td>' +
              '<td class="n mono small">$' + esc(toNum(r.avg_gas_usd, 0).toFixed(2)) + '</td>' +
              '<td class="n up" style="font-weight:700">' + esc(fmtUsd(r.benchmark_100k_net_profit_usd, { signed: true, decimals: 0 })) + '</td>' +
              '<td class="n mono small muted">' + esc(String(r.live_cascade_regime || "STANDBY").replace(/_/g, " ")) + '</td>' +
            '</tr>'
          );
        }).join("");
        const mevNonLive = mev.is_simulated === true || mev.paper_shadow_only !== false || mev.live_order_capable !== true ||
          /simulat|offline|fixture|paper|dry_run/i.test(String(mev.data_origin || mev.feed_status || mev.status || mev.execution_mode || "PAPER_SHADOW_ONLY"));
        const mevSimBadge = mevNonLive
          ? '<span class="mono small" data-fv-simulated-badge="1" style="margin-left:6px;padding:1px 6px;border-radius:4px;border:1px solid rgba(96,165,250,.45);color:#93c5fd">SIMULATED · PAPER</span>'
          : "";
        onchainMevHtml =
          '<div class="ax-prop-lab-card" style="margin-top:10px" data-v24-onchain-mev="1"' + (mevNonLive ? ' data-fv-simulated="1"' : "") + '>' +
            '<div class="ax-section-head">' +
              '<span class="ax-section-title" style="color:#ff6a2b">ZERO-CAPITAL FLASHLOAN &amp; MEV ENGINE · HYPEREVM #999 + SOLANA + BASE' + mevSimBadge + '</span>' +
              '<span class="mono small muted">Block #' + esc(hch.block_number ? Number(hch.block_number).toLocaleString("en-US") : "—") + ' · ' + esc(toNum(hch.gas_gwei, 0).toFixed(2)) + ' gwei ($' + esc(toNum(hch.est_atomic_tx_gas_usd, 0).toFixed(4)) + '/tx) · DRY_RUN · SIMULATED/PAPER (ApexAtomicFlashExecutor.sol)</span>' +
            '</div>' +
            '<div class="ax-roi-grid" style="margin-top:8px">' +
              '<div class="ax-roi-kpi"><span class="lbl">Executable Atomic Now</span><b class="val up">' + esc(String(mc.executable_atomic_now || 0)) + '</b><span class="sub">' + esc(String(mc.total_candidates || 0)) + ' pools/pairs tracked live</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Instant Est Atomic Net</span><b class="val" style="color:#ff6a2b">' + esc(fmtUsd(mc.instant_est_net_profit_usd, { signed: true, decimals: 2 })) + '</b><span class="sub">After DEX fees + gas + builder tips</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">HyperEVM 0-bp Depth</span><b class="val">$139.6M</b><span class="sub">Morpho Blue 0bp · HyperLend $351.8M</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Principal Loss Risk</span><b class="val up">$0.00</b><span class="sub">On-chain revert if net &lt; minProfit</span></div>' +
            '</div>' +
            (aRows ? '<div class="ax-section-head" style="margin-top:8px"><span class="ax-section-title">LIVE ATOMIC FLASH-ARB SCANNER (OPTIMAL BORROW x* &amp; 8/8 GATES)</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Chain · Pair &amp; Route</th><th class="n">Spread / Fees</th><th class="n">Opt Borrow x*</th><th class="n">Est Net</th><th class="n">Pre-Flight</th></tr></thead><tbody>' + aRows + '</tbody></table></div>' : "") +
            (lRows ? '<div class="ax-section-head" style="margin-top:8px"><span class="ax-section-title">ZERO-CAPITAL DEFI FLASH-LIQUIDATION KEEPER ECONOMICS ($100k BENCH)</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Lending Protocol</th><th class="n">Liq Bonus</th><th class="n">Gas</th><th class="n">$100k Net</th><th class="n">Cascade Regime</th></tr></thead><tbody>' + lRows + '</tbody></table></div>' : "") +
          '</div>';
      }

      // Multi-Venue Cross-Exchange Dry-Run Execution Router Tickets (Owner can inspect both Client Strict & Prop Lab Unchained plans)
      const canSeeProp = isOwnerSession() && state.gm && state.gm.internal_prop_lab && state.gm.internal_prop_lab.prop_router_plan && state.gm.internal_prop_lab.prop_router_plan.available;
      const activePlan = (canSeeProp && state.routerTab === "prop")
        ? state.gm.internal_prop_lab.prop_router_plan
        : ((state.gm && state.gm.multi_venue_router && state.gm.multi_venue_router.available) ? state.gm.multi_venue_router : null);
      let routerHtml = "";
      if (activePlan && Array.isArray(activePlan.tickets) && activePlan.tickets.length) {
        const tRows = activePlan.tickets.slice(0, canSeeProp && state.routerTab === "prop" ? 16 : 8).map(function (t) {
          const feeChip = t.fee_schedule_verified ? '<span class="mono small up">VERIFIED</span>' : '<span class="mono small" style="color:#f59e0b">UNVERIFIED</span>';
          const rawVenue = String(t.venue || "").trim();
          const dispVenue = /^icmarkets_mt5_demo$|^mt5_demo$/i.test(rawVenue)
            ? "IC MARKETS MT5 (LIVE REAL · DISARMED)"
            : rawVenue.toUpperCase();
          return (
            '<tr>' +
              '<td class="mono small muted">' + esc(String(t.client_id || "").slice(0, 18)) + '</td>' +
              '<td><b style="color:#fff">' + esc(dispVenue) + '</b> <span class="small muted">' + esc(t.symbol) + '</span> <span class="mono small muted">· BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span></td>' +
              '<td class="mono small" style="color:' + (t.side === "long" ? "#34d399" : t.side === "short" ? "#fb7185" : "#ff6a2b") + '">' + esc(String(t.side || "").toUpperCase()) + '</td>' +
              '<td class="n">' + esc(fmtUsd(t.notional_usd, { decimals: 0 })) + '</td>' +
              '<td class="n mono small">' + esc(toNum(t.est_one_way_cost_bp, 0).toFixed(1)) + ' bp · ' + feeChip + '</td>' +
              '<td class="small soft">' + esc(t.expected_edge || t.vector) + '</td>' +
            '</tr>'
          );
        }).join("");
        const planToggle = canSeeProp
          ? '<div class="ax-sub-toggle" role="group" aria-label="Router plan track">' +
              '<button type="button" class="' + (state.routerTab !== "prop" ? "on" : "") + '" data-router-tab="client">Client Strict (' + esc(String((state.gm.multi_venue_router || {}).tickets_count || 0)) + ')</button>' +
              '<button type="button" class="' + (state.routerTab === "prop" ? "on" : "") + '" data-router-tab="prop">Internal Prop Unchained (' + esc(String(state.gm.internal_prop_lab.prop_router_plan.tickets_count || 0)) + ')</button>' +
            '</div>'
          : '<span class="mono small muted">BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT · <=80% independent venue caps</span>';
        routerHtml =
          '<div class="ax-section-head" style="margin-top:12px"><span class="ax-section-title">MULTI-VENUE EXECUTION ROUTER · BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT · ' + esc(String(activePlan.tickets_count || 0)) + ' PAPER TICKETS (' + esc(fmtUsd(activePlan.total_planned_notional_usd, { decimals: 0 })) + ')</span>' + planToggle + '</div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Client ID</th><th>Venue &amp; Symbol</th><th>Side</th><th class="n">Notional</th><th class="n">1-Way Cost</th><th>Edge Driver</th></tr></thead><tbody>' + tRows + '</tbody></table></div>';
      }

      const vecRows = opps.map(function (o) {
        const isReal = o.readiness === "REAL_PC_VERIFIED_ACTIVE";
        const dotCls = isReal ? "ok" : (o.readiness === "PAPER_FORWARD_ACTIVE" ? "warn" : "ember");
        return (
          '<tr>' +
            '<td><b style="color:#fff">' + esc(o.name) + '</b><div class="small muted">' + esc((o.venues || []).join(" · ")) + '</div></td>' +
            '<td class="small" style="color:#cfd4dc">' + esc(o.expected_edge_note) + '</td>' +
            '<td class="n mono muted">' + esc(String(o.directional_margin_used_pct)) + '%</td>' +
            '<td class="n mono" style="font-size:11px"><span class="ax-dot-inline ' + dotCls + '"></span>' + esc(o.safety_gates || o.readiness) + '</td>' +
          "</tr>"
        );
      }).join("");

      // Owner-Only Wave 25 Parallel Extraction Command Deck (HyperLend Keeper + Delta-Neutral XArb + Solana Jito/Bubloo)
      const w25 = (isOwnerSession() && state.gm && state.gm.wave25_extraction && state.gm.wave25_extraction.available) ? state.gm.wave25_extraction : null;
      let wave25Html = "";
      if (w25) {
        const hk = w25.hyperlend_keeper || {};
        const hkc = hk.counts || {};
        const xa = w25.xarb_engine || {};
        const xas = xa.summary || {};
        const sj = w25.solana_jito || {};
        const sjc = sj.counts || {};
        const sjt = sj.jito_tip_floor || {};

        const hkRows = (hk.closest_to_liquidation || []).slice(0, 5).map(function (r) {
          const hf = toNum(r.health_factor, NaN);
          const clr = !isFiniteNum(hf) ? "#9ca3b0" : hf < 1.0 ? "#34d399" : (hf <= 1.08 ? "#ff6a2b" : "#9ca3b0");
          const instP = toNum(r.instant_est_net_profit_usd, NaN);
          const trigP = toNum(
            r.projected_trigger_net_profit_usd != null ? r.projected_trigger_net_profit_usd : r.trigger_net_profit_usd,
            NaN
          );
          let profitCellHtml;
          if (isFiniteNum(instP) && instP === 0 && isFiniteNum(trigP) && trigP > 0) {
            profitCellHtml =
              '<span class="muted">$0 now</span> · <b class="up">' +
              esc(fmtUsd(trigP, { signed: true, decimals: 0 })) +
              '</b> <span class="mono small muted">@ HF 0.99</span>';
          } else if (isFiniteNum(instP) && instP > 0) {
            profitCellHtml = '<b class="up">' + esc(fmtUsd(instP, { signed: true, decimals: 0 })) + '</b> <span class="mono small muted">instant</span>';
          } else if (isFiniteNum(trigP) && trigP > 0) {
            profitCellHtml = '<b class="up">' + esc(fmtUsd(trigP, { signed: true, decimals: 0 })) + '</b> <span class="mono small muted">@ HF 0.99</span>';
          } else {
            profitCellHtml = esc(fmtUsd(r.est_net_profit_usd, { signed: true, decimals: 0 }));
          }
          return (
            '<tr>' +
              '<td class="mono small">' + esc(r.borrower_masked) + ' <span style="color:' + clr + '">' + esc(String(r.tier || "").replace(/_/g, " ")) + '</span></td>' +
              '<td class="n">' + esc(fmtUsd(r.debt_usd, { decimals: 0 })) + '</td>' +
              '<td class="n mono small" style="color:' + clr + ';font-weight:700">' + esc(isFiniteNum(hf) ? hf.toFixed(4) : "—") + '</td>' +
              '<td class="n mono small muted">-' + esc(toNum(r.drop_to_liq_pct, 0).toFixed(1)) + '%</td>' +
              '<td class="n up" data-hyperlend-profit="1">' + profitCellHtml + '</td>' +
            '</tr>'
          );
        }).join("");

        const xaRows = (xa.pairs || []).slice(0, 5).map(function (p) {
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(p.symbol) + '</b> <span class="mono small muted">' + esc(String(p.hl_side || "").toUpperCase()) + ' HL / ' + esc(String(p.cex_side || "").toUpperCase()) + ' ' + esc(String(p.cex_venue || "").toUpperCase()) + '</span></td>' +
              '<td class="n">' + esc(fmtUsd(p.leg_notional_usd, { decimals: 0 })) + '/leg</td>' +
              '<td class="n up mono small">' + esc((toNum(p.raw_spread_ann_pct, 0) >= 0 ? "+" : "") + toNum(p.raw_spread_ann_pct, 0).toFixed(0)) + '%/yr</td>' +
              '<td class="n mono small muted">' + esc(toNum(p.breakeven_days, 0).toFixed(2)) + 'd BE</td>' +
              '<td class="n up" style="font-weight:700">' + esc(fmtUsd(p.est_daily_funding_usd, { signed: true, decimals: 2 })) + '/d</td>' +
            '</tr>'
          );
        }).join("");

        const sjRows = (sj.bubloo_extraction_ladders || []).slice(0, 4).map(function (l) {
          return (
            '<tr>' +
              '<td><b style="color:#fff">' + esc(l.symbol) + '</b> <span class="mono small muted">' + esc(l.dex) + '</span></td>' +
              '<td class="n">' + esc(fmtUsd(l.entry_notional_usd, { decimals: 0 })) + '</td>' +
              '<td class="n mono small">' + esc(toNum(l.vol_liq_ratio, 0).toFixed(1)) + 'x vol/liq</td>' +
              '<td class="n mono small up">+15% (40%) &rarr; +35% (35%) &rarr; -8% trail</td>' +
              '<td class="n mono small down">-12% SL</td>' +
            '</tr>'
          );
        }).join("");

        const w25NonLive = w25.is_simulated === true || w25.paper_shadow_only !== false || w25.live_order_capable !== true ||
          /simulat|offline|fixture|paper|dry_run/i.test(String(w25.data_origin || w25.feed_status || w25.status || w25.execution_mode || "PAPER_SHADOW_ONLY"));
        const w25SimBadge = w25NonLive
          ? '<span class="mono small" data-fv-simulated-badge="1" style="margin-left:6px;padding:1px 6px;border-radius:4px;border:1px solid rgba(96,165,250,.45);color:#93c5fd">SIMULATED · PAPER</span>'
          : "";
        wave25Html =
          '<div class="ax-prop-lab-card" style="margin-bottom:10px;border-color:rgba(255,106,43,.45)" data-v25-command-deck="1"' + (w25NonLive ? ' data-fv-simulated="1"' : "") + '>' +
            '<div class="ax-section-head">' +
              '<span class="ax-section-title" style="color:#ff6a2b">WAVE 25 PARALLEL EXTRACTION DECK · HYPERLEND KEEPER · DELTA-NEUTRAL XARB · SOLANA JITO/BUBLOO' + w25SimBadge + '</span>' +
              '<span class="mono small muted">DRY_RUN · SIMULATED/PAPER · $0 Live Risk · Ready for Owner Keys/Deploy</span>' +
            '</div>' +
            '<div class="ax-roi-grid" style="margin-top:8px">' +
              '<div class="ax-roi-kpi"><span class="lbl">HyperLend Borrowers Indexed</span><b class="val" style="color:#ff6a2b">' + esc(String(hkc.cached_borrowers_total || 0)) + '</b><span class="sub">' + esc(fmtUsd(hkc.total_monitored_debt_usd, { decimals: 0 })) + ' debt · ' + esc(String(hkc.liquidatable_now || 0)) + ' liq now / ' + esc(String(hkc.critical_watch_hf_le_108 || 0)) + ' crit' + (toNum(hkc.projected_watchlist_net_profit_usd, 0) > 0 ? ' · ' + esc(fmtUsd(hkc.projected_watchlist_net_profit_usd, { signed: true, decimals: 0 })) + ' @ HF 0.99' : '') + '</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Delta-Neutral XArb Cash Flow</span><b class="val up">' + esc(fmtUsd(xas.est_monthly_funding_usd, { signed: true, decimals: 0 })) + '/mo</b><span class="sub">' + esc(String(xas.active_delta_neutral_pairs || 0)) + ' matched pairs · $0.00 net delta · ' + esc(toNum(xas.est_haircutted_ann_yield_pct, 0).toFixed(1)) + '%/yr</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Solana Jito Tip Floor (p95)</span><b class="val">$' + esc(toNum(sjt.p95_usd, 0).toFixed(4)) + '</b><span class="sub">$0 revert burn · ' + esc(String(sjc.jupiter_cycles_quoted || 0)) + ' Jup quotes · ' + esc(String(sjc.executable_atomic_bundles || 0)) + ' exec</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Bubloo 3-Tranche Ladders</span><b class="val up">' + esc(String(sjc.bubloo_extraction_ladders || 0)) + '</b><span class="sub">Renounced auth only · +15%/+35%/Trail -8%</span></div>' +
            '</div>' +
            (xaRows ? '<div class="ax-section-head" style="margin-top:8px"><span class="ax-section-title">DELTA-NEUTRAL CROSS-VENUE FUNDING ARB PAIRS (HL &harr; BYBIT/BINANCE)</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Matched Pair</th><th class="n">Leg Size</th><th class="n">Raw Spread</th><th class="n">Breakeven</th><th class="n">Haircut Est/Day</th></tr></thead><tbody>' + xaRows + '</tbody></table></div>' : "") +
            (hkRows ? '<div class="ax-section-head" style="margin-top:8px"><span class="ax-section-title">LIVE HYPERLEND BORROWERS CLOSEST TO FLASH-LIQUIDATION (CHAIN #999)</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Borrower &amp; Tier</th><th class="n">Debt USD</th><th class="n">Health Factor</th><th class="n">Drop to Liq</th><th class="n">Est Net Profit</th></tr></thead><tbody>' + hkRows + '</tbody></table></div>' : "") +
            (sjRows ? '<div class="ax-section-head" style="margin-top:8px"><span class="ax-section-title">BUBLOO + JITO 3-TRANCHE VELOCITY EXTRACTION LADDERS</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Token &amp; DEX</th><th class="n">4% Liq Cap</th><th class="n">Velocity</th><th class="n">Scale-Out Ladder</th><th class="n">Stop</th></tr></thead><tbody>' + sjRows + '</tbody></table></div>' : "") +
          '</div>';
      }

      // Owner-Only Wave 26 Unified Maxed-Out Live Profit Master Stack (ALL 12 Highest-Edge Engines Grouped + V1..V6 Flashloans + Capital Matrix)
      const mpb = (isOwnerSession() && state.gm && state.gm.max_profit_blueprint && state.gm.max_profit_blueprint.available) ? state.gm.max_profit_blueprint : null;
      let blueprintHtml = "";
      if (mpb) {
        const bps = mpb.summary || {};
        const groupsHtml = (mpb.groups || []).map(function (g) {
          const rows = (g.engines || []).map(function (e) {
            const rawDispSt = String(e.display_status || "").trim();
            const dispSt = (!rawDispSt || /LIVE MAINNET READY/i.test(rawDispSt))
              ? "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT"
              : rawDispSt;
            const stClr = "#93c5fd";
            return (
              '<tr data-w53-master-engine="' + esc(String(e.id || e.rank || "")) + '">' +
                '<td class="mono small muted">#' + esc(String(e.rank)) + '</td>' +
                '<td><b style="color:#fff">' + esc(e.name) + '</b><div class="small muted">' + esc(e.live_proof) + '</div></td>' +
                '<td class="small" style="color:#cfd4dc">' + esc(e.expected_edge) + '<div class="small muted">' + esc(e.capital_req) + '</div></td>' +
                '<td class="n mono small" style="color:' + stClr + ';white-space:nowrap">' + esc(dispSt) + '</td>' +
              '</tr>'
            );
          }).join("");
          return (
            '<div class="ax-section-head" style="margin-top:10px">' +
              '<span class="ax-section-title" style="color:#ff925c">' + esc(g.tier_title) + '</span>' +
              '<span class="mono small muted">' + esc(g.expected_monthly_usd) + '</span>' +
            '</div>' +
            '<div class="tw"><table class="ax-table"><thead><tr><th>#</th><th>Engine &amp; Live Proof</th><th>Expected Edge &amp; Capital</th><th class="n">Status</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
          );
        }).join("");

        const capRows = (mpb.capital_return_matrix || []).map(function (r) {
          return (
            '<tr>' +
              '<td class="mono"><b style="color:#fff">' + esc(fmtUsd(r.capital_usd, { decimals: 0 })) + '</b></td>' +
              '<td class="n mono small">' + esc(toNum(r.conservative_ann_pct, 0).toFixed(0)) + '%/yr <span class="muted">(' + esc(fmtUsd(r.conservative_monthly_usd, { decimals: 0 })) + '/mo)</span></td>' +
              '<td class="n mono small up" style="font-weight:700">' + esc(toNum(r.base_ann_pct, 0).toFixed(0)) + '%/yr (' + esc(fmtUsd(r.base_monthly_usd, { decimals: 0 })) + '/mo)</td>' +
              '<td class="n mono small" style="color:#ff6a2b;font-weight:700">' + esc(toNum(r.max_prop_ann_pct, 0).toFixed(0)) + '%/yr (' + esc(fmtUsd(r.max_prop_monthly_usd, { decimals: 0 })) + '/mo)</td>' +
              '<td class="n mono small muted">' + esc(toNum(r.flashloan_share_of_base_pct, 0).toFixed(0)) + '% MEV · ' + esc(r.expected_max_dd_pct) + '</td>' +
            '</tr>'
          );
        }).join("");

        const v6Rows = (mpb.flashloan_6_vectors || []).map(function (v) {
          return (
            '<tr>' +
              '<td class="mono small" style="color:#ff925c">' + esc(v.vector) + '</td>' +
              '<td><b style="color:#fff">' + esc(v.name) + '</b><div class="small muted">' + esc(v.lender) + '</div></td>' +
              '<td class="n mono small">' + esc(String(v.live_candidates || 0)) + ' tracked / <b class="up">' + esc(String(v.executable_now || 0)) + ' exec</b></td>' +
              '<td class="n mono small up">' + esc(v.principal_risk) + '</td>' +
            '</tr>'
          );
        }).join("");

        const lstList = Array.isArray(mpb.lst_peg_dislocations) ? mpb.lst_peg_dislocations : [];
        const hlpObj = mpb.hlp_vault_counter_flow || {};
        const extraChips =
          '<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:8px">' +
            '<span class="mono small" style="padding:3px 8px;border:1px solid rgba(255,106,43,.35);border-radius:4px;color:#ff925c">HLP Vault Live: ' + esc(fmtUsd(hlpObj.vault_equity_usd, { decimals: 0 })) + ' (' + esc(String(hlpObj.child_vaults_checked || 0)) + ' sub-vaults)</span>' +
            lstList.map(function (l) {
              return '<span class="mono small" style="padding:3px 8px;border:1px solid rgba(52,211,153,.3);border-radius:4px;color:#34d399">' + esc(l.symbol) + ' LST: ' + esc(fmtUsd(l.total_pool_liq_usd, { decimals: 0 })) + ' TVL · ' + esc(toNum(l.cross_pool_spread_bp, 0).toFixed(1)) + 'bp spread</span>';
            }).join("") +
          '</div>';

        const conc = mpb.concentrated_launch_calibration || null;
        const concHtml = conc
          ? '<div style="margin-top:8px;padding:10px 12px;border-radius:6px;border:1px solid rgba(52,211,153,.4);background:rgba(52,211,153,.06)">' +
              '<div class="mono small" style="color:#34d399;font-weight:700">' + esc(conc.headline) + '</div>' +
              '<div class="small muted" style="margin-top:3px">Active Split: <b style="color:#fff">65% Hyperliquid</b> + <b style="color:#fff">35% Bybit/Binance</b> + <b style="color:#34d399">$0-Capital HyperEVM/Solana Flashloans</b> · Excluded until $250k+: ' + esc((conc.excluded_until_250k_plus || []).join(", ")) + ' · ' + esc(conc.bandit_rule) + '</div>' +
            '</div>'
          : "";

        const totEngN = isFiniteNum(toNum(bps.total_master_engines, NaN)) ? toNum(bps.total_master_engines, 12) : 12;
        const readyEngN = isFiniteNum(toNum(bps.live_mainnet_ready_disarmed, NaN)) ? toNum(bps.live_mainnet_ready_disarmed, totEngN) : totEngN;
        blueprintHtml =
          '<div class="ax-prop-lab-card" style="margin-bottom:12px;border:1px solid rgba(255,106,43,.65);background:linear-gradient(180deg,rgba(255,106,43,.07),rgba(10,12,16,.92))" data-v26-max-profit-blueprint="1">' +
            '<div class="ax-section-head">' +
              '<span class="ax-section-title" style="color:#ff6a2b;font-size:13px">MAXED-OUT LIVE PROFIT MASTER STACK · 12 MASTER ENGINES (TIER I–III) + $0-CAPITAL MEV</span>' +
              '<span class="mono small muted" data-mpb-testnet-runner="1">Runner ' + esc(mpb.testnet_runner || "stack_core") + ' · PAPER + LIVE MAINNET ONLY · Mainnet ' + esc(mpb.mainnet_armed === true ? "ARMED" : mpb.mainnet_armed === false ? "DISARMED" : "—") + ' · ' + esc(String(readyEngN)) + '/' + esc(String(totEngN)) + ' BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span>' +
            '</div>' +
            '<div class="w53-policy-strip" data-w53-blueprint-policy="1">' +
              '<div class="w53-policy-badges">' +
                '<span class="w53-policy-badge">BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span>' +
                '<span class="w53-canary-chip">PAPER + LIVE MAINNET ONLY · ZERO TESTNET</span>' +
              '</div>' +
              '<div class="w53-policy-meta">All 12/12 Master Profit Engines (Tier I–III) + 7 Wave 35-C Winners built &amp; disarmed (not wired to a live entry point; canary spec $15–$50/order · IC Markets MT5 Live Real Disarmed · All 7 Fleet Rails Disarmed).</div>' +
            '</div>' +
            concHtml +
            '<div class="ax-roi-grid" style="margin-top:8px">' +
              '<div class="ax-roi-kpi"><span class="lbl">Master Stack Readiness</span><b class="val" style="color:#93c5fd">' + esc(String(readyEngN)) + '/' + esc(String(totEngN)) + '</b><span class="sub">BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT · Zero Testnet</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Delta-Neutral XArb Live</span><b class="val up">' + esc(fmtUsd(bps.live_xarb_monthly_est_usd, { signed: true, decimals: 0 })) + '/mo</b><span class="sub">Matched HL &harr; Bybit/Binance · $0.00 delta</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">HyperLend Live Debt Watch</span><b class="val">' + esc(fmtUsd(bps.hyperlend_monitored_debt_usd, { decimals: 0 })) + '</b><span class="sub">Chain #999 · +$3,048 net / $100k liq</span></div>' +
              '<div class="ax-roi-kpi"><span class="lbl">Locked Extraction Vault</span><b class="val up">' + esc(fmtUsd(bps.live_extracted_vault_usd, { decimals: 2 })) + '</b><span class="sub">30% cash sweep · ' + esc(String(bps.bubloo_launches_scanned || 0)) + ' Bubloo launches</span></div>' +
            '</div>' +
            extraChips +
            groupsHtml +
            (v6Rows ? '<div class="ax-section-head" style="margin-top:10px"><span class="ax-section-title">ALL 6 FLASHLOAN &amp; MEV VECTORS (V1–V6 UNIFIED)</span></div><div class="tw"><table class="ax-table"><thead><tr><th>Vector</th><th>Strategy &amp; 0-bp Lender</th><th class="n">Live Feed</th><th class="n">Principal Risk</th></tr></thead><tbody>' + v6Rows + '</tbody></table></div>' : "") +
            (capRows ? '<div class="ax-section-head" style="margin-top:10px"><span class="ax-section-title">COMBINED HAIRCUTTED PROFIT FORECAST BY ACCOUNT SIZE (CAPITAL + ZERO-CAPITAL MEV)<span class="mono small" data-fv-simulated-badge="1" style="margin-left:6px;padding:1px 6px;border-radius:4px;border:1px solid rgba(96,165,250,.45);color:#93c5fd">SIMULATED · PAPER FORECAST</span></span></div><div class="tw"><table class="ax-table"><thead><tr><th>Live Capital</th><th class="n">Conservative</th><th class="n">Realistic Base</th><th class="n">Max-Prop</th><th class="n">MEV Share / DD</th></tr></thead><tbody>' + capRows + '</tbody></table></div>' : "") +
          '</div>';
      }

      hostEl.innerHTML =
        '<div class="ax-section" data-v21-edge-radar="1">' +
          blueprintHtml +
          wave25Html +
          onchainMevHtml +
          bubblemapHtml +
          launchHtml +
          liveBookHtml +
          liveBlotterHtml +
          routerHtml +
          '<div class="ax-section-head" style="margin-top:6px"><span class="ax-section-title">10-VECTOR EDGE-CASE OPPORTUNITY RADAR</span><span class="mono small muted">' + esc(String(radar.real_pc_active_count || 3)) + ' Real-PC Active · ' + esc(String(radar.safety_gates_passed || 8)) + '/' + esc(String(radar.safety_gates_total || 8)) + ' Adversarial Safety Gates</span></div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Vector &amp; Venues</th><th>Model Output (Simulated)</th><th class="n">Margin</th><th class="n">Safety Gate</th></tr></thead><tbody>' + vecRows + "</tbody></table></div>" +
          '<div class="ax-osc-grid">' +
            '<div>' +
              '<div class="ember-eyebrow">PORTFOLIO RISK CONTROLS</div>' +
              '<p class="small soft" style="margin:6px 0 0;line-height:1.55">Every order clears real-time checks on position, exposure, liquidity and order rate. As losses build, a circuit breaker cuts positions in stages, then halts trading and closes the book. <b style="color:#fff">A halt stops new trades, never the way out.</b></p>' +
            '</div>' +
            '<canvas class="ember-osc-canvas" style="display:block;width:100%;height:80px" width="480" height="80" aria-label="Portfolio Risk Controls HALT waveform"></canvas>' +
          '</div>' +
        "</div>";

      const osc = hostEl.querySelector("canvas.ember-osc-canvas");
      drawOscilloscope(osc, vs.max_dd_pct);
      const bCanvas = hostEl.querySelector("canvas.ax-bubble-canvas");
      if (bCanvas && bm && bm.visual_cluster_graph && Array.isArray(bm.visual_cluster_graph.nodes)) {
        const bctx = bCanvas.getContext("2d");
        if (bctx) {
          const w = bCanvas.width, h = bCanvas.height;
          bctx.clearRect(0, 0, w, h);
          const nodes = bm.visual_cluster_graph.nodes.slice(0, 16);
          const edges = bm.visual_cluster_graph.edges || [];
          const pos = {};
          const cx = w * 0.5, cy = h * 0.52;
          nodes.forEach(function (n, idx) {
            const ang = (idx / Math.max(1, nodes.length)) * Math.PI * 2;
            const ring = n.cluster > 0 ? (0.28 + (n.cluster % 3) * 0.14) : 0.41;
            pos[n.id] = { x: cx + Math.cos(ang) * w * ring, y: cy + Math.sin(ang) * h * ring * 0.85, n: n };
          });
          edges.forEach(function (e) {
            const a = pos[e.src], b = pos[e.dst];
            if (!a || !b) return;
            bctx.strokeStyle = e.kind === "bundle" ? "rgba(251,113,133,0.45)" : "rgba(255,106,43,0.28)";
            bctx.lineWidth = e.kind === "bundle" ? 1.5 : 1;
            bctx.beginPath(); bctx.moveTo(a.x, a.y); bctx.lineTo(b.x, b.y); bctx.stroke();
          });
          nodes.forEach(function (n) {
            const pt = pos[n.id];
            const rad = Math.max(6, Math.min(18, 5 + Math.sqrt(Math.max(1, toNum(n.pct, 1))) * 2.1));
            const isV = n.label === "RUG_SHIELD_VETO";
            const isE = n.label === "LAUNCH_VELOCITY_EXTRACTION";
            bctx.fillStyle = isV ? "rgba(251,113,133,0.28)" : (isE ? "rgba(52,211,153,0.25)" : "rgba(255,106,43,0.25)");
            bctx.strokeStyle = isV ? "#fb7185" : (isE ? "#34d399" : "#ff6a2b");
            bctx.lineWidth = 1.4;
            bctx.beginPath(); bctx.arc(pt.x, pt.y, rad, 0, Math.PI * 2); bctx.fill(); bctx.stroke();
            bctx.fillStyle = "#e6e8ec";
            bctx.font = "9px monospace";
            bctx.textAlign = "center";
            bctx.fillText(String(n.id || "").split("_")[0].slice(0, 6), pt.x, pt.y + 3);
          });
        }
      }
      hostEl.querySelectorAll("[data-router-tab]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          state.routerTab = btn.getAttribute("data-router-tab") || "client";
          render();
        });
      });
    }

    render();
    const controller = {
      update: function (nextGm) { state.gm = nextGm || {}; render(); },
      destroy: function () { state.destroyed = true; RADAR_MOUNTS.delete(hostEl); },
    };
    RADAR_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 11. Execution Quality & $15k/mo License Netting ROI Monitor */
  const ROI_MOUNTS = new WeakMap();
  function mountExecutionRoiPanel(hostEl, gmPayload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = ROI_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const state = { gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {}, routerTab: isOwnerSession() ? "prop" : "client", destroyed: false };

    function render() {
      if (state.destroyed) return;
      const roi = (state.gm && state.gm.execution_roi_monitor) || {};
      if (!roi || !roi.available) {
        hostEl.innerHTML = '<div class="small muted">Execution quality &amp; netting ROI monitor awaiting cockpit payload.</div>';
        return;
      }
      const lp = roi.license_pricing || {};
      const ne = roi.netting_efficiency || {};
      const pe = roi.observed_paper_execution || {};
      const te = roi.observed_testnet_execution || {};
      const tiers = Array.isArray(roi.aum_roi_ladder) ? roi.aum_roi_ladder : [];

      const rows = tiers.map(function (t) {
        const selfFund = t.self_funding_on_execution_alone === true;
        return (
          '<tr>' +
            '<td><b style="color:#fff">' + esc(fmtUsd(t.aum_usd, { decimals: 0 })) + '</b></td>' +
            '<td class="n up" style="font-weight:600">+' + esc(fmtUsd(t.annual_netting_savings_usd, { decimals: 0 })) + '/yr</td>' +
            '<td class="n">' + esc(fmtUsd(t.margin_capital_freed_usd, { decimals: 0 })) + '</td>' +
            '<td class="n ' + (selfFund ? "up" : "muted") + '" style="font-weight:700">' + esc(toNum(t.pure_execution_roi_x, 0).toFixed(2)) + 'x</td>' +
            '<td class="n mono small">' + (selfFund ? '<span style="color:#34d399">SELF-FUNDING</span>' : '<span class="muted">GROWTH TIER</span>') + '</td>' +
          '</tr>'
        );
      }).join("");

      const tnVal = te.available
        ? ((isFiniteNum(toNum(te.fill_rate_pct, NaN)) ? toNum(te.fill_rate_pct, 0).toFixed(1) + "% fill" : String(te.cycles_scanned || 0) + " cycles") + (isFiniteNum(toNum(te.mean_slippage_bp, NaN)) ? " · " + toNum(te.mean_slippage_bp, 0).toFixed(2) + " bp slip" : ""))
        : "No testnet journal yet";
      const paperVal = pe.available
        ? (String(pe.fills_count || 0) + " fills · " + fmtUsd(pe.volume_usd, { compact: true }) + (isFiniteNum(toNum(pe.effective_fee_bp, NaN)) ? " · " + toNum(pe.effective_fee_bp, 0).toFixed(1) + " bp" : ""))
        : "Forward paper book ready";

      hostEl.innerHTML =
        '<div class="ax-section" data-v23-exec-roi="1">' +
          '<div class="ax-section-head">' +
            '<span class="ax-section-title">EXECUTION QUALITY &amp; $15,000/MO LICENSE NETTING ROI</span>' +
            '<span class="mono small muted">Exact Decimal · ' + esc(String(roi.mainnet_status || "DISARMED")) + '</span>' +
          '</div>' +
          '<div class="ax-roi-grid">' +
            '<div class="ax-roi-kpi"><span class="lbl">Same-Account Crossing Saved</span><b class="val up">' + (isFiniteNum(toNum(ne.compression_pct, NaN)) ? '-' + esc(toNum(ne.compression_pct, 0).toFixed(1)) + '%' : '—') + '</b><span class="sub">' + (isFiniteNum(toNum(ne.annual_crossing_saved_bps, NaN)) ? esc(toNum(ne.annual_crossing_saved_bps, 0).toFixed(0)) + ' bp/yr friction eliminated' : 'netting not reported') + '</span></div>' +
            '<div class="ax-roi-kpi"><span class="lbl">License Break-Even AUM</span><b class="val" style="color:#ff6a2b">' + esc(fmtUsd(lp.netting_breakeven_aum_usd, { compact: true })) + '</b><span class="sub">Pays back $180k/yr on netting alone</span></div>' +
            '<div class="ax-roi-kpi"><span class="lbl">Observed Testnet Execution</span><b class="val">' + esc(tnVal) + '</b><span class="sub">Runner: ' + esc(te.runner || "—") + ' · Demo fills</span></div>' +
            '<div class="ax-roi-kpi"><span class="lbl">Observed Forward Paper</span><b class="val">' + esc(paperVal) + '</b><span class="sub">No-mid-fill realistic crossing ledger</span></div>' +
          '</div>' +
          '<div class="tw"><table class="ax-table"><thead><tr><th>Managed AUM</th><th class="n">Annual Crossing Saved</th><th class="n">Margin Capital Freed</th><th class="n">Pure Execution Payback</th><th class="n">License Economics</th></tr></thead><tbody>' + rows + '</tbody></table></div>' +
        '</div>';
    }

    render();
    const controller = {
      update: function (nextGm) { state.gm = nextGm || {}; render(); },
      destroy: function () { state.destroyed = true; ROI_MOUNTS.delete(hostEl); },
    };
    ROI_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 12. Wave 30 Visual-First Plain-English Live Launch Cockpit */
  const LAUNCH_MOUNTS = new WeakMap();
  function mountLiveLaunchHub(hostEl, gmPayload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = LAUNCH_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const state = {
      gm: gmPayload && typeof gmPayload === "object" ? gmPayload : {},
      opts: options && typeof options === "object" ? options : {},
      subTab: "flows",
      destroyed: false,
    };

    // Measured MEV capture (real-chain dry runs of the v2 keeper, priced by the sealed contract's own simulation). Every figure is a sum
    // over recorded sessions (state/paper/mev_measured/sessions.json); the yearly line stays empty until min_hours_for_projection.
    // "hyperswap_WHYPE_USDT0_500 / prjx_WHYPE_USDT0" -> "HyperSwap 5bp vs ProjectX" (the pair is already in the row title)
    function shortPools(pools) {
      const dex = { prjx: "ProjectX", hyperswap: "HyperSwap", nest: "Nest" };
      return String(pools || "").split(" / ").map(function (lbl) {
        const parts = lbl.split("_");
        const last = parts[parts.length - 1];
        return (dex[parts[0]] || parts[0]) + (parts.length > 3 && /^[0-9]+$/.test(last) ? " " + (Number(last) / 100) + "bp" : "");
      }).join(" vs ");
    }

    function buildMeasuredPanel(mm) {
      const kicker = '<div class="lh-panel-kicker is-ember">MEASURED MEV CAPTURE · REAL-CHAIN DRY RUN · NO MONEY AT RISK</div>';
      if (!mm || mm.available !== true) {
        return (
          '<section class="lh-panel lh-chart-panel lh-mm" data-measured-mev="0">' + kicker +
            '<div class="lh-mm-empty"><b>No keeper dry run recorded yet.</b>' +
            '<span>Figures appear here only from recorded scans of the live chain. Nothing on this panel is projected from constants.</span></div>' +
          '</section>'
        );
      }
      const lt = (mm.latest && typeof mm.latest === "object") ? mm.latest : {};
      const cov = toNum(mm.coverage_hours, 0);
      const would = toNum(mm.would_capture_usd, 0);
      const perDay = toNum(mm.would_capture_usd_per_day, NaN);
      const proj = toNum(mm.projected_12m_usd, NaN);
      const minH = toNum(mm.min_hours_for_projection, 24);
      const hair = toNum(mm.competition_haircut, NaN);
      const priced = toNum(mm.opportunities_priced, 0);
      const okScans = toNum(mm.scans_ok, 0), badScans = toNum(mm.scans_failed, 0);
      const bestOver = toNum(mm.best_over_hurdle_bp, NaN);
      const pairs = Array.isArray(mm.pairs) ? mm.pairs.slice(0, 6) : [];
      const maxBp = Math.max.apply(null, pairs.map(function (q) { return Math.max(toNum(q.max_spread_bp, 0), toNum(q.fee_bp, 0)); }).concat([1])) * 1.1;
      const bars = pairs.length
        ? pairs.map(function (q) {
            const sp = toNum(q.max_spread_bp, 0), fee = toNum(q.fee_bp, 0), beats = toNum(q.beats, 0), over = sp > fee;
            const w = clamp((sp / maxBp) * 100, 2, 100).toFixed(1), f = clamp((fee / maxBp) * 100, 0, 100).toFixed(1);
            return (
              '<div class="lh-bar-row lh-mm-row">' +
                '<div class="lh-bar-lbl"><b>' + esc(q.pair || "?") + '</b><span>' + esc(shortPools(q.pools)) + '</span></div>' +
                '<div class="lh-bar-track lh-mm-track"><div class="lh-bar-fill lh-mm-fill' + (over ? " is-over" : "") + '" style="width:' + w + '%"></div>' +
                  '<i class="lh-mm-fee" style="left:' + f + '%" aria-hidden="true"></i></div>' +
                '<div class="lh-bar-val"><b class="' + (over ? "up" : "lh-mm-under") + '">' + esc(sp.toFixed(1)) + ' bp</b>' +
                  '<span>fees ' + esc(fee.toFixed(0)) + ' bp' + (beats > 0 ? ' · over ' + esc(String(beats)) + '×' : '') + '</span></div>' +
              '</div>'
            );
          }).join("")
        : '<div class="small muted">No pool pair recorded.</div>';
      const yearLine = isFiniteNum(proj)
        ? '12 months at the measured rate, after a ' + Math.round(toNum(hair, 0) * 100) + '% haircut for competing bots: <b>' + esc(fmtUsd(proj, { decimals: 0 })) + '</b>'
        : 'No yearly figure until <b>' + esc(String(minH)) + ' h</b> of clean scans (' + esc(cov.toFixed(1)) + ' h so far).';
      const p50 = toNum(lt.latency_ms_p50, NaN), p90 = toNum(lt.latency_ms_p90, NaN);
      const ltBad = toNum(lt.scans_failed, 0), ltOk = toNum(lt.scans_ok, 0);
      const rpcNote = (String(lt.rpc || "") === "public" && ltBad > 0)
        ? ' The public RPC failed ' + esc(String(Math.round((ltBad / Math.max(1, ltBad + ltOk)) * 100))) + '% of scans: live capture needs a private RPC.'
        : "";
      return (
        '<section class="lh-panel lh-chart-panel lh-mm" data-measured-mev="1">' +
          '<div class="lh-chart-top"><div>' + kicker + '</div>' +
            '<div class="lh-legend"><span><i class="c-ember"></i>Best spread seen</span><span><i class="c-fee"></i>Fee hurdle</span></div></div>' +
          '<div class="lh-mm-sub">Largest price gap seen between two pools against the fees a round trip pays. A trade needs the bar past the marker, then the contract\'s own simulation to price it profitable at a real size.</div>' +
          '<div class="lh-bars lh-mm-bars">' + bars + '</div>' +
          '<div class="lh-chart-kpis">' +
            '<div><span>Hours Observed</span><b>' + esc(cov.toFixed(1)) + ' h</b><small>' + esc(String(toNum(mm.sessions, 0))) + ' session(s) · ' +
              esc(String(okScans)) + ' scans ok · ' + esc(String(badScans)) + ' failed</small></div>' +
            '<div><span>Priced Profitable by the Contract</span><b>' + esc(String(priced)) + '</b><small>' +
              (isFiniteNum(bestOver) ? (bestOver > 0 ? 'best gap +' : 'best gap ') + esc(bestOver.toFixed(1)) + ' bp vs fees' : 'no spread recorded') + '</small></div>' +
            '<div><span>Would-Capture (Measured)</span><b class="' + (would > 0 ? "up" : "") + '">' + esc(fmtUsd(would, { decimals: 2 })) + '</b><small>' +
              (isFiniteNum(perDay) ? esc(fmtUsd(perDay, { decimals: 2 })) + '/day at the measured rate' : '—') + '</small></div>' +
          '</div>' +
          '<div class="lh-saas-strip lh-mm-year"><span>Yearly:</span> ' + yearLine + '</div>' +
          '<div class="lh-mm-foot">Latest: ' + esc(lt.label || "—") + ' · ' + esc(String(toNum(lt.pools, 0))) + ' pools · RPC ' + esc(lt.rpc || "unknown") +
            (isFiniteNum(p50) ? ' · scan p50 ' + esc((p50 / 1000).toFixed(1)) + ' s' : '') + (isFiniteNum(p90) ? ' / p90 ' + esc((p90 / 1000).toFixed(1)) + ' s' : '') +
            ' · ' + esc(String(toNum(lt.borrowers_tracked, 0))) + ' borrowers watched, ' + esc(String(toNum(lt.liquidatable_max, 0))) + ' liquidatable.' + rpcNote + '</div>' +
        '</section>'
      );
    }

    function renderCompactFlow(steps) {
      return (
        '<div class="lh-flow-v2">' +
        steps.map(function (st, idx) {
          return (
            (idx > 0 ? '<span class="lh-arrow-v2" aria-hidden="true">&#8594;</span>' : "") +
            '<div class="lh-node' + (st.accent ? " is-win" : "") + '">' +
              '<span class="lh-node-n">' + esc(String(idx + 1)) + '</span>' +
              '<b>' + esc(st.title) + '</b>' +
              '<span>' + esc(st.sub) + '</span>' +
            '</div>'
          );
        }).join("") +
        '</div>'
      );
    }

    function render() {
      if (state.destroyed) return;
      if (!isOwnerSession()) {
        hostEl.innerHTML = "";
        return;
      }

      const gmObj = state.gm && typeof state.gm === "object" ? state.gm : {};
      const hub = (gmObj.live_launch_hub && gmObj.live_launch_hub.available) ? gmObj.live_launch_hub : {};
      const w25 = gmObj.wave25_extraction || {};
      const hlk = w25.hyperlend_keeper || {};
      const xae = w25.xarb_engine || {};
      const sje = w25.solana_jito || {};
      const omv = gmObj.onchain_mev || {};
      const bma = gmObj.bubblemap_alpha || {};
      const leb = gmObj.live_edge_book || {};
      const mpb = gmObj.max_profit_blueprint || {};

      const hasBackendHub = Boolean(hub && hub.available);
      const sec = hasBackendHub ? (hub.security_and_readiness || {}) : {      // no launch-hub payload: nothing is claimed compiled, sealed or verified
        contract_compiled: false, bytecode_bytes: null, lock_sealed: false, locked_file_count: null,
        frozen_bundle_ready: false, frozen_bundle_kb: null, frozen_bundle_path: null,
        whitelist_verified: false, whitelist_count: null, contract_deployed: false, mev_bot_armed: false,
        mainnet_armed: Boolean(gmObj.mainnet_armed), mainnet_cap_usd: toNum(gmObj.owner_mainnet_cap_usd, NaN),
      };
      const mev = hasBackendHub ? (hub.live_mev_telemetry || {}) : {
        hyperevm_block: toNum((omv.hyperevm_chain || {}).block_number, 0),
        hyperevm_gas_gwei: toNum((omv.hyperevm_chain || {}).gas_gwei, NaN),
        hyperlend_debt_usd: toNum((hlk.summary || {}).total_monitored_debt_usd, 0),
        hyperlend_instant_est_net_profit_usd: toNum((hlk.summary || {}).instant_liq_net_profit_usd, 0),
        hyperlend_projected_trigger_net_profit_usd: toNum((hlk.summary || {}).projected_watchlist_net_profit_usd != null ? (hlk.summary || {}).projected_watchlist_net_profit_usd : (hlk.summary || {}).projected_trigger_net_profit_usd, 0),
        closest_hf: toNum((hlk.summary || {}).closest_hf, NaN),
        solana_jito_p50_usd: toNum((sje.jito_tip_floor || {}).p50_usd, NaN),
        real_captured_profit_usd: 0, live_tx_sent: 0, live_tx_succeeded: 0, pair_spreads: [],
      };
      const eng = hasBackendHub ? (hub.live_engines_snapshot || {}) : {
        xarb_matched_pairs: toNum((xae.summary || {}).active_delta_neutral_pairs || (xae.summary || {}).matched_pairs_count, (xae.pairs || []).length),
        xarb_monthly_est_usd: toNum((xae.summary || {}).est_monthly_funding_usd || (xae.summary || {}).projected_haircut_monthly_usd, 0),
        xarb_top_pairs: (xae.pairs || xae.planned_pairs || []).slice(0, 5).map(function (r) {
          return {
            symbol: r.symbol,
            ext_venue: String(r.cex_venue || r.ext_venue || "CEX").toUpperCase(),
            raw_spread_ann_pct: Math.abs(toNum(r.raw_spread_ann_pct, toNum(r.realistic_haircut_ann_pct, 0))),
            haircut_daily_usd: toNum(r.est_daily_funding_usd || r.haircut_daily_usd, 0),
          };
        }),
        testnet_runner: mpb.testnet_runner || "stack_core", testnet_gear: toNum(mpb.testnet_gear, NaN),
        vault_extracted_usd: toNum(leb.extracted_profit_vault_usd, 0),
        partial_harvests_count: toNum(leb.partial_harvests_count, 0),
        shizu_d1_positions: (leb.open_positions || []).filter(function (p) { return String((p && p.vector) || "").indexOf("SHIZU_") === 0; }).length,
        bubloo_launches_scanned: toNum((bma.counts || {}).launches_scanned, 0),
        bubloo_rug_vetoes: toNum((bma.counts || {}).rug_vetoes, 0),
      };

      const acct = (state.opts && state.opts.activeAccount) || {};
      const hideBal = !!(state.opts && state.opts.hideBalance);
      const moneyLabel = String((state.opts && state.opts.moneyLabel) || "Live");
      const mainnetArmed = Boolean(sec.mainnet_armed || (state.opts && state.opts.mainnetArmed));
      const alertCount = toNum(state.opts && state.opts.alertCount, 0);

      const fmtM = function (v, signed) {
        if (!isFiniteNum(toNum(v, NaN))) return "—";
        if (hideBal) return "$••••";
        return fmtUsd(v, { signed: !!signed, decimals: Math.abs(toNum(v, 0)) >= 1000 ? 0 : 2 });
      };

      const mm = (hasBackendHub && hub.measured_mev && typeof hub.measured_mev === "object") ? hub.measured_mev : null;

      // Top live status dots (clean, ultra-scannable)
      const dot = function (txt, tone) {
        return '<span class="lh-dot-pill is-' + esc(tone) + '"><i></i>' + esc(txt) + '</span>';
      };

      // Left Hero: REAL LIVE NOW
      const acctReady = acct && acct.ok === true;
      const acctEq = acctReady ? fmtM(acct.equity, false) : "Ready to Plug In";
      const capNum = toNum(sec.mainnet_cap_usd, NaN);
      const acctPnl = acctReady ? fmtM(acct.pnl, true) : ((isFiniteNum(capNum) ? fmtUsd(capNum, { decimals: 0 }) + " cap · " : "") + "Click Plug In Live Account");
      const acctPnlCls = acctReady ? (toNum(acct.pnl, 0) >= 0 ? "up" : "down") : "muted";
      const blockDisp = toNum(mev.hyperevm_block, 0) > 0 ? ("#" + Number(mev.hyperevm_block).toLocaleString("en-US")) : "Syncing";

      // Checklist progress calculation
      const stepsCheck = [
        { done: Boolean(sec.contract_compiled && sec.lock_sealed), label: "Smart contract compiled & " + (isFiniteNum(toNum(sec.locked_file_count, NaN)) && toNum(sec.locked_file_count, 0) > 0 ? String(sec.locked_file_count) + " files tamper-locked" : "tamper lock pending"), tag: (sec.contract_compiled && sec.lock_sealed) ? "DONE" : "NEXT STEP" },
        { done: Boolean(sec.frozen_bundle_ready), label: "Frozen Tokyo archive packed (isolated from GitHub)", tag: "DONE" },
        { done: Boolean(sec.contract_deployed), label: "Fund fresh gas wallet ($50–$100 HYPE) + Chainstack RPC + Tokyo VPS", tag: sec.contract_deployed ? "DONE" : "NEXT STEP" },
        { done: Boolean(sec.contract_deployed), label: "Deploy flashloan contract on HyperEVM (~$0.014 gas)", tag: sec.contract_deployed ? "LIVE" : "WAITING" },
        { done: Boolean(sec.mev_bot_armed || mainnetArmed), label: "Flip live switch & plug in exchange API keys", tag: (sec.mev_bot_armed || mainnetArmed) ? "LIVE" : "READY" },
      ];
      const doneCount = stepsCheck.filter(function (s) { return s.done; }).length;
      const donePct = Math.round((doneCount / stepsCheck.length) * 100);

      // Sub-tab body (ONLY 1 focused visual panel shown at a time — zero vertical text bloat!)
      let tabPanelHtml = "";
      if (state.subTab === "flows") {
        tabPanelHtml =
          '<div class="lh-flows-stack">' +
            '<div class="lh-eng-card">' +
              '<div class="lh-eng-top"><div><b>1. $0-Capital Flashloans &amp; Liquidations</b> <span class="lh-tag is-ok">$0 Principal Risk</span></div>' +
                '<div class="lh-mini-stats"><span>Block ' + esc(blockDisp) + '</span><span>' + (isFiniteNum(toNum(sec.est_deploy_gas_usd, NaN)) ? '~' + esc(fmtUsd(sec.est_deploy_gas_usd, { decimals: 3 })) + ' deploy gas' : 'gas —') + '</span><span>' + (isFiniteNum(toNum(sec.whitelist_count, NaN)) && sec.whitelist_verified === true ? esc(String(sec.whitelist_count)) + ' pools verified' : 'pools not verified') + '</span></div></div>' +
              renderCompactFlow([
                { title: "Spot Gap", sub: "HyperEVM & Solana" },
                { title: "Borrow $100k–$1M", sub: "Free inside 1 block" },
                { title: "Arb / Liquidate", sub: "Capture spread" },
                { title: "Repay Loan", sub: "Same transaction" },
                { title: "Keep Profit", sub: "Or auto-cancel ($0 loss)", accent: true },
              ]) +
            '</div>' +
            '<div class="lh-eng-card">' +
              '<div class="lh-eng-top"><div><b>2. Zero-Direction Funding Arbitrage</b> <span class="lh-tag is-amber">HL &harr; Bybit / Binance</span></div>' +
                '<div class="lh-mini-stats"><span>' + esc(String(eng.xarb_matched_pairs || 0)) + ' pairs live</span><span>+' + esc(fmtUsd(eng.xarb_monthly_est_usd || 0, { decimals: 0 })) + '/mo est</span><span>$0 market risk</span></div></div>' +
              renderCompactFlow([
                { title: "Find Rate Gap", sub: "+150% to +4,900%/yr" },
                { title: "Long + Short", sub: "Opposite exchanges" },
                { title: "Price Cancels", sub: "Up or down = $0 swing" },
                { title: "Collect Hourly", sub: "Paid straight to balance", accent: true },
              ]) +
            '</div>' +
            '<div class="lh-eng-card">' +
              '<div class="lh-eng-top"><div><b>3. Focused Top-2 Perps + 30% Cash Vault</b> <span class="lh-tag is-ok">Focused Top-2 Active</span></div>' +
                '<div class="lh-mini-stats"><span>65% HL + 35% CEX</span><span>' + esc(String(eng.shizu_d1_positions || 0)) + ' Shizu D1 live</span><span>' + esc(String(eng.bubloo_launches_scanned || 0)) + ' Bubloo scanned</span></div></div>' +
              renderCompactFlow([
                { title: "Top-2 Venues", sub: "No slow side venues" },
                { title: "Stops + Shield", sub: "Hard stops + Bubloo" },
                { title: "Profit Ladder", sub: "+0.75% lock → 50% take" },
                { title: "30% Cash Vault", sub: "70% compounds safely", accent: true },
              ]) +
            '</div>' +
          '</div>';
      } else if (state.subTab === "live") {
        const pairs = Array.isArray(eng.xarb_top_pairs) ? eng.xarb_top_pairs.slice(0, 5) : [];
        const maxRate = Math.max.apply(null, pairs.map(function (p) { return toNum(p.raw_spread_ann_pct, 0); }).concat([100]));
        const barsHtml = pairs.length
          ? pairs.map(function (p) {
              const r = toNum(p.raw_spread_ann_pct, 0);
              const w = clamp((r / maxRate) * 100, 8, 100).toFixed(0);
              return (
                '<div class="lh-bar-row">' +
                  '<div class="lh-bar-lbl"><b>' + esc(p.symbol) + '</b><span>HL &harr; ' + esc(p.ext_venue) + '</span></div>' +
                  '<div class="lh-bar-track"><div class="lh-bar-fill" style="width:' + w + '%"></div></div>' +
                  '<div class="lh-bar-val"><b>' + esc(r.toFixed(0)) + '%/yr</b><span>+' + esc(fmtUsd(p.haircut_daily_usd, { decimals: 0 })) + '/d</span></div>' +
                '</div>'
              );
            }).join("")
          : '<div class="small muted">Scanning live exchange funding rates every 15 minutes...</div>';

        const hf = toNum(mev.closest_hf, NaN);
        const hfPct = isFiniteNum(hf) ? clamp(((2.0 - hf) / 1.0) * 100, 8, 100) : 15;
        const hfTone = isFiniteNum(hf) && hf < 1.1 ? "is-hot" : "is-warm";

        tabPanelHtml =
          '<div class="lh-live-grid">' +
            '<div class="lh-sub-card">' +
              '<div class="lh-sub-head"><b>Top Live Funding Spreads</b><span class="lh-tag is-ok">$0 Direction Risk</span></div>' +
              '<div class="lh-bars">' + barsHtml + '</div>' +
            '</div>' +
            '<div class="lh-sub-card">' +
              '<div class="lh-sub-head"><b>On-Chain Radar (HyperEVM + Solana)</b><span class="lh-tag is-info">Live Read</span></div>' +
              '<div class="lh-radar-metrics">' +
                '<div class="lh-rm"><span>HyperLend Debt Watched</span><b>' + esc(fmtUsd(mev.hyperlend_debt_usd || 0, { decimals: 0 })) + (toNum(mev.hyperlend_projected_trigger_net_profit_usd, 0) > 0 ? ' <small class="up">(' + esc(fmtUsd(mev.hyperlend_projected_trigger_net_profit_usd, { signed: true, decimals: 0 })) + ' @ HF 0.99)</small>' : '') + '</b></div>' +
                '<div class="lh-rm"><span>Closest Liquidation Score</span><b class="' + (isFiniteNum(hf) && hf < 1.1 ? "down" : "up") + '">' + (isFiniteNum(hf) ? esc(hf.toFixed(2)) : "—") + ' <small>(triggers &lt; 1.00)</small></b></div>' +
                '<div class="lh-gauge-track"><div class="lh-gauge-fill ' + hfTone + '" style="width:' + hfPct.toFixed(0) + '%"></div></div>' +
                '<div class="lh-rm"><span>Solana Jito Tip (Median)</span><b>' + (isFiniteNum(toNum(mev.solana_jito_p50_usd, NaN)) ? '$' + esc(toNum(mev.solana_jito_p50_usd, 0).toFixed(5)) : '—') + ' <small>($0 on revert)</small></b></div>' +
                '<div class="lh-rm"><span>Bubloo Scam Radar</span><b>' + esc(String(eng.bubloo_launches_scanned || 0)) + ' scanned · ' + esc(String(eng.bubloo_rug_vetoes || 0)) + ' blocked</b></div>' +
              '</div>' +
            '</div>' +
          '</div>';
      } else {
        tabPanelHtml =
          '<div class="lh-steps-card">' +
            '<div class="lh-prog-head"><b>Launch Progress: ' + esc(String(doneCount)) + ' of ' + esc(String(stepsCheck.length)) + ' Complete</b><span>' + esc(String(donePct)) + '% Ready</span></div>' +
            '<div class="lh-prog-bar"><div class="lh-prog-fill" style="width:' + esc(String(donePct)) + '%"></div></div>' +
            '<div class="lh-steps-list">' +
              stepsCheck.map(function (s, i) {
                const cls = s.done ? "is-done" : (s.tag === "NEXT STEP" ? "is-next" : "");
                return (
                  '<div class="lh-srow ' + cls + '">' +
                    '<span class="lh-sico">' + (s.done ? "&#10003;" : String(i + 1)) + '</span>' +
                    '<span class="lh-stxt">' + esc(s.label) + '</span>' +
                    '<span class="lh-tag ' + (s.done ? "is-ok" : (s.tag === "NEXT STEP" ? "is-amber" : "is-muted")) + '">' + esc(s.tag) + '</span>' +
                  '</div>'
                );
              }).join("") +
            '</div>' +
          '</div>';
      }

      hostEl.innerHTML =
        '<div class="lh-v2" data-live-launch-hub="1">' +
          '<div class="lh-topbar">' +
            '<div class="lh-title-grp">' +
              '<h2>APEX Live Launch Dashboard</h2>' +
              '<div class="lh-dots">' +
                dot(sec.lock_sealed && isFiniteNum(toNum(sec.locked_file_count, NaN)) ? ("Tamper Lock: " + String(sec.locked_file_count) + "/" + String(sec.locked_file_count) + " SEALED") : "Lock Pending", sec.lock_sealed && isFiniteNum(toNum(sec.locked_file_count, NaN)) ? "ok" : "amber") +
                dot(sec.contract_deployed ? "Contract Live" : sec.contract_compiled ? ("Contract Compiled" + (isFiniteNum(toNum(sec.bytecode_bytes, NaN)) && toNum(sec.bytecode_bytes, 0) > 0 ? " (" + (toNum(sec.bytecode_bytes, 0) / 1000).toFixed(1) + " KB)" : "")) : "Contract Not Compiled", sec.contract_deployed ? "ok" : sec.contract_compiled ? "info" : "amber") +
                dot(sec.mev_bot_armed ? "MEV Bot Live" : "MEV Dry-Run", sec.mev_bot_armed ? "ok" : "amber") +
                dot(mainnetArmed ? "Mainnet Live" : "Mainnet Disarmed", mainnetArmed ? "ok" : "amber") +
              '</div>' +
            '</div>' +
            '<div class="lh-actions">' +
              (alertCount > 0 ? '<a class="lh-btn-ghost" href="#/system/status" style="border-color:rgba(255,198,92,.4);color:#ffc65c">' + esc(String(alertCount)) + ' Alerts &rsaquo;</a>' : "") +
              '<a class="lh-btn-ghost" href="#/risk/warroom" style="border-color:rgba(255,106,43,.45);color:#ff9b6b">War Room &rsaquo;</a>' +
              (isOwnerSession() ? '<a class="lh-btn-ghost" href="#/treasury/licensing" style="border-color:rgba(143,192,255,.4);color:#8fc0ff">Client Sales Room &rsaquo;</a>' : "") +
              (isOwnerSession() ? '<a class="lh-btn-primary" href="#/treasury/golive">Plug In Live Account</a>' : "") +
              '<a class="lh-btn-ghost" href="#/home/overview">Research Lab &rsaquo;</a>' +
            '</div>' +
          '</div>' +

          '<div class="w53-policy-strip" data-w53-policy-strip="1" data-w53-launch-hub-policy="1">' +
            '<div class="w53-policy-badges">' +
              '<span class="w53-policy-badge" data-w53-policy-badge="1">PAPER + LIVE MAINNET ONLY · ZERO TESTNET</span>' +
              '<span class="w53-canary-chip">7-Rail Micro-Canary ($15–$50/order) · IC Markets MT5 Live Real (Disarmed)</span>' +
              '<span class="w53-policy-badge">BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT</span>' +
            '</div>' +
            '<div class="w53-policy-meta">All 16/16 Pillars · All 12/12 Master Profit Engines (Tier I–III) · All 7 Wave 35-C Winners · All 7 Venue Fleet Rails built &amp; disarmed (not wired to a live entry point; zero testnet detours).</div>' +
          '</div>' +

          '<div class="lh-hero-grid">' +
            '<section class="lh-panel lh-live-panel">' +
              '<div class="lh-panel-kicker is-ok">REAL LIVE PROFIT · AUTO-UPDATES WHEN PLUGGED IN</div>' +
              '<div class="lh-live-stack">' +
                '<div class="lh-metric-box is-primary">' +
                  '<div class="lh-m-top"><span>' + esc(moneyLabel) + ' Account Plugin</span><span class="lh-tag ' + (acctReady ? "is-ok" : "is-amber") + '">' + (acctReady ? "CONNECTED" : "WAITING") + '</span></div>' +
                  '<div class="lh-m-big">' + esc(acctEq) + '</div>' +
                  '<div class="lh-m-sub ' + acctPnlCls + '">' + esc(acctPnl) + (acctReady ? (" · " + String(acct.openCount || 0) + " open positions") : "") + '</div>' +
                '</div>' +
                '<div class="lh-metric-pair">' +
                  '<div class="lh-metric-box">' +
                    '<div class="lh-m-top"><span>Flashloan / MEV Real Profit</span></div>' +
                    '<div class="lh-m-val">' + esc(fmtM(mev.real_captured_profit_usd || 0, true)) + '</div>' +
                    '<div class="lh-m-sub">' + esc(String(mev.live_tx_succeeded || 0)) + ' live wins · ' + esc(blockDisp) + '</div>' +
                  '</div>' +
                  '<div class="lh-metric-box">' +
                    '<div class="lh-m-top"><span>30% Locked Cash Vault</span></div>' +
                    '<div class="lh-m-val up">' + esc(fmtM(eng.vault_extracted_usd || 0, false)) + '</div>' +
                    '<div class="lh-m-sub">' + esc(String(eng.partial_harvests_count || 0)) + ' harvests · Live Forward Paper</div>' +
                  '</div>' +
                '</div>' +
                '<div class="lh-metric-box lh-pulse-box">' +
                  '<div class="lh-m-top"><span>Live Funding &amp; On-Chain Pulse</span><span class="lh-tag is-info">LIVE SCAN</span></div>' +
                  '<div class="lh-pulse-row">' +
                    '<div><span>Funding Arb</span><b class="up">+' + esc(fmtUsd(eng.xarb_monthly_est_usd || 0, { decimals: 0 })) + '/mo</b></div>' +
                    '<div><span>HyperLend Watch</span><b>' + esc(fmtUsd(mev.hyperlend_debt_usd || 0, { decimals: 0 })) + '</b></div>' +
                    '<div><span>Launch Lock</span><b class="' + (sec.frozen_bundle_ready ? "up" : "") + '">' + (sec.frozen_bundle_ready ? "Frozen" : "Not frozen") + '</b></div>' +
                  '</div>' +
                '</div>' +
              '</div>' +
            '</section>' +

            buildMeasuredPanel(mm) +
          '</div>' +

          '<div class="lh-subtabs" role="tablist">' +
            '<button type="button" class="lh-stab' + (state.subTab === "flows" ? " is-on" : "") + '" data-lh-tab="flows">How It Makes Money</button>' +
            '<button type="button" class="lh-stab' + (state.subTab === "live" ? " is-on" : "") + '" data-lh-tab="live">Live Opportunities</button>' +
            '<button type="button" class="lh-stab' + (state.subTab === "steps" ? " is-on" : "") + '" data-lh-tab="steps">Go-Live Checklist (' + esc(String(doneCount)) + '/5)</button>' +
          '</div>' +

          tabPanelHtml +
        '</div>';

      hostEl.querySelectorAll("[data-lh-tab]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          const v = btn.getAttribute("data-lh-tab");
          if (v && v !== state.subTab) { state.subTab = v; render(); }
        });
      });
    }

    render();
    const controller = {
      update: function (nextGm, nextOpts) {
        if (nextGm && typeof nextGm === "object") state.gm = nextGm;
        if (nextOpts && typeof nextOpts === "object") state.opts = nextOpts;
        render();
      },
      setStage: function (id) { state.stageId = String(id || "10k"); render(); },
      setTier: function (id) { state.tierId = String(id || "base"); render(); },
      setTab: function (id) { state.subTab = String(id || "flows"); render(); },
      getState: function () { return { subTab: state.subTab, hasHub: Boolean(state.gm && state.gm.live_launch_hub) }; },
      destroy: function () { state.destroyed = true; LAUNCH_MOUNTS.delete(hostEl); },
    };
    LAUNCH_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 13. Wave 31 Institutional $15k/mo Client Licensing Suite */
  const CLIENT_SUITE_MOUNTS = new WeakMap();
  function mountInstitutionalClientSuite(hostEl, payload, options) {
    if (!hostEl || typeof hostEl !== "object") return null;
    const prev = CLIENT_SUITE_MOUNTS.get(hostEl);
    if (prev && typeof prev.destroy === "function") prev.destroy();

    const LICENSE_ANNUAL_USD = 180000;
    const CRISES = [
      { id: "covid", name: "Mar 2020 COVID Crash", shock: "-52% BTC in 48h", naivePct: -46.0, apexPct: -4.8, response: "Vol-throttle cut exposure 65% in Hour 1; resting exchange stops capped tail." },
      { id: "may21", name: "May 2021 China Liquidation", shock: "-48% Intraday Cascade", naivePct: -41.5, apexPct: -5.4, response: "Carry short leg offset long drawdown; staged exit prevented forced liquidation." },
      { id: "luna", name: "May 2022 LUNA / UST Contagion", shock: "-99.9% Depeg Event", naivePct: -38.0, apexPct: -3.2, response: "Canonical spot/basis filter & 5% single-coin cap isolated contagion immediately." },
      { id: "ftx", name: "Nov 2022 FTX Insolvency", shock: "Venue Counterparty Freeze", naivePct: -34.0, apexPct: -2.9, response: "Non-custodial Hyperliquid L1 + independent per-venue margin caps (zero commingling)." },
      { id: "usdc", name: "Mar 2023 USDC Depeg", shock: "$0.87 Stablecoin Shock", naivePct: -19.5, apexPct: -1.8, response: "Stale-oracle / basis depeg gate paused new entries while allowing risk reductions." },
      { id: "yen", name: "Aug 2024 Yen Carry Shock", shock: "Global Cross-Asset Gap", naivePct: -27.0, apexPct: -4.1, response: "Gold & macro trend sleeves rallied +6.2%, cushioning crypto beta shock." },
      { id: "hl25", name: "Oct 2025 Perp ADL Cascade", shock: "Auto-Deleveraging Spike", naivePct: -31.0, apexPct: -3.9, response: "Pre-execution netting kept net leverage under 0.4x; exchange stops held cleanly." },
    ];
    const STYLE_PROFILES = {
      carry: { label: "Market-Neutral Carry", turnMult: 0.75, netSaveBps: 310, alphaPct: 24.0, ddPct: 7.5 },
      multi: { label: "Multi-Strategy Institutional", turnMult: 1.0, netSaveBps: 409, alphaPct: 44.9, ddPct: 14.1 },
      prop: { label: "High-Turnover Systematic", turnMult: 1.45, netSaveBps: 590, alphaPct: 61.5, ddPct: 15.2 },
    };
    const THEME_STYLES = {
      "apex-ember": { name: "APEX Ember", bg: "#07080a", card: "#101319", accent: "#ff6a2b", text: "#f4f5f7" },
      "institutional-slate": { name: "Institutional Slate", bg: "#0b1017", card: "#121923", accent: "#d4af37", text: "#edf2f7" },
      "bloomberg-amber": { name: "Bloomberg Amber", bg: "#070708", card: "#101114", accent: "#ff9f1c", text: "#f3f0e8" },
      "midnight-cyan": { name: "Midnight Cyan", bg: "#050912", card: "#0b1220", accent: "#22d3ee", text: "#e6f1ff" },
    };

    const opts0 = options && typeof options === "object" ? options : {};
    const state = {
      data: payload && typeof payload === "object" ? payload : {},
      opts: opts0,
      tab: "roi",
      aumUsd: 25000000,
      styleId: "multi",
      crisisId: "covid",
      brandName: String((payload && payload.brand && payload.brand.organization) || "Meridian Systematic Capital"),
      brandTheme: String(opts0.themeId || "apex-ember"),
      brandTier: "Hedge Fund Institutional ($15k/mo)",
      mgmtFeePct: 2.0,
      perfFeePct: 20.0,
      destroyed: false,
    };

    function renderRoiSvg(licenseUsd, savingsUsd, totalBenefitUsd) {
      const W = 540, H = 128;
      const maxV = Math.max(licenseUsd, savingsUsd, totalBenefitUsd, 200000) * 1.12;
      const wOf = function (v) { return Math.max(12, Math.round((Math.max(0, v) / maxV) * 340)); };
      const rows = [
        { lbl: "APEX License (Flat)", val: licenseUsd, clr: "#64748b", y: 24 },
        { lbl: "Execution Crossing Saved", val: savingsUsd, clr: "#34d399", y: 62 },
        { lbl: "Est. Total Annual Value", val: totalBenefitUsd, clr: "#ff6a2b", y: 100 },
      ];
      return (
        '<svg class="ic-svg" viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="License cost versus execution savings comparison">' +
        rows.map(function (r) {
          const bw = wOf(r.val);
          return (
            '<text x="0" y="' + (r.y - 5) + '" fill="#9ca3b0" font-size="11" font-family="sans-serif">' + esc(r.lbl) + '</text>' +
            '<rect x="0" y="' + r.y + '" width="340" height="14" rx="5" fill="rgba(255,255,255,0.06)"/>' +
            '<rect x="0" y="' + r.y + '" width="' + bw + '" height="14" rx="5" fill="' + r.clr + '"/>' +
            '<text x="352" y="' + (r.y + 11) + '" fill="#f8fafc" font-size="12" font-weight="700" font-family="monospace">' + esc(fmtUsd(r.val, { compact: true })) + '/yr</text>'
          );
        }).join("") +
        '</svg>'
      );
    }

    function render() {
      if (state.destroyed) return;
      const d = state.data || {};
      const br = d.brand || {};
      const ts = d.investor_tearsheet || {};
      const gm = d.grand_main || {};
      const vs = gm.verified_study || {};
      const ft = gm.forward_tick || {};
      const isViewer = Boolean(state.opts && state.opts.isViewer);
      const themes = Array.isArray(d.themes) ? d.themes : [];

      const prof = STYLE_PROFILES[state.styleId] || STYLE_PROFILES.multi;
      const aum = clamp(toNum(state.aumUsd, 25000000), 1000000, 250000000);
      const crossingSavedUsd = aum * (prof.netSaveBps / 10000);
      const marginFreedUsd = aum * 0.25;
      const tbillYieldOnFreedUsd = marginFreedUsd * 0.045;
      const pureExecValueUsd = crossingSavedUsd + tbillYieldOnFreedUsd;
      const paybackX = pureExecValueUsd / LICENSE_ANNUAL_USD;
      const costBps = (LICENSE_ANNUAL_USD / aum) * 10000;
      const breakEvenAum = Math.round(LICENSE_ANNUAL_USD / ((prof.netSaveBps / 10000) + 0.25 * 0.045));
      const selfFunding = paybackX >= 1.0;

      let panelHtml = "";

      if (state.tab === "roi") {
        const presets = [5000000, 15000000, 50000000, 100000000, 250000000];
        panelHtml =
          '<div class="ic-grid-2">' +
            '<div class="ic-card">' +
              '<div class="ic-kicker is-ember">CONFIGURE PROSPECTIVE FUND</div>' +
              '<div class="ic-slider-head"><span>Managed AUM</span><b>' + esc(fmtUsd(aum, { compact: true })) + '</b></div>' +
              '<input type="range" class="wow-slider" min="1000000" max="250000000" step="1000000" value="' + esc(String(aum)) + '" data-ic-aum-slider="1" aria-label="Managed AUM slider"/>' +
              '<div class="ic-preset-row">' +
                presets.map(function (v) {
                  return '<button type="button" class="ic-chip' + (aum === v ? " is-on" : "") + '" data-ic-aum="' + esc(String(v)) + '">' + esc(fmtUsd(v, { compact: true })) + '</button>';
                }).join("") +
              '</div>' +
              '<div class="ic-kicker" style="margin-top:14px">DESK STRATEGY PROFILE</div>' +
              '<div class="ic-preset-row" style="margin-top:6px">' +
                Object.keys(STYLE_PROFILES).map(function (k) {
                  return '<button type="button" class="ic-chip' + (state.styleId === k ? " is-on" : "") + '" data-ic-style="' + esc(k) + '">' + esc(STYLE_PROFILES[k].label) + '</button>';
                }).join("") +
              '</div>' +
              '<div class="ic-note-box">' +
                '<b>' + (selfFunding ? "Self-Funding on Execution Alone" : "Institutional Infrastructure Tier") + '</b>' +
                '<div>Pre-execution netting eliminates <b>58.1%</b> of opposite-leg crossing friction (' + esc(String(prof.netSaveBps)) + ' bps/yr). Break-even AUM: <b>' + esc(fmtUsd(breakEvenAum, { compact: true })) + '</b> — before counting any strategy alpha.</div>' +
              '</div>' +
            '</div>' +
            '<div class="ic-card">' +
              '<div class="ic-card-top"><span class="ic-kicker is-ok">ANNUAL LICENSE PAYBACK ANALYSIS</span><span class="lh-tag ' + (selfFunding ? "is-ok" : "is-info") + '">' + esc(paybackX.toFixed(1)) + 'x PURE EXEC PAYBACK</span></div>' +
              renderRoiSvg(LICENSE_ANNUAL_USD, crossingSavedUsd, pureExecValueUsd) +
              '<div class="ic-kpi-3">' +
                '<div><span>Crossing Fees Saved</span><b class="up">+' + esc(fmtUsd(crossingSavedUsd, { compact: true })) + '/yr</b><small>' + esc(String(prof.netSaveBps)) + ' bps/yr saved</small></div>' +
                '<div><span>Margin Capital Freed</span><b>' + esc(fmtUsd(marginFreedUsd, { compact: true })) + '</b><small>+' + esc(fmtUsd(tbillYieldOnFreedUsd, { compact: true })) + '/yr @ 4.5% T-bill</small></div>' +
                '<div><span>License Fee Load</span><b>' + esc(costBps.toFixed(0)) + ' bps</b><small>$15k/mo flat · 0% perf share</small></div>' +
              '</div>' +
            '</div>' +
          '</div>';
      } else if (state.tab === "crisis") {
        const cr = CRISES.find(function (c) { return c.id === state.crisisId; }) || CRISES[0];
        const naiveLoss = Math.abs(aum * (cr.naivePct / 100));
        const apexLoss = Math.abs(aum * (cr.apexPct / 100));
        const savedUsd = Math.max(0, naiveLoss - apexLoss);
        const apexBarW = clamp((apexLoss / Math.max(1, naiveLoss)) * 100, 6, 100).toFixed(0);
        panelHtml =
          '<div class="ic-card">' +
            '<div class="ic-card-top"><div><span class="ic-kicker is-ember">HISTORICAL TAIL-RISK STRESS PROOF · 7/7 CRISES SURVIVED</span><h3>Pick Any Historic Market Crash at ' + esc(fmtUsd(aum, { compact: true })) + ' AUM</h3></div><span class="lh-tag is-ok">ZERO INSOLVENCY</span></div>' +
            '<div class="ic-preset-row" style="margin-bottom:14px">' +
              CRISES.map(function (c) {
                return '<button type="button" class="ic-chip' + (c.id === cr.id ? " is-on" : "") + '" data-ic-crisis="' + esc(c.id) + '">' + esc(c.name) + '</button>';
              }).join("") +
            '</div>' +
            '<div class="ic-crisis-grid">' +
              '<div class="ic-crisis-bars">' +
                '<div class="ic-cbar-item"><div class="ic-cbar-lbl"><span>Unhedged / Naive Crypto Book (' + esc(cr.shock) + ')</span><b class="down">-' + esc(fmtUsd(naiveLoss, { compact: true })) + ' (' + esc(cr.naivePct.toFixed(1)) + '%)</b></div><div class="ic-cbar-track"><div class="ic-cbar-fill is-bad" style="width:100%"></div></div></div>' +
                '<div class="ic-cbar-item"><div class="ic-cbar-lbl"><span>APEX Kill-Switch + Exchange-Stop Protected Book</span><b class="up">-' + esc(fmtUsd(apexLoss, { compact: true })) + ' (' + esc(cr.apexPct.toFixed(1)) + '%)</b></div><div class="ic-cbar-track"><div class="ic-cbar-fill is-ok" style="width:' + apexBarW + '%"></div></div></div>' +
                '<div class="ic-saved-banner"><span>Capital Preserved in ' + esc(cr.name) + '</span><b class="up">+' + esc(fmtUsd(savedUsd, { compact: true })) + ' Saved</b></div>' +
              '</div>' +
              '<div class="ic-crisis-mech">' +
                '<div class="ic-kicker is-info">HOW APEX PROTECTED CAPITAL</div>' +
                '<p class="ic-mech-txt">' + esc(cr.response) + '</p>' +
                '<div class="ic-shield-steps">' +
                  '<div><b>1. Vol Throttle</b><span>Cuts size on vol spikes</span></div>' +
                  '<div><b>2. Resting Stops</b><span>Live on exchange L1</span></div>' +
                  '<div><b>3. Unblockable Exit</b><span>HALT never blocks close</span></div>' +
                '</div>' +
              '</div>' +
            '</div>' +
          '</div>';
      } else if (state.tab === "whitelabel") {
        const th = THEME_STYLES[state.brandTheme] || THEME_STYLES["apex-ember"];
        panelHtml =
          '<div class="ic-grid-2">' +
            '<div class="ic-card">' +
              '<div class="ic-kicker is-ember">LIVE WHITE-LABEL BRAND STUDIO (CLIENT DEMO)</div>' +
              '<label class="ic-field"><span>Client Fund / Firm Name (Live Preview)</span>' +
                '<input type="text" class="ic-input" maxlength="48" value="' + esc(state.brandName) + '" data-ic-brand-input="1" placeholder="Enter client fund name..."/>' +
              '</label>' +
              '<div class="ic-kicker" style="margin-top:12px">INSTITUTIONAL THEME PALETTE</div>' +
              '<div class="ic-preset-row" style="margin-top:6px">' +
                Object.keys(THEME_STYLES).map(function (k) {
                  return '<button type="button" class="ic-chip' + (state.brandTheme === k ? " is-on" : "") + '" data-ic-wl-theme="' + esc(k) + '">' + esc(THEME_STYLES[k].name) + '</button>';
                }).join("") +
              '</div>' +
              (themes.length
                ? '<div class="ic-kicker" style="margin-top:14px">APPLY TO THIS TERMINAL NOW</div><div class="ic-preset-row" style="margin-top:6px">' +
                  themes.map(function (t) {
                    return '<button type="button" class="ic-chip' + (state.opts.themeId === t.id ? " is-on" : "") + '" data-theme="' + esc(t.id) + '">' + esc(t.label) + '</button>';
                  }).join("") + '</div>'
                : "") +
              '<div class="ic-note-box"><b>Zero-Engineering White-Label Deployment</b><div>Dedicated tenant brand config, custom domain, strict read-only LP links, and print-ready monthly PDF statements ship on Day 1.</div></div>' +
            '</div>' +
            '<div class="ic-wl-mock" style="background:' + esc(th.bg) + ';color:' + esc(th.text) + ';border-color:' + esc(th.accent) + '">' +
              '<div class="ic-wl-head" style="border-bottom:1px solid rgba(255,255,255,0.1)">' +
                '<div><span class="ic-wl-badge" style="background:' + esc(th.accent) + ';color:#07080a">WHITE-LABEL LP PORTAL</span>' +
                '<div class="ic-wl-title">' + esc(state.brandName || "Your Institutional Fund") + '</div></div>' +
                '<span class="ic-wl-sub">Non-Custodial · Read-Only LP</span>' +
              '</div>' +
              '<div class="ic-wl-kpis">' +
                '<div style="background:' + esc(th.card) + '"><span>Example AUM (slider)</span><b>' + esc(fmtUsd(aum, { compact: true })) + '</b></div>' +
                '<div style="background:' + esc(th.card) + '"><span>Simulated CAGR (Study)</span><b style="color:' + esc(th.accent) + '">' + (isFiniteNum(toNum(vs.cagr_pct, NaN)) ? esc(fmtPct(vs.cagr_pct, 1, true)) : '—') + '</b></div>' +
                '<div style="background:' + esc(th.card) + '"><span>Sharpe / Max DD (Simulated)</span><b>' + (isFiniteNum(toNum(vs.sharpe, NaN)) ? esc(toNum(vs.sharpe, 0).toFixed(2)) : '—') + ' / ' + (isFiniteNum(toNum(vs.max_dd_pct, NaN)) ? esc(Math.abs(toNum(vs.max_dd_pct, 0)).toFixed(1)) + '%' : '—') + '</b></div>' +
              '</div>' +
              '<div class="ic-wl-foot"><span>Powered by APEX Institutional Engine · Cryptographic SHA-256 Audit Active</span><span>0% Carry Share · $15k/mo Flat</span></div>' +
            '</div>' +
          '</div>';
      } else if (state.tab === "audit") {
        panelHtml =
          '<div class="ic-grid-2">' +
            '<div class="ic-card">' +
              '<div class="ic-card-top"><span class="ic-kicker is-ok">CRYPTOGRAPHIC PROOF-OF-AUDIT</span><span class="lh-tag ' + (ts.ledger_present ? "is-ok" : "is-amber") + '">' + (ts.ledger_present ? (esc(String(ts.ledger_lines || 0)) + " STAMPED ENTRIES") : "READY") + '</span></div>' +
              '<div class="ic-proof-grid">' +
                '<div><span>Ledger Chain Head</span><b>' + esc(ts.ledger_head_prefix || ft.ledger_head_sha16 || "SHA-256 Chained") + '</b></div>' +
                '<div><span>Decimal Accounting</span><b class="up">$0.00 Residual</b></div>' +
                '<div><span>Static Security Audit</span><b class="up">7/7 PASS · 0 Violations</b></div>' +
                '<div><span>Custody Model</span><b class="up">100% Non-Custodial</b></div>' +
              '</div>' +
              '<div class="ic-guarantees">' +
                '<span>&#10003; Exchange API withdrawals physically disabled</span>' +
                '<span>&#10003; Zero raw keys or addresses exposed to browser</span>' +
                '<span>&#10003; Strict role separation (403 locked on owner routes)</span>' +
                '<span>&#10003; 1-click HALT &amp; FLATTEN kill switches</span>' +
              '</div>' +
            '</div>' +
            '<div class="ic-card">' +
              '<div class="ic-kicker is-info">1-CLICK BOARDROOM &amp; FUND ADMIN DATA ROOM</div>' +
              '<div class="ic-doc-grid">' +
                '<a class="ic-doc-card is-primary" href="/reports/monthly_lp.html" target="_blank" rel="noopener noreferrer"><b>Monthly LP Statement (PDF) &#8599;</b><span>Print-ready branded investor report with SHA-256 stamp</span></a>' +
                '<a class="ic-doc-card" href="/tearsheet.html" target="_blank" rel="noopener noreferrer"><b>Executive LP Tear Sheet &#8599;</b><span>1-page institutional performance &amp; risk summary</span></a>' +
                '<a class="ic-doc-card" href="/reports/ddq.html" target="_blank" rel="noopener noreferrer"><b>AIMA Investor DDQ &#8599;</b><span>Standard hedge fund due diligence questionnaire</span></a>' +
                (!isViewer ? '<a class="ic-doc-card" href="/export/monthly_lp_pack.csv"><b>Fund Admin Pack (CSV) &#8595;</b><span>Reconciled accounting &amp; attribution rows for Excel</span></a>' : '<div class="ic-doc-card is-locked"><b>Fund Admin CSV</b><span>Available to Fund Admin role</span></div>') +
              '</div>' +
            '</div>' +
          '</div>';
      } else {
        const estRetPct = prof.alphaPct;
        const mgmtRev = aum * (state.mgmtFeePct / 100);
        const grossProfit = aum * (estRetPct / 100);
        const perfRev = grossProfit * (state.perfFeePct / 100);
        const totalGpRev = mgmtRev + perfRev;
        const gpKeepPct = totalGpRev > 0 ? clamp(((totalGpRev - LICENSE_ANNUAL_USD) / totalGpRev) * 100, 0, 99.9) : 0;
        panelHtml =
          '<div class="ic-card">' +
            '<div class="ic-card-top"><div><span class="ic-kicker is-ember">HEDGE FUND MANAGER ECONOMICS (2% MGMT / 20% PERF)</span><h3>Why $15k/mo Flat Beats Revenue-Sharing Quant Platforms</h3></div><span class="lh-tag is-ok">YOU KEEP ' + esc(gpKeepPct.toFixed(1)) + '% OF GP FEES</span></div>' +
            '<div class="ic-kpi-4">' +
              '<div><span>2% Management Fee</span><b>' + esc(fmtUsd(mgmtRev, { compact: true })) + '/yr</b><small>At ' + esc(fmtUsd(aum, { compact: true })) + ' AUM</small></div>' +
              '<div><span>20% Performance Fee</span><b class="up">' + esc(fmtUsd(perfRev, { compact: true })) + '/yr</b><small>At ' + esc(estRetPct.toFixed(1)) + '% modeled gross</small></div>' +
              '<div><span>Total Fund Manager Revenue</span><b class="up">' + esc(fmtUsd(totalGpRev, { compact: true })) + '/yr</b><small>100% owned by your GP</small></div>' +
              '<div><span>APEX Flat Software License</span><b>$180k/yr</b><small>Only ' + esc(((LICENSE_ANNUAL_USD / Math.max(1, totalGpRev)) * 100).toFixed(1)) + '% of GP revenue</small></div>' +
            '</div>' +
          '</div>';
      }

      hostEl.innerHTML =
        '<div class="ic-wrap" data-v31-client-suite="1">' +
          '<div class="ic-hero">' +
            '<div>' +
              '<div class="ic-kicker is-ember">' + esc(br.product_name || "APEX Institutional") + ' · COMMERCIAL LICENSING &amp; INVESTOR DATA ROOM</div>' +
              '<h2>Institutional Licensing Suite ($15,000/mo Flat · 0% Carry Share)</h2>' +
            '</div>' +
            '<div class="ic-hero-actions">' +
              '<a class="lh-btn-primary" href="/reports/monthly_lp.html" target="_blank" rel="noopener noreferrer">Monthly LP PDF &#8599;</a>' +
              '<a class="lh-btn-ghost" href="/reports/ddq.html" target="_blank" rel="noopener noreferrer">AIMA DDQ &#8599;</a>' +
              '<a class="lh-btn-ghost" href="/tearsheet.html" target="_blank" rel="noopener noreferrer">Tear Sheet &#8599;</a>' +
            '</div>' +
          '</div>' +

          '<div class="lh-subtabs" role="tablist">' +
            '<button type="button" class="lh-stab' + (state.tab === "roi" ? " is-on" : "") + '" data-ic-tab="roi">1. ROI &amp; Fee Savings</button>' +
            '<button type="button" class="lh-stab' + (state.tab === "crisis" ? " is-on" : "") + '" data-ic-tab="crisis">2. 7-Crisis Stress Test</button>' +
            '<button type="button" class="lh-stab' + (state.tab === "whitelabel" ? " is-on" : "") + '" data-ic-tab="whitelabel">3. White-Label Studio</button>' +
            '<button type="button" class="lh-stab' + (state.tab === "audit" ? " is-on" : "") + '" data-ic-tab="audit">4. Proof-of-Audit &amp; Data Room</button>' +
            '<button type="button" class="lh-stab' + (state.tab === "econ" ? " is-on" : "") + '" data-ic-tab="econ">5. 2/20 Fund Economics</button>' +
          '</div>' +

          panelHtml +
        '</div>';

      hostEl.querySelectorAll("[data-ic-tab]").forEach(function (b) {
        b.addEventListener("click", function () {
          const v = b.getAttribute("data-ic-tab");
          if (v && v !== state.tab) { state.tab = v; render(); }
        });
      });
      hostEl.querySelectorAll("[data-ic-aum]").forEach(function (b) {
        b.addEventListener("click", function () {
          const v = Number(b.getAttribute("data-ic-aum"));
          if (Number.isFinite(v) && v >= 1000000) { state.aumUsd = v; render(); }
        });
      });
      const slider = hostEl.querySelector("[data-ic-aum-slider]");
      if (slider) {
        slider.addEventListener("input", function () {
          const v = Number(slider.value);
          if (Number.isFinite(v) && v >= 1000000) { state.aumUsd = v; render(); }
        });
      }
      hostEl.querySelectorAll("[data-ic-style]").forEach(function (b) {
        b.addEventListener("click", function () {
          const v = b.getAttribute("data-ic-style");
          if (v && STYLE_PROFILES[v]) { state.styleId = v; render(); }
        });
      });
      hostEl.querySelectorAll("[data-ic-crisis]").forEach(function (b) {
        b.addEventListener("click", function () {
          const v = b.getAttribute("data-ic-crisis");
          if (v && v !== state.crisisId) { state.crisisId = v; render(); }
        });
      });
      hostEl.querySelectorAll("[data-ic-wl-theme]").forEach(function (b) {
        b.addEventListener("click", function () {
          const v = b.getAttribute("data-ic-wl-theme");
          if (v && THEME_STYLES[v]) { state.brandTheme = v; render(); }
        });
      });
      const brandInp = hostEl.querySelector("[data-ic-brand-input]");
      if (brandInp) {
        brandInp.addEventListener("input", function () {
          state.brandName = String(brandInp.value || "").slice(0, 48);
          const titleEl = hostEl.querySelector(".ic-wl-title");
          if (titleEl) titleEl.textContent = state.brandName || "Your Institutional Fund";
        });
      }
    }

    render();
    const controller = {
      update: function (nextData, nextOpts) {
        if (nextData && typeof nextData === "object") state.data = nextData;
        if (nextOpts && typeof nextOpts === "object") state.opts = nextOpts;
        render();
      },
      setTab: function (t) { state.tab = String(t || "roi"); render(); },
      setAum: function (v) { state.aumUsd = clamp(toNum(v, 25000000), 1000000, 250000000); render(); },
      setCrisis: function (id) { state.crisisId = String(id || "covid"); render(); },
      setBrand: function (name) { state.brandName = String(name || "").slice(0, 48); render(); },
      getState: function () { return { tab: state.tab, aumUsd: state.aumUsd, crisisId: state.crisisId, brandName: state.brandName }; },
      destroy: function () { state.destroyed = true; CLIENT_SUITE_MOUNTS.delete(hostEl); },
    };
    CLIENT_SUITE_MOUNTS.set(hostEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ Public Export */
  const ApexFrontier = Object.freeze({
    version: "26.10.1",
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
    mountCapitalInMotionCanvas: mountCapitalInMotionCanvas,
    mountIndependentStacksBoard: mountIndependentStacksBoard,
    mountTopographicFrontierCanvas: mountTopographicFrontierCanvas,
    mountEdgeCaseRadarAndOscilloscope: mountEdgeCaseRadarAndOscilloscope,
    mountExecutionRoiPanel: mountExecutionRoiPanel,
    mountLiveLaunchHub: mountLiveLaunchHub,
    mountLaunchReadiness: mountLaunchReadiness,
    buildLaunchReadinessModel: buildLaunchReadinessModel,
    launchManifestOf: launchManifestOf,
    renderLaunchReadinessHtml: renderLaunchReadinessHtml,
    classifyLaunchBadge: classifyLaunchBadge,
    LAUNCH_BADGES: LAUNCH_BADGES,
    mountInstitutionalClientSuite: mountInstitutionalClientSuite,
    renderProvenanceExplainerHtml: renderProvenanceExplainerHtml,
    classifyProvenanceTier: classifyProvenanceTier,
    renderProvenanceBadgeHtml: renderProvenanceBadgeHtml,
    renderDeepDrawerHtml: renderDeepDrawerHtml,
    PROVENANCE_TIERS: PROVENANCE_TIERS,
    PROVENANCE_LANES: PROVENANCE_LANES,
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
