/* APEX Terminal Frontier UI #4 — War-Room Visualizations (window.ApexWarRoom).
   Includes:
     1. renderPnlWaterfall(canvas, waterfall, opts)         — HiDPI Canvas 8-Component PnL Attribution Bridge
     2. renderLiquidationMagnetBar(canvas, clusters, opts)  — HiDPI Canvas Liquidation-Cluster Magnet Ladder
     3. renderAiCouncilRoom(council, opts)                  — Escaped HTML Multi-Model AI Council War-Room
     4. renderGoLiveMissionControl(report, opts)            — Escaped HTML Go-Live 10-Gate Mission Control
     5. renderProfitWaterfallGasWatchdogHtml(payload, opts) — Escaped HTML Unified Profit Waterfall & Gas Watchdog
     6. renderStage1FleetCommand(fleet, opts)               — Escaped HTML Stage 1 Zero-Collateral Live Fleet & Liquidation Command
     7. renderLiveStackStatus(sources, opts)                — Escaped HTML Wave 60 live stack status (read-only, /api/live/* feeds, fail closed)

   Strict invariants:
     - Zero external dependencies, zero remote URLs, zero network calls.
     - 100% CSP 'self' compliant: zero inline script tags, zero inline event handlers, zero eval/Function.
     - Theme-reactive across all 4 APEX white-label presets (obsidian-acid, bloomberg-amber,
       institutional-slate, midnight-cyan) with safe hex fallbacks.
     - Works identically in modern browsers and headless Node VM. */
(function (root) {
  "use strict";

  const ADVISORY_LOCK_TEXT = "Advisory-Only · Zero Order Authority";
  const OWNER_SIGNOFF_SEAL_TEXT = "OWNER SIGN-OFF LOCK ACTIVE";
  const HEX_COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;

  const FONTS = Object.freeze({
    sans: '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    num: '"Archivo", "Bahnschrift", "DIN Alternate", "Inter", system-ui, sans-serif',
    mono: '"JetBrains Mono", "Cascadia Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
  });

  /* Exact 4 white-label presets matching apex/app/licensing.py and wow_skin.css. */
  const THEME_PRESETS = Object.freeze({
    "obsidian-acid": Object.freeze({
      id: "obsidian-acid",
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
      acid2: "#ecffa0",
      accent: "#d6fb3e",
      up: "#d6fb3e",
      down: "#ff8a94",
      warn: "#ffcf70",
      info: "#9cc3ff",
      danger: "#ff4f5e",
      amber: "#ffb224",
      halt: "#c08cff",
      okBg: "#1d2a0c",
      warnBg: "#2a2410",
      badBg: "#2a1013",
      infoBg: "#0f1a2a",
      mutedBg: "#1a1d19",
    }),
    "bloomberg-amber": Object.freeze({
      id: "bloomberg-amber",
      bg: "#070708",
      card: "#101114",
      raise: "#16181d",
      hover: "#1c1f26",
      line: "#282b33",
      line2: "#1c1e24",
      edge: "#353944",
      text: "#f3f0e8",
      text2: "#d6d0c4",
      soft: "#aea79a",
      muted: "#8f8a80",
      acid: "#ff9f1c",
      acid2: "#ffc46b",
      accent: "#ff9f1c",
      up: "#4ade80",
      down: "#ff6b6b",
      warn: "#ffd166",
      info: "#60a5fa",
      danger: "#ff4757",
      amber: "#ff9f1c",
      halt: "#c084fc",
      okBg: "#10281a",
      warnBg: "#2e220c",
      badBg: "#2f1116",
      infoBg: "#102038",
      mutedBg: "#1b1d22",
    }),
    "institutional-slate": Object.freeze({
      id: "institutional-slate",
      bg: "#0b1017",
      card: "#121923",
      raise: "#182230",
      hover: "#1e2a3b",
      line: "#263447",
      line2: "#1b2636",
      edge: "#32445c",
      text: "#edf2f7",
      text2: "#cbd5e1",
      soft: "#9fb0c4",
      muted: "#8496ab",
      acid: "#d4af37",
      acid2: "#ecd078",
      accent: "#d4af37",
      up: "#34d399",
      down: "#f87171",
      warn: "#fbbf24",
      info: "#7dd3fc",
      danger: "#ef4444",
      amber: "#f59e0b",
      halt: "#a78bfa",
      okBg: "#0e2920",
      warnBg: "#2b220d",
      badBg: "#2e1316",
      infoBg: "#0f2336",
      mutedBg: "#1b2430",
    }),
    "midnight-cyan": Object.freeze({
      id: "midnight-cyan",
      bg: "#050912",
      card: "#0b1220",
      raise: "#101a2e",
      hover: "#15233d",
      line: "#1d2e4c",
      line2: "#142038",
      edge: "#263c63",
      text: "#e6f1ff",
      text2: "#c2d7f0",
      soft: "#94b0d1",
      muted: "#7e98b8",
      acid: "#22d3ee",
      acid2: "#67e8f9",
      accent: "#22d3ee",
      up: "#2dd4bf",
      down: "#fb7185",
      warn: "#fcd34d",
      info: "#38bdf8",
      danger: "#f43f5e",
      amber: "#fbbf24",
      halt: "#c084fc",
      okBg: "#0d2926",
      warnBg: "#2b230f",
      badBg: "#2f111a",
      infoBg: "#0d2138",
      mutedBg: "#132036",
    }),
  });

  /* Internal APEX Ember palette (matches locked default wow_skin.css while preserving THEME_PRESETS 4-key contract). */
  const EMBER_PRESET = Object.freeze({
    id: "apex-ember",
    bg: "#07080a",
    card: "#101319",
    raise: "#151923",
    hover: "#1c2230",
    line: "#222938",
    line2: "#181d28",
    edge: "#2c3547",
    text: "#f4f5f7",
    text2: "#d8dee9",
    soft: "#9ca3b0",
    muted: "#7e8796",
    acid: "#ff6a2b",
    acid2: "#ff9b6b",
    accent: "#ff6a2b",
    up: "#34d399",
    down: "#fb7185",
    warn: "#ffc65c",
    info: "#7dd3fc",
    danger: "#ff5c72",
    amber: "#ffb224",
    halt: "#c084fc",
    okBg: "#0d2a20",
    warnBg: "#2e220c",
    badBg: "#2e1017",
    infoBg: "#0e2238",
    mutedBg: "#171c26",
  });

  const CANVAS_CTRLS = new WeakMap();

  /* ------------------------------------------------------------------ 1. Pure Security & Theme Helpers */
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

  function sanitizeHex(val, fallback) {
    if (typeof val === "string" && HEX_COLOR_RE.test(val.trim())) {
      return val.trim();
    }
    return fallback;
  }

  function hexToRgba(hex, alpha) {
    const clean = sanitizeHex(hex, "#d6fb3e").slice(1);
    let r = 214;
    let g = 251;
    let b = 62;
    if (clean.length === 3) {
      r = parseInt(clean[0] + clean[0], 16);
      g = parseInt(clean[1] + clean[1], 16);
      b = parseInt(clean[2] + clean[2], 16);
    } else if (clean.length === 6) {
      r = parseInt(clean.slice(0, 2), 16);
      g = parseInt(clean.slice(2, 4), 16);
      b = parseInt(clean.slice(4, 6), 16);
    }
    const a = Math.max(0, Math.min(1, Number.isFinite(alpha) ? alpha : 1));
    return "rgba(" + r + "," + g + "," + b + "," + a.toFixed(3) + ")";
  }

  function toFinite(val, fallback) {
    if (typeof val === "boolean" || val === null || val === undefined || val === "") {
      return fallback !== undefined ? fallback : NaN;
    }
    const n = Number(val);
    if (!Number.isFinite(n)) return fallback !== undefined ? fallback : NaN;
    return n === 0 ? 0 : n;
  }

  function clamp(val, lo, hi) {
    return Math.max(lo, Math.min(hi, val));
  }

  function fmtUsd(val, signed) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const abs = Math.abs(n);
    const sign = signed ? (n > 0 ? "+" : n < 0 ? "-" : "") : (n < 0 ? "-" : "");
    return sign + "$" + abs.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtUsdCompact(val, signed) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const abs = Math.abs(n);
    const sign = signed ? (n > 0 ? "+" : n < 0 ? "-" : "") : (n < 0 ? "-" : "");
    if (abs >= 1e9) return sign + "$" + (abs / 1e9).toFixed(2) + "B";
    if (abs >= 1e6) return sign + "$" + (abs / 1e6).toFixed(2) + "M";
    if (abs >= 1e4) return sign + "$" + (abs / 1e3).toFixed(1) + "k";
    if (abs >= 1e3) return sign + "$" + abs.toLocaleString("en-US", { minimumFractionDigits: 0, maximumFractionDigits: 0 });
    return sign + "$" + abs.toFixed(2);
  }

  function fmtBp(val, signed) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const sign = signed ? (n > 0 ? "+" : n < 0 ? "-" : "") : (n < 0 ? "-" : "");
    return sign + Math.abs(n).toFixed(1) + " bp";
  }

  function fmtPx(val) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const abs = Math.abs(n);
    const d = abs >= 1000 ? 2 : abs >= 10 ? 3 : 4;
    return "$" + n.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function resolveTheme(el, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const requested = typeof o.theme === "string" ? o.theme.trim().toLowerCase() : "";
    const basePreset = requested === "apex-ember"
      ? EMBER_PRESET
      : (Object.prototype.hasOwnProperty.call(THEME_PRESETS, requested)
          ? THEME_PRESETS[requested]
          : THEME_PRESETS["obsidian-acid"]);
    const t = Object.assign({}, basePreset, {
      fontSans: FONTS.sans,
      fontNum: FONTS.num,
      fontMono: FONTS.mono,
    });

    if (
      !o.theme &&
      el &&
      typeof root.getComputedStyle === "function" &&
      (el.nodeType === 1 || typeof el.getBoundingClientRect === "function")
    ) {
      try {
        const cs = root.getComputedStyle(el);
        if (cs && typeof cs.getPropertyValue === "function") {
          const pick = function (prop, fb) {
            const v = cs.getPropertyValue(prop);
            return v && v.trim() ? sanitizeHex(v.trim(), fb) : fb;
          };
          t.bg = pick("--bg", t.bg);
          t.card = pick("--card", t.card);
          t.raise = pick("--raise", t.raise);
          t.hover = pick("--hover", t.hover);
          t.line = pick("--line", t.line);
          t.line2 = pick("--line2", t.line2);
          t.edge = pick("--edge", t.edge);
          t.text = pick("--text", t.text);
          t.text2 = pick("--text2", t.text2);
          t.soft = pick("--soft", t.soft);
          t.muted = pick("--muted", t.muted);
          t.acid = pick("--acid", t.acid);
          t.acid2 = pick("--acid2", t.acid2);
          t.accent = pick("--accent", t.acid);
          t.up = pick("--up", t.up);
          t.down = pick("--down", t.down);
          t.warn = pick("--warn", t.warn);
          t.info = pick("--info", t.info);
          t.danger = pick("--danger", t.danger);
          t.amber = pick("--amber", t.amber);
          t.halt = pick("--halt", t.halt);
          t.okBg = pick("--ok-bg", t.okBg);
          t.warnBg = pick("--warn-bg", t.warnBg);
          t.badBg = pick("--bad-bg", t.badBg);
          t.infoBg = pick("--info-bg", t.infoBg);
          t.mutedBg = pick("--muted-bg", t.mutedBg);
        }
      } catch (_err) {
        /* Safe fallback in synthetic DOM / headless Node VM */
      }
    }

    if (o.colors && typeof o.colors === "object") {
      const keys = Object.keys(o.colors);
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        if (Object.prototype.hasOwnProperty.call(t, k)) {
          t[k] = sanitizeHex(o.colors[k], t[k]);
        }
      }
    }
    return t;
  }

  /* ------------------------------------------------------------------ 2. Inline SVG Micro-Icons (Zero External URLs) */
  function svgIcon(paths, size) {
    const s = size || 15;
    return (
      '<svg class="wow-ico" viewBox="0 0 24 24" width="' + s + '" height="' + s + '" ' +
      'fill="none" stroke="currentColor" stroke-width="1.8" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      paths +
      "</svg>"
    );
  }

  const ICONS = Object.freeze({
    shield: svgIcon('<path d="M12 2.5 4.5 5.5v6c0 4.9 3.2 8.8 7.5 10 4.3-1.2 7.5-5.1 7.5-10v-6L12 2.5Z"/><path d="m9.2 12.2 1.9 1.9 3.8-4.2"/>', 15),
    lock: svgIcon('<path d="M6 10.5h12a1.5 1.5 0 0 1 1.5 1.5v7.5A1.5 1.5 0 0 1 18 21H6a1.5 1.5 0 0 1-1.5-1.5V12A1.5 1.5 0 0 1 6 10.5Z"/><path d="M8.5 10.5V7.3a3.5 3.5 0 0 1 7 0v3.2"/><path d="M12 14.5v2.5"/>', 14),
    check: svgIcon('<path d="M12 2.5a9.5 9.5 0 1 0 0 19 9.5 9.5 0 0 0 0-19Z"/><path d="m8.3 12.2 2.5 2.5 4.9-5.2"/>', 14),
    warn: svgIcon('<path d="M10.4 3.6 2.6 17.5A1.8 1.8 0 0 0 4.2 20h15.6a1.8 1.8 0 0 0 1.6-2.5L13.6 3.6a1.8 1.8 0 0 0-3.2 0Z"/><path d="M12 9v4.5"/><path d="M12 16.7h.01"/>', 14),
    block: svgIcon('<path d="M12 2.5a9.5 9.5 0 1 0 0 19 9.5 9.5 0 0 0 0-19Z"/><path d="m9 9 6 6"/><path d="m15 9-6 6"/>', 14),
    cpu: svgIcon('<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 1v3"/><path d="M15 1v3"/><path d="M9 20v3"/><path d="M15 20v3"/><path d="M1 9h3"/><path d="M1 15h3"/><path d="M20 9h3"/><path d="M20 15h3"/>', 15),
    layers: svgIcon('<path d="m12 3 9 4.8-9 4.8-9-4.8L12 3Z"/><path d="m3 12.2 9 4.8 9-4.8"/><path d="m3 16.5 9 4.8 9-4.8"/>', 15),
  });

  /* ------------------------------------------------------------------ 3. HiDPI Canvas Primitives */
  function setupCanvas(canvas, opts, defaultW, defaultH) {
    const o = opts && typeof opts === "object" ? opts : {};
    let rectW = 0;
    let rectH = 0;
    if (typeof canvas.getBoundingClientRect === "function") {
      try {
        const r = canvas.getBoundingClientRect();
        if (r) {
          rectW = toFinite(r.width, 0);
          rectH = toFinite(r.height, 0);
        }
      } catch (_e) {
        rectW = 0;
        rectH = 0;
      }
    }
    const parentW = canvas.parentElement ? toFinite(canvas.parentElement.clientWidth, 0) : 0;
    const width = Math.max(
      280,
      Math.round(toFinite(o.width, parentW || rectW || toFinite(canvas.clientWidth, 0) || toFinite(canvas.width, 0) || defaultW))
    );
    const height = Math.max(
      200,
      Math.round(toFinite(o.height, rectH || toFinite(canvas.clientHeight, 0) || toFinite(canvas.height, 0) || defaultH))
    );
    const rawDpr = toFinite(
      o.dpr,
      typeof root.devicePixelRatio === "number" ? root.devicePixelRatio : 1
    );
    const dpr = clamp(rawDpr || 1, 1, 3);

    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    if (canvas.style && typeof canvas.style === "object") {
      canvas.style.width = width + "px";
      canvas.style.height = height + "px";
    }

    const ctx = typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
    if (!ctx) return null;
    if (typeof ctx.setTransform === "function") {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    } else if (typeof ctx.scale === "function") {
      ctx.scale(dpr, dpr);
    }
    return { ctx: ctx, width: width, height: height, dpr: dpr };
  }

  function roundedRectPath(ctx, x, y, w, h, radius) {
    const r = Math.max(0, Math.min(radius || 0, Math.abs(w) / 2, Math.abs(h) / 2));
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + w - r, y);
    if (typeof ctx.quadraticCurveTo === "function") {
      ctx.quadraticCurveTo(x + w, y, x + w, y + r);
      ctx.lineTo(x + w, y + h - r);
      ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
      ctx.lineTo(x + r, y + h);
      ctx.quadraticCurveTo(x, y + h, x, y + h - r);
      ctx.lineTo(x, y + r);
      ctx.quadraticCurveTo(x, y, x + r, y);
    } else {
      ctx.lineTo(x + w, y + h);
      ctx.lineTo(x, y + h);
      ctx.lineTo(x, y);
    }
    ctx.closePath();
  }

  function fillRoundedRect(ctx, x, y, w, h, r, fillStyle, strokeStyle, lineWidth) {
    roundedRectPath(ctx, x, y, w, h, r);
    if (fillStyle) {
      ctx.fillStyle = fillStyle;
      ctx.fill();
    }
    if (strokeStyle) {
      ctx.strokeStyle = strokeStyle;
      ctx.lineWidth = lineWidth || 1;
      ctx.stroke();
    }
  }

  function safeDash(ctx, pattern) {
    if (typeof ctx.setLineDash === "function") {
      ctx.setLineDash(pattern);
    }
  }

  function registerController(canvas, ctrl) {
    if (canvas && typeof canvas === "object") {
      const prev = CANVAS_CTRLS.get(canvas);
      if (prev && typeof prev.destroy === "function") {
        prev.destroy();
      }
      CANVAS_CTRLS.set(canvas, ctrl);
    }
  }

  /* ------------------------------------------------------------------ 4. PnL Attribution Waterfall Canvas */
  const DRIVER_META = Object.freeze([
    ["price_alpha", "Price Alpha", "Alpha"],
    ["funding_carry", "Funding Carry", "Funding"],
    ["spread_capture", "Spread Capture", "Spread"],
    ["maker_rebates", "Maker Rebates", "Rebates"],
    ["taker_fees", "Taker Fees", "Taker"],
    ["slippage_impact", "Slippage Impact", "Slippage"],
    ["financing_borrow", "Financing / Borrow", "Borrow"],
  ]);

  function normalizeWaterfall(raw) {
    const d = raw && typeof raw === "object" ? raw : {};
    const hasData = Number.isFinite(toFinite(d.start_equity, NaN));            // nothing reported: the chart keeps its scale, the seal claims nothing
    const isSample = d.source === "sample_institutional_model";               // war_room_data's built-in illustration, not a ledger result
    const startEq = toFinite(d.start_equity, 100000);
    const safeStart = startEq > 0 ? startEq : 100000;

    let running = safeStart;
    let driverSum = 0;
    const steps = [
      {
        key: "start_equity",
        label: "Start Equity",
        shortLabel: "Start",
        kind: "anchor",
        usd: safeStart,
        bp: 0,
        cumBefore: 0,
        cumAfter: safeStart,
      },
    ];

    for (let i = 0; i < DRIVER_META.length; i++) {
      const key = DRIVER_META[i][0];
      const label = DRIVER_META[i][1];
      const shortLabel = DRIVER_META[i][2];
      const val = toFinite(d[key], 0);
      const next = running + val;
      driverSum += val;
      steps.push({
        key: key,
        label: label,
        shortLabel: shortLabel,
        kind: val >= 0 ? "positive" : "negative",
        usd: val,
        bp: (val / safeStart) * 10000,
        cumBefore: running,
        cumAfter: next,
      });
      running = next;
    }

    const impliedEnd = safeStart + driverSum;
    const endEq = Number.isFinite(toFinite(d.end_equity, NaN)) ? toFinite(d.end_equity, impliedEnd) : impliedEnd;
    const rawResidual = Number.isFinite(toFinite(d.residual_usd, NaN))
      ? toFinite(d.residual_usd, endEq - impliedEnd)
      : (endEq - impliedEnd);
    const residual = Math.abs(rawResidual) < 1e-6 ? 0 : rawResidual;
    const reconciled = hasData && !isSample && Math.abs(residual) < 1e-6 && Math.abs(endEq - impliedEnd) < 1e-4;
    const netPnl = endEq - safeStart;
    const netBp = (netPnl / safeStart) * 10000;

    steps.push({
      key: "end_equity",
      label: "End Equity",
      shortLabel: "End",
      kind: "total",
      usd: endEq,
      bp: netBp,
      cumBefore: 0,
      cumAfter: endEq,
    });

    const badge = !hasData
      ? "Attribution not reported"
      : isSample
        ? "Sample model · not a result"
        : reconciled
          ? "0.00 Residual Verified"
          : ("Residual " + fmtUsd(residual, true));

    return {
      startEquity: safeStart,
      endEquity: endEq,
      netPnl: netPnl,
      netBp: netBp,
      residualUsd: residual,
      reconciled: reconciled,
      hasData: hasData,
      isSample: isSample,
      reconciliationBadge: badge,
      periodLabel: String(d.period_label || "PnL Attribution Bridge"),
      plainEnglish: String(d.plain_english || ""),
      steps: steps,
    };
  }

  function renderPnlWaterfall(canvas, waterfall, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(canvas, o);
    let model = normalizeWaterfall(waterfall);
    const setup = canvas ? setupCanvas(canvas, o, 800, 360) : null;

    let hoverIndex = typeof o.hoverIndex === "number" ? o.hoverIndex : -1;
    let barRects = [];

    function draw() {
      if (!setup) return;
      const ctx = setup.ctx;
      const W = setup.width;
      const H = setup.height;

      ctx.save();
      ctx.clearRect(0, 0, W, H);

      /* Background canvas with subtle institutional mesh gradient */
      const bgGrad = ctx.createLinearGradient(0, 0, 0, H);
      bgGrad.addColorStop(0, T.card);
      bgGrad.addColorStop(1, T.bg);
      ctx.fillStyle = bgGrad;
      ctx.fillRect(0, 0, W, H);

      /* Header strip */
      const padL = 74;
      const padR = 24;
      const padT = 62;
      const padB = model.plainEnglish ? 64 : 46;
      const plotW = Math.max(120, W - padL - padR);
      const plotH = Math.max(90, H - padT - padB);

      /* Reconciliation seal badge (top-right) */
      const sealText = model.reconciliationBadge;
      ctx.font = "700 11px " + T.fontMono;
      const sealTw = typeof ctx.measureText === "function" ? ctx.measureText(sealText).width : sealText.length * 7;
      const sealW = Math.min(250, Math.max(150, sealTw + 28));
      const sealH = 26;
      const sealX = W - padR - sealW;
      const sealY = 14;

      ctx.fillStyle = T.text;
      ctx.font = "700 13px " + T.fontNum;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText("PNL ATTRIBUTION WATERFALL", 18, 22);

      ctx.fillStyle = model.netPnl >= 0 ? T.up : T.down;
      ctx.font = "700 11.5px " + T.fontMono;
      const rawSub = fmtUsd(model.netPnl, true) + " (" + fmtBp(model.netBp, true) + ") · " + model.periodLabel;
      const maxSubW = Math.max(120, sealX - 28);
      const estCharW = 6.9;
      const maxSubChars = Math.max(18, Math.floor(maxSubW / estCharW));
      const cleanSub = rawSub.length > maxSubChars ? (rawSub.slice(0, maxSubChars - 1) + "…") : rawSub;
      ctx.fillText(cleanSub, 18, 41);

      fillRoundedRect(
        ctx,
        sealX,
        sealY,
        sealW,
        sealH,
        13,
        model.reconciled ? T.okBg : T.badBg,
        model.reconciled ? T.up : T.danger,
        1.2
      );
      ctx.fillStyle = model.reconciled ? T.up : T.danger;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText((model.reconciled ? "✓ " : "! ") + sealText, sealX + sealW / 2, sealY + sealH / 2 + 0.5);

      /* Smart equity-bridge vertical scale */
      let minVal = Infinity;
      let maxVal = -Infinity;
      for (let i = 0; i < model.steps.length; i++) {
        const s = model.steps[i];
        if (s.kind === "anchor" || s.kind === "total") {
          minVal = Math.min(minVal, s.cumAfter);
          maxVal = Math.max(maxVal, s.cumAfter);
        } else {
          minVal = Math.min(minVal, s.cumBefore, s.cumAfter);
          maxVal = Math.max(maxVal, s.cumBefore, s.cumAfter);
        }
      }
      if (!Number.isFinite(minVal) || !Number.isFinite(maxVal)) {
        minVal = 0;
        maxVal = 100000;
      }
      let span = maxVal - minVal;
      if (span < 1e-6) span = Math.max(100, Math.abs(maxVal) * 0.05);
      const yMin = o.zeroBaseline === true ? Math.min(0, minVal - span * 0.1) : Math.max(0, minVal - span * 0.28);
      const yMax = maxVal + span * 0.24;
      const ySpan = Math.max(1e-6, yMax - yMin);
      const yOf = function (v) {
        return padT + plotH - ((v - yMin) / ySpan) * plotH;
      };

      /* Horizontal gridlines + Y-axis labels */
      const ticks = 4;
      ctx.font = "500 10.5px " + T.fontMono;
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      for (let t = 0; t <= ticks; t++) {
        const frac = t / ticks;
        const val = yMin + frac * ySpan;
        const py = padT + plotH - frac * plotH;
        ctx.strokeStyle = t === 0 ? T.edge : T.line;
        ctx.lineWidth = 1;
        safeDash(ctx, t === 0 ? [] : [2, 4]);
        ctx.beginPath();
        ctx.moveTo(padL, py);
        ctx.lineTo(padL + plotW, py);
        ctx.stroke();
        safeDash(ctx, []);
        ctx.fillStyle = T.muted;
        ctx.fillText(fmtUsdCompact(val, false), padL - 8, py);
      }

      /* Compute column geometry */
      const n = model.steps.length;
      const slotW = plotW / n;
      const barW = clamp(slotW * 0.58, 18, 56);
      barRects = [];

      for (let i = 0; i < n; i++) {
        const s = model.steps[i];
        const cx = padL + slotW * i + slotW / 2;
        const bx = cx - barW / 2;
        let topVal;
        let botVal;
        if (s.kind === "anchor" || s.kind === "total") {
          topVal = s.cumAfter;
          botVal = yMin;
        } else {
          topVal = Math.max(s.cumBefore, s.cumAfter);
          botVal = Math.min(s.cumBefore, s.cumAfter);
        }
        const yTop = yOf(topVal);
        const yBot = yOf(botVal);
        const bh = Math.max(4, Math.abs(yBot - yTop));
        const by = Math.min(yTop, yBot);
        barRects.push({
          index: i,
          key: s.key,
          label: s.label,
          shortLabel: s.shortLabel,
          kind: s.kind,
          usd: s.usd,
          bp: s.bp,
          cumBefore: s.cumBefore,
          cumAfter: s.cumAfter,
          x: bx,
          y: by,
          w: barW,
          h: bh,
          cx: cx,
          yEnd: yOf(s.cumAfter),
        });
      }

      /* Dashed connector rails between consecutive bridge levels */
      ctx.strokeStyle = T.soft;
      ctx.lineWidth = 1.1;
      safeDash(ctx, [4, 3]);
      for (let i = 0; i < barRects.length - 1; i++) {
        const a = barRects[i];
        const b = barRects[i + 1];
        const railY = a.yEnd;
        ctx.beginPath();
        ctx.moveTo(a.x + a.w, railY);
        ctx.lineTo(b.x, railY);
        ctx.stroke();
      }
      safeDash(ctx, []);

      /* Paint bars with institutional glow & crisp labels */
      for (let i = 0; i < barRects.length; i++) {
        const b = barRects[i];
        const isHovered = i === hoverIndex;
        let baseColor = T.info;
        if (b.kind === "positive") baseColor = T.up;
        else if (b.kind === "negative") baseColor = T.danger;
        else if (b.kind === "total") baseColor = T.accent;

        ctx.save();
        if (b.kind === "total" || b.kind === "anchor" || isHovered) {
          ctx.shadowColor = hexToRgba(baseColor, isHovered ? 0.55 : 0.34);
          ctx.shadowBlur = isHovered ? 16 : 12;
        }
        const grad = ctx.createLinearGradient(b.x, b.y, b.x, b.y + b.h);
        grad.addColorStop(0, hexToRgba(baseColor, b.kind === "anchor" ? 0.82 : 0.94));
        grad.addColorStop(1, hexToRgba(baseColor, b.kind === "anchor" || b.kind === "total" ? 0.26 : 0.52));
        fillRoundedRect(
          ctx,
          b.x,
          b.y,
          b.w,
          b.h,
          5,
          grad,
          isHovered ? T.text : baseColor,
          isHovered ? 1.8 : 1.1
        );
        ctx.restore();

        /* Axis-break double chevron for zoomed anchor equity bars */
        if ((b.kind === "anchor" || b.kind === "total") && yMin > 0 && b.h > 24) {
          const brY = b.y + b.h - 10;
          ctx.strokeStyle = T.bg;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.moveTo(b.x + 3, brY + 2);
          ctx.lineTo(b.x + b.w - 3, brY - 2);
          ctx.stroke();
        }

        /* Value ($ + bp) callout labels (compact integer rounding on narrow slots so labels never kiss) */
        const tightSlot = slotW < 58;
        const fmtBarUsd = function (v, signed) {
          if (tightSlot && Math.abs(v) < 1000) {
            const sign = signed ? (v > 0 ? "+" : v < 0 ? "-" : "") : (v < 0 ? "-" : "");
            return sign + "$" + Math.round(Math.abs(v));
          }
          return fmtUsdCompact(v, signed);
        };
        const usdTxt = (b.kind === "anchor" || b.kind === "total")
          ? fmtBarUsd(b.usd, false)
          : fmtBarUsd(b.usd, true);
        const bpTxt = b.kind === "anchor" ? "BASE" : (tightSlot ? (b.bp >= 0 ? "+" : "") + Math.round(b.bp) + "bp" : fmtBp(b.bp, true));
        const labelAbove = b.kind !== "negative";
        const yPrimary = labelAbove
          ? Math.max(padT + 8, b.y - 18)
          : Math.min(padT + plotH - 18, b.y + b.h + 11);
        const ySecondary = labelAbove ? yPrimary + 11 : yPrimary + 11;

        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "700 10.5px " + T.fontMono;
        ctx.fillStyle = b.kind === "negative" ? T.down : (b.kind === "total" ? T.accent : T.text);
        ctx.fillText(usdTxt, b.cx, yPrimary);

        ctx.font = "500 9.5px " + T.fontMono;
        ctx.fillStyle = T.muted;
        ctx.fillText(bpTxt, b.cx, ySecondary);

        /* X-axis category label */
        ctx.font = (isHovered ? "700" : "600") + " 10.5px " + T.fontSans;
        ctx.fillStyle = isHovered ? T.text : T.soft;
        ctx.fillText(b.shortLabel, b.cx, padT + plotH + 17);
      }

      /* Footer plain-English summary */
      if (model.plainEnglish) {
        ctx.font = "500 11px " + T.fontSans;
        ctx.fillStyle = T.muted;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        const maxChars = Math.max(40, Math.floor((W - 36) / 6.3));
        const txt = model.plainEnglish.length > maxChars
          ? model.plainEnglish.slice(0, maxChars - 1) + "…"
          : model.plainEnglish;
        ctx.fillText(txt, 18, H - 18);
      }

      /* Interactive hover readout card */
      if (hoverIndex >= 0 && hoverIndex < barRects.length) {
        const hb = barRects[hoverIndex];
        const cardW = 216;
        const cardH = 74;
        const cardX = clamp(hb.cx - cardW / 2, padL, W - padR - cardW);
        const cardY = clamp(hb.y - cardH - 12, padT, padT + plotH - cardH);
        fillRoundedRect(ctx, cardX, cardY, cardW, cardH, 9, hexToRgba(T.raise, 0.96), T.accent, 1.2);
        ctx.textAlign = "left";
        ctx.textBaseline = "top";
        ctx.font = "700 11.5px " + T.fontSans;
        ctx.fillStyle = T.text;
        ctx.fillText(hb.label, cardX + 10, cardY + 9);

        ctx.font = "700 12px " + T.fontMono;
        ctx.fillStyle = hb.kind === "negative" ? T.down : T.up;
        ctx.fillText(
          (hb.kind === "anchor" || hb.kind === "total" ? fmtUsd(hb.usd, false) : fmtUsd(hb.usd, true)) +
          "  (" + fmtBp(hb.bp, true) + ")",
          cardX + 10,
          cardY + 28
        );

        ctx.font = "500 10.5px " + T.fontMono;
        ctx.fillStyle = T.soft;
        const eqLine = hb.kind === "anchor" || hb.kind === "total"
          ? ("Equity: " + fmtUsd(hb.cumAfter, false))
          : (fmtUsdCompact(hb.cumBefore, false) + " -> " + fmtUsdCompact(hb.cumAfter, false));
        ctx.fillText(eqLine, cardX + 10, cardY + 49);
      }

      ctx.restore();
    }

    function hitTest(x, y) {
      for (let i = 0; i < barRects.length; i++) {
        const b = barRects[i];
        if (x >= b.x - 6 && x <= b.x + b.w + 6 && y >= b.y - 24 && y <= b.y + b.h + 24) {
          return i;
        }
      }
      return -1;
    }

    function setHoverIndex(idx) {
      const next = (typeof idx === "number" && idx >= 0 && idx < barRects.length) ? idx : -1;
      if (next !== hoverIndex) {
        hoverIndex = next;
        draw();
      }
      return hoverIndex;
    }

    function onPointerMove(ev) {
      if (!canvas || !ev) return;
      let rect = { left: 0, top: 0 };
      if (typeof canvas.getBoundingClientRect === "function") {
        try {
          rect = canvas.getBoundingClientRect() || rect;
        } catch (_e) {
          /* ignore */
        }
      }
      const x = toFinite(ev.offsetX, toFinite(ev.clientX, 0) - toFinite(rect.left, 0));
      const y = toFinite(ev.offsetY, toFinite(ev.clientY, 0) - toFinite(rect.top, 0));
      const hit = hitTest(x, y);
      setHoverIndex(hit);
      const hoverCb = o.hoverCallback || o.onHover;
      if (typeof hoverCb === "function") {
        hoverCb(hit >= 0 ? barRects[hit] : null, hit);
      }
    }

    function onPointerLeave() {
      setHoverIndex(-1);
      const hoverCb = o.hoverCallback || o.onHover;
      if (typeof hoverCb === "function") hoverCb(null, -1);
    }

    if (canvas && typeof canvas.addEventListener === "function") {
      canvas.addEventListener("mousemove", onPointerMove);
      canvas.addEventListener("mouseleave", onPointerLeave);
    }

    draw();

    const ctrl = {
      get model() { return model; },
      get bars() { return barRects.slice(); },
      get hoverIndex() { return hoverIndex; },
      get reconciliationBadge() { return model.reconciliationBadge; },
      hitTest: hitTest,
      setHoverIndex: setHoverIndex,
      update: function (nextWaterfall) {
        if (nextWaterfall && typeof nextWaterfall === "object") {
          model = normalizeWaterfall(nextWaterfall);
        }
        draw();
      },
      redraw: draw,
      destroy: function () {
        if (canvas && typeof canvas.removeEventListener === "function") {
          canvas.removeEventListener("mousemove", onPointerMove);
          canvas.removeEventListener("mouseleave", onPointerLeave);
        }
      },
    };
    registerController(canvas, ctrl);
    return ctrl;
  }

  /* ------------------------------------------------------------------ 5. Liquidation-Cluster Magnet Ladder Canvas */
  function normalizeClusters(raw) {
    const d = raw && typeof raw === "object" ? raw : {};
    const markRaw = toFinite(d.mark_price, 94250);
    const mark = markRaw > 0 ? markRaw : 94250;

    function parseList(list, side) {
      const out = [];
      if (!Array.isArray(list)) return out;
      for (let i = 0; i < list.length; i++) {
        const it = list[i];
        if (!it || typeof it !== "object") continue;
        const px = toFinite(it.price, NaN);
        const usd = toFinite(it.notional_usd !== undefined ? it.notional_usd : it.usd, NaN);
        if (!Number.isFinite(px) || !Number.isFinite(usd) || usd <= 0) continue;
        if (side === "long" && !(px < mark)) continue;
        if (side === "short" && !(px > mark)) continue;
        const distBp = ((px - mark) / mark) * 10000;
        out.push({
          price: px,
          notionalUsd: usd,
          distanceBp: distBp,
          absDistanceBp: Math.abs(distBp),
          leverageTier: String(it.leverage_tier || "20x"),
          side: side,
          intensity: 0,
        });
      }
      return out;
    }

    const longs = parseList(d.long_clusters, "long").sort(function (a, b) { return b.price - a.price; });
    const shorts = parseList(d.short_clusters, "short").sort(function (a, b) { return a.price - b.price; });
    const combined = longs.concat(shorts);
    let maxUsd = 0;
    let totalLong = 0;
    let totalShort = 0;
    for (let i = 0; i < longs.length; i++) totalLong += longs[i].notionalUsd;
    for (let i = 0; i < shorts.length; i++) totalShort += shorts[i].notionalUsd;
    for (let i = 0; i < combined.length; i++) {
      if (combined[i].notionalUsd > maxUsd) maxUsd = combined[i].notionalUsd;
    }
    for (let i = 0; i < combined.length; i++) {
      combined[i].intensity = maxUsd > 0 ? combined[i].notionalUsd / maxUsd : 0;
    }

    const denom = totalLong + totalShort;
    const imbalanceRatio = Number.isFinite(toFinite(d.imbalance_ratio, NaN))
      ? clamp(toFinite(d.imbalance_ratio, 0), -1, 1)
      : (denom > 0 ? clamp((totalShort - totalLong) / denom, -1, 1) : 0);

    let nearest = null;
    for (let i = 0; i < combined.length; i++) {
      const c = combined[i];
      if (
        !nearest ||
        c.absDistanceBp < nearest.absDistanceBp ||
        (c.absDistanceBp === nearest.absDistanceBp && c.notionalUsd > nearest.notionalUsd)
      ) {
        nearest = c;
      }
    }
    const nearestBp = Number.isFinite(toFinite(d.nearest_magnet_bp, NaN))
      ? toFinite(d.nearest_magnet_bp, 0)
      : (nearest ? nearest.distanceBp : 0);

    return {
      symbol: String(d.symbol || "BTC-PERP"),
      venue: String(d.venue || "Hyperliquid"),
      markPrice: mark,
      longClusters: longs,
      shortClusters: shorts,
      totalLongUsd: totalLong,
      totalShortUsd: totalShort,
      imbalanceRatio: imbalanceRatio,
      nearestMagnet: nearest,
      nearestMagnetBp: nearestBp,
      plainEnglish: String(d.plain_english || ""),
    };
  }

  function renderLiquidationMagnetBar(canvas, clusters, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(canvas, o);
    const orientation = o.orientation === "horizontal" ? "horizontal" : "vertical";
    let model = normalizeClusters(clusters);
    const setup = canvas ? setupCanvas(canvas, o, 760, orientation === "vertical" ? 380 : 320) : null;

    let hoverIndex = typeof o.hoverIndex === "number" ? o.hoverIndex : -1;
    let barRects = [];

    function draw() {
      if (!setup) return;
      const ctx = setup.ctx;
      const W = setup.width;
      const H = setup.height;

      ctx.save();
      ctx.clearRect(0, 0, W, H);

      const bgGrad = ctx.createLinearGradient(0, 0, 0, H);
      bgGrad.addColorStop(0, T.card);
      bgGrad.addColorStop(1, T.bg);
      ctx.fillStyle = bgGrad;
      ctx.fillRect(0, 0, W, H);

      /* Header */
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.font = "700 13px " + T.fontNum;
      ctx.fillStyle = T.text;
      ctx.fillText("LIQUIDATION-CLUSTER MAGNET LADDER · " + model.symbol, 18, 22);

      const biasPct = (model.imbalanceRatio * 100).toFixed(1);
      const biasLabel = model.imbalanceRatio > 0.05
        ? ("Short Squeeze Bias +" + biasPct + "%")
        : (model.imbalanceRatio < -0.05 ? ("Long Flush Bias " + biasPct + "%") : ("Balanced " + biasPct + "%"));
      ctx.font = "600 11.5px " + T.fontMono;
      ctx.fillStyle = model.imbalanceRatio >= 0 ? T.danger : T.up;
      ctx.fillText(model.venue + " · " + biasLabel, 18, 41);

      /* Nearest sweep-magnet pill top-right */
      const magTxt = "MAGNET " + fmtBp(model.nearestMagnetBp, true);
      ctx.font = "700 11px " + T.fontMono;
      const magW = Math.max(138, (typeof ctx.measureText === "function" ? ctx.measureText(magTxt).width : magTxt.length * 7) + 26);
      const magX = W - 20 - magW;
      const magColor = model.nearestMagnetBp >= 0 ? T.danger : T.up;
      fillRoundedRect(ctx, magX, 14, magW, 26, 13, model.nearestMagnetBp >= 0 ? T.badBg : T.okBg, magColor, 1.2);
      ctx.fillStyle = magColor;
      ctx.textAlign = "center";
      ctx.fillText(magTxt, magX + magW / 2, 27.5);

      barRects = [];

      if (orientation === "vertical") {
        /* Vertical institutional price ladder: Shorts stacked above Mark, Longs stacked below Mark */
        const markLabel = "MARK " + fmtPx(model.markPrice);
        ctx.font = "700 10px " + T.fontMono;
        const markW = typeof ctx.measureText === "function" ? ctx.measureText(markLabel).width : markLabel.length * 6.5;
        const padL = Math.max(114, Math.ceil(markW + 30));
        const padR = 116;
        const padT = 62;
        const padB = 56;
        const plotW = Math.max(120, W - padL - padR);
        const plotH = Math.max(120, H - padT - padB);
        const markY = padT + plotH / 2;
        const halfH = plotH / 2 - 20;

        /* Zone labels */
        ctx.font = "700 10px " + T.fontMono;
        ctx.textAlign = "left";
        ctx.fillStyle = T.down;
        ctx.fillText("▲ SHORT LIQ WALLS (ABOVE MARK)", padL, padT - 4);
        ctx.fillStyle = T.up;
        ctx.fillText("▼ LONG LIQ WALLS (BELOW MARK)", padL, padT + plotH + 10);

        /* Short clusters above mark (farthest at top, nearest just above mark) */
        const shortsTopDown = model.shortClusters.slice().reverse();
        const sCount = Math.max(1, shortsTopDown.length);
        const sStep = halfH / sCount;
        const sBarH = clamp(sStep * 0.62, 10, 22);

        for (let i = 0; i < shortsTopDown.length; i++) {
          const c = shortsTopDown[i];
          const cy = padT + 10 + sStep * (i + 0.5);
          const bw = Math.max(16, c.intensity * plotW);
          const bx = padL;
          const by = cy - sBarH / 2;
          const isNearest = model.nearestMagnet && c.price === model.nearestMagnet.price && c.side === model.nearestMagnet.side;
          const idx = barRects.length;
          const isHovered = idx === hoverIndex;

          const grad = ctx.createLinearGradient(bx, by, bx + bw, by);
          grad.addColorStop(0, hexToRgba(T.danger, 0.25));
          grad.addColorStop(1, hexToRgba(T.danger, 0.92));
          fillRoundedRect(ctx, bx, by, bw, sBarH, 4, grad, (isHovered || isNearest) ? T.warn : T.danger, (isHovered || isNearest) ? 1.6 : 1);

          ctx.textAlign = "right";
          ctx.textBaseline = "middle";
          ctx.font = "600 10.5px " + T.fontMono;
          ctx.fillStyle = isNearest ? T.warn : T.text2;
          ctx.fillText(fmtPx(c.price), padL - 10, cy);

          ctx.textAlign = "left";
          ctx.font = "600 10px " + T.fontMono;
          ctx.fillStyle = isNearest ? T.warn : T.soft;
          ctx.fillText(
            fmtUsdCompact(c.notionalUsd, false) + " · " + c.leverageTier + (isNearest ? " ★" : ""),
            bx + bw + 8,
            cy
          );

          barRects.push({
            index: idx,
            cluster: c,
            x: bx,
            y: by,
            w: bw,
            h: sBarH,
            isNearest: Boolean(isNearest),
          });
        }

        /* Long clusters below mark (nearest just below mark, farthest at bottom) */
        const lCount = Math.max(1, model.longClusters.length);
        const lStep = halfH / lCount;
        const lBarH = clamp(lStep * 0.62, 10, 22);

        for (let i = 0; i < model.longClusters.length; i++) {
          const c = model.longClusters[i];
          const cy = markY + 18 + lStep * (i + 0.5);
          const bw = Math.max(16, c.intensity * plotW);
          const bx = padL;
          const by = cy - lBarH / 2;
          const isNearest = model.nearestMagnet && c.price === model.nearestMagnet.price && c.side === model.nearestMagnet.side;
          const idx = barRects.length;
          const isHovered = idx === hoverIndex;

          const grad = ctx.createLinearGradient(bx, by, bx + bw, by);
          grad.addColorStop(0, hexToRgba(T.up, 0.24));
          grad.addColorStop(1, hexToRgba(T.up, 0.90));
          fillRoundedRect(ctx, bx, by, bw, lBarH, 4, grad, (isHovered || isNearest) ? T.warn : T.up, (isHovered || isNearest) ? 1.6 : 1);

          ctx.textAlign = "right";
          ctx.textBaseline = "middle";
          ctx.font = "600 10.5px " + T.fontMono;
          ctx.fillStyle = isNearest ? T.warn : T.text2;
          ctx.fillText(fmtPx(c.price), padL - 10, cy);

          ctx.textAlign = "left";
          ctx.font = "600 10px " + T.fontMono;
          ctx.fillStyle = isNearest ? T.warn : T.soft;
          ctx.fillText(
            fmtUsdCompact(c.notionalUsd, false) + " · " + c.leverageTier + (isNearest ? " ★" : ""),
            bx + bw + 8,
            cy
          );

          barRects.push({
            index: idx,
            cluster: c,
            x: bx,
            y: by,
            w: bw,
            h: lBarH,
            isNearest: Boolean(isNearest),
          });
        }

        /* Glowing Current Mark Beacon spanning ladder */
        ctx.save();
        ctx.shadowColor = hexToRgba(T.accent, 0.65);
        ctx.shadowBlur = 14;
        ctx.strokeStyle = T.accent;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(padL - 8, markY);
        ctx.lineTo(padL + plotW + 14, markY);
        ctx.stroke();

        ctx.fillStyle = T.accent;
        ctx.beginPath();
        ctx.arc(padL, markY, 5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();

        fillRoundedRect(ctx, 10, markY - 12, padL - 18, 24, 6, T.raise, T.accent, 1.2);
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "700 10px " + T.fontMono;
        ctx.fillStyle = T.accent;
        ctx.fillText(markLabel, 10 + (padL - 18) / 2, markY + 0.5);
      } else {
        /* Horizontal Magnet Bar: Long clusters left of center Mark, Short clusters right of center Mark */
        const padL = 24;
        const padR = 24;
        const padT = 66;
        const padB = 62;
        const plotW = Math.max(180, W - padL - padR);
        const plotH = Math.max(100, H - padT - padB);
        const markX = padL + plotW / 2;
        const halfW = plotW / 2 - 14;
        const baseLineY = padT + plotH;

        /* Long clusters (farthest left -> nearest to mark) */
        const longsLeftToRight = model.longClusters.slice().reverse();
        const lSlot = halfW / Math.max(1, longsLeftToRight.length);
        const lBarW = clamp(lSlot * 0.64, 14, 42);
        for (let i = 0; i < longsLeftToRight.length; i++) {
          const c = longsLeftToRight[i];
          const cx = padL + lSlot * (i + 0.5);
          const bh = Math.max(12, c.intensity * (plotH - 22));
          const bx = cx - lBarW / 2;
          const by = baseLineY - bh;
          const isNearest = model.nearestMagnet && c.price === model.nearestMagnet.price && c.side === model.nearestMagnet.side;
          const idx = barRects.length;
          const isHovered = idx === hoverIndex;

          const grad = ctx.createLinearGradient(bx, by, bx, baseLineY);
          grad.addColorStop(0, hexToRgba(T.up, 0.92));
          grad.addColorStop(1, hexToRgba(T.up, 0.25));
          fillRoundedRect(ctx, bx, by, lBarW, bh, 4, grad, (isHovered || isNearest) ? T.warn : T.up, (isHovered || isNearest) ? 1.6 : 1);

          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.font = "600 9.5px " + T.fontMono;
          ctx.fillStyle = isNearest ? T.warn : T.text2;
          ctx.fillText(fmtUsdCompact(c.notionalUsd, false), cx, by - 9);
          ctx.fillStyle = T.muted;
          ctx.fillText(fmtBp(c.distanceBp, true), cx, baseLineY + 13);

          barRects.push({
            index: idx,
            cluster: c,
            x: bx,
            y: by,
            w: lBarW,
            h: bh,
            isNearest: Boolean(isNearest),
          });
        }

        /* Short clusters (nearest to mark -> farthest right) */
        const sSlot = halfW / Math.max(1, model.shortClusters.length);
        const sBarW = clamp(sSlot * 0.64, 14, 42);
        for (let i = 0; i < model.shortClusters.length; i++) {
          const c = model.shortClusters[i];
          const cx = markX + 14 + sSlot * (i + 0.5);
          const bh = Math.max(12, c.intensity * (plotH - 22));
          const bx = cx - sBarW / 2;
          const by = baseLineY - bh;
          const isNearest = model.nearestMagnet && c.price === model.nearestMagnet.price && c.side === model.nearestMagnet.side;
          const idx = barRects.length;
          const isHovered = idx === hoverIndex;

          const grad = ctx.createLinearGradient(bx, by, bx, baseLineY);
          grad.addColorStop(0, hexToRgba(T.danger, 0.94));
          grad.addColorStop(1, hexToRgba(T.danger, 0.26));
          fillRoundedRect(ctx, bx, by, sBarW, bh, 4, grad, (isHovered || isNearest) ? T.warn : T.danger, (isHovered || isNearest) ? 1.6 : 1);

          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.font = "600 9.5px " + T.fontMono;
          ctx.fillStyle = isNearest ? T.warn : T.text2;
          ctx.fillText(fmtUsdCompact(c.notionalUsd, false), cx, by - 9);
          ctx.fillStyle = T.muted;
          ctx.fillText(fmtBp(c.distanceBp, true), cx, baseLineY + 13);

          barRects.push({
            index: idx,
            cluster: c,
            x: bx,
            y: by,
            w: sBarW,
            h: bh,
            isNearest: Boolean(isNearest),
          });
        }

        /* Glowing vertical Mark Beacon */
        ctx.save();
        ctx.shadowColor = hexToRgba(T.accent, 0.65);
        ctx.shadowBlur = 14;
        ctx.strokeStyle = T.accent;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(markX, padT - 4);
        ctx.lineTo(markX, baseLineY);
        ctx.stroke();
        ctx.fillStyle = T.accent;
        ctx.beginPath();
        ctx.arc(markX, padT - 4, 5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();

        fillRoundedRect(ctx, markX - 56, padT - 20, 112, 20, 10, T.raise, T.accent, 1.1);
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "700 9.5px " + T.fontMono;
        ctx.fillStyle = T.accent;
        ctx.fillText("MARK " + fmtPx(model.markPrice), markX, padT - 9.5);
      }

      /* Bottom Dual Imbalance Tug-of-War Bar */
      const gaugeX = 18;
      const gaugeW = W - 36;
      const gaugeY = H - 24;
      const gaugeH = 8;
      const tot = model.totalLongUsd + model.totalShortUsd;
      const longFrac = tot > 0 ? model.totalLongUsd / tot : 0.5;
      fillRoundedRect(ctx, gaugeX, gaugeY, gaugeW, gaugeH, 4, T.line, null, 0);
      fillRoundedRect(ctx, gaugeX, gaugeY, Math.max(4, gaugeW * longFrac), gaugeH, 4, T.up, null, 0);
      fillRoundedRect(
        ctx,
        gaugeX + gaugeW * longFrac,
        gaugeY,
        Math.max(4, gaugeW * (1 - longFrac)),
        gaugeH,
        4,
        T.danger,
        null,
        0
      );

      ctx.font = "600 10px " + T.fontMono;
      ctx.textBaseline = "bottom";
      ctx.textAlign = "left";
      ctx.fillStyle = T.up;
      ctx.fillText("LONG LIQ " + fmtUsdCompact(model.totalLongUsd, false), gaugeX, gaugeY - 3);
      ctx.textAlign = "right";
      ctx.fillStyle = T.down;
      ctx.fillText("SHORT LIQ " + fmtUsdCompact(model.totalShortUsd, false), gaugeX + gaugeW, gaugeY - 3);

      /* Hover tooltip */
      if (hoverIndex >= 0 && hoverIndex < barRects.length) {
        const hb = barRects[hoverIndex];
        const c = hb.cluster;
        const cw = 210;
        const ch = 64;
        const cx = clamp(hb.x + hb.w / 2 - cw / 2, 16, W - cw - 16);
        const cy = clamp(hb.y - ch - 8, 52, H - ch - 36);
        fillRoundedRect(ctx, cx, cy, cw, ch, 8, hexToRgba(T.raise, 0.96), c.side === "short" ? T.danger : T.up, 1.2);
        ctx.textAlign = "left";
        ctx.textBaseline = "top";
        ctx.font = "700 11px " + T.fontMono;
        ctx.fillStyle = T.text;
        ctx.fillText((c.side === "short" ? "SHORT" : "LONG") + " WALL · " + c.leverageTier, cx + 10, cy + 8);
        ctx.fillStyle = c.side === "short" ? T.down : T.up;
        ctx.fillText(fmtPx(c.price) + " (" + fmtBp(c.distanceBp, true) + ")", cx + 10, cy + 26);
        ctx.fillStyle = T.soft;
        ctx.font = "500 10.5px " + T.fontMono;
        ctx.fillText("At risk: " + fmtUsdCompact(c.notionalUsd, false), cx + 10, cy + 44);
      }

      ctx.restore();
    }

    function hitTest(x, y) {
      for (let i = 0; i < barRects.length; i++) {
        const b = barRects[i];
        if (x >= b.x - 4 && x <= b.x + b.w + 4 && y >= b.y - 4 && y <= b.y + b.h + 4) {
          return i;
        }
      }
      return -1;
    }

    function setHoverIndex(idx) {
      const next = (typeof idx === "number" && idx >= 0 && idx < barRects.length) ? idx : -1;
      if (next !== hoverIndex) {
        hoverIndex = next;
        draw();
      }
      return hoverIndex;
    }

    function onPointerMove(ev) {
      if (!canvas || !ev) return;
      let rect = { left: 0, top: 0 };
      if (typeof canvas.getBoundingClientRect === "function") {
        try {
          rect = canvas.getBoundingClientRect() || rect;
        } catch (_e) {
          /* ignore */
        }
      }
      const x = toFinite(ev.offsetX, toFinite(ev.clientX, 0) - toFinite(rect.left, 0));
      const y = toFinite(ev.offsetY, toFinite(ev.clientY, 0) - toFinite(rect.top, 0));
      const hit = hitTest(x, y);
      setHoverIndex(hit);
      const hoverCb = o.hoverCallback || o.onHover;
      if (typeof hoverCb === "function") {
        hoverCb(hit >= 0 ? barRects[hit].cluster : null, hit);
      }
    }

    function onPointerLeave() {
      setHoverIndex(-1);
      const hoverCb = o.hoverCallback || o.onHover;
      if (typeof hoverCb === "function") hoverCb(null, -1);
    }

    if (canvas && typeof canvas.addEventListener === "function") {
      canvas.addEventListener("mousemove", onPointerMove);
      canvas.addEventListener("mouseleave", onPointerLeave);
    }

    draw();

    const ctrl = {
      get model() { return model; },
      orientation: orientation,
      get bars() { return barRects.slice(); },
      get hoverIndex() { return hoverIndex; },
      hitTest: hitTest,
      setHoverIndex: setHoverIndex,
      update: function (nextClusters) {
        if (nextClusters && typeof nextClusters === "object") {
          model = normalizeClusters(nextClusters);
        }
        draw();
      },
      redraw: draw,
      destroy: function () {
        if (canvas && typeof canvas.removeEventListener === "function") {
          canvas.removeEventListener("mousemove", onPointerMove);
          canvas.removeEventListener("mouseleave", onPointerLeave);
        }
      },
    };
    registerController(canvas, ctrl);
    return ctrl;
  }

  /* ------------------------------------------------------------------ 5b. 3-Second Risk Executive Glance Strip
     Answers "Are we safe right now?" in plain English BEFORE the deep crisis matrices, and keeps
     Historical / Simulated stress-test proofs (FTX, Luna, COVID replays) visibly separate from
     Live Active Risk Alerts so a survival proof never reads like a live emergency. Read-only. */
  const SIMULATED_ORIGINS = Object.freeze([
    "offline_sample",
    "ci_deterministic_benchmark",
    "degraded_clean_ci",
    "historical_replay",
    "simulated",
    "stress_fixture",
    "sample_institutional_model",
  ]);
  const STALE_AGE_S = 900;
  const OWNER_SIGNOFF_GATE_ID = "owner_signoff_gate";
  const KILL_SWITCH_GATE_ID = "kill_switch_infrastructure";

  /* Classify one alert/proof row: simulated beats stale beats live (a simulated stress fixture is never "live"). */
  function classifyRiskSignal(item) {
    const it = item && typeof item === "object" ? item : {};
    const origin = typeof it.data_origin === "string" ? it.data_origin.trim().toLowerCase() : "";
    const kind = typeof it.kind === "string" ? it.kind.trim().toLowerCase() : "";
    const simulated =
      it.is_simulated === true ||
      it.simulated === true ||
      it.demo_simulation === true ||
      SIMULATED_ORIGINS.indexOf(origin) >= 0 ||
      kind === "stress_test" ||
      kind === "historical" ||
      kind === "simulated_stress";
    const ageS = toFinite(it.age_s, NaN);
    /* An explicit boolean staleness verdict from the server (per-feed TTL) wins; the 900 s age rule is the fallback. */
    const staleFlag = typeof it.is_stale === "boolean" ? it.is_stale : (typeof it.stale === "boolean" ? it.stale : null);
    const stale = staleFlag !== null ? staleFlag : (Number.isFinite(ageS) && ageS > STALE_AGE_S);
    return {
      state: simulated ? "simulated" : (stale ? "stale" : "live"),
      simulated: simulated,
      stale: stale,
      ageS: Number.isFinite(ageS) ? ageS : null,
    };
  }

  function summarizeGateStatuses(rawGates) {
    const list = Array.isArray(rawGates) ? rawGates : [];
    const out = { total: list.length, pass: 0, warn: 0, block: 0, attentionNonSignoff: 0, killSwitch: "" };
    for (let i = 0; i < list.length; i++) {
      const g = list[i] && typeof list[i] === "object" ? list[i] : {};
      const gid = String(g.id || ("gate_" + (i + 1)));
      let st = String(g.status || "BLOCK").toUpperCase();
      if (st !== "PASS" && st !== "WARN" && st !== "BLOCK") st = "BLOCK";
      if (gid === OWNER_SIGNOFF_GATE_ID && st === "PASS") st = "WARN";   /* sign-off can never auto-PASS */
      if (st === "PASS") out.pass += 1;
      else if (st === "WARN") out.warn += 1;
      else out.block += 1;
      if (gid !== OWNER_SIGNOFF_GATE_ID && st !== "PASS") out.attentionNonSignoff += 1;
      if (gid === KILL_SWITCH_GATE_ID) out.killSwitch = st;
    }
    return out;
  }

  function glanceCell(T, key, label, valueText, tone, subHtml) {
    const col = tone === "bad" ? ("var(--danger," + T.danger + ")")
      : tone === "warn" ? ("var(--warn," + T.warn + ")")
      : tone === "ok" ? ("var(--up," + T.up + ")")
      : tone === "info" ? ("var(--info," + T.info + ")")
      : ("var(--muted," + T.muted + ")");
    return (
      '<div class="wr-glance-cell" data-war-room="glance-cell" data-glance-cell="' + escapeHtml(key) + '" data-glance-tone="' + escapeHtml(tone) + '" ' +
      'style="flex:1 1 200px;min-width:0;padding:10px 12px;border-radius:10px;background:var(--raise,' + T.raise + ');' +
      'border:1px solid var(--line,' + T.line + ');border-left:3px solid ' + col + ';display:flex;flex-direction:column;gap:4px;">' +
        '<span style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' + escapeHtml(label) + '</span>' +
        '<strong class="wow-num" style="font-size:15px;line-height:1.25;color:' + col + ';">' + escapeHtml(valueText) + '</strong>' +
        '<span style="font-size:12px;line-height:1.45;color:var(--soft,' + T.soft + ');">' + subHtml + '</span>' +
      '</div>'
    );
  }

  function renderRiskExecutiveGlanceStrip(model, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(null, o);
    const m = model && typeof model === "object" ? model : {};
    const goLive = m.goLive && typeof m.goLive === "object" ? m.goLive : null;
    const council = m.aiCouncil && typeof m.aiCouncil === "object" ? m.aiCouncil : null;
    const mn = m.mainnet && typeof m.mainnet === "object" ? m.mainnet : {};

    /* Mainnet / kill-switch state: only claim what was reported. */
    const armedRaw = typeof mn.armed === "boolean" ? mn.armed : (typeof m.mainnetArmed === "boolean" ? m.mainnetArmed : null);
    const isFlatten = mn.flatten === true;
    const isHalt = mn.halt === true;

    const gates = summarizeGateStatuses(goLive ? goLive.gates : null);

    /* AI council vetoes (advisory: a veto blocks launch approval, never an order path). */
    const vetoReported = Boolean(council) && (
      (Array.isArray(council.providers) && council.providers.length > 0) ||
      council.outcome !== undefined || council.veto_count !== undefined || council.veto_triggered !== undefined
    );
    const vetoCount = council ? Math.max(0, Math.round(toFinite(council.veto_count, 0))) : 0;
    const vetoActive = council ? (Boolean(council.veto_triggered) || vetoCount > 0) : false;

    /* Live alerts vs simulated / stale rows are counted separately, never merged. */
    const liveAlertsIn = Array.isArray(m.liveAlerts) ? m.liveAlerts : [];
    let liveCount = 0;
    let staleCount = 0;
    let simAlertCount = 0;
    for (let i = 0; i < liveAlertsIn.length; i++) {
      const cls = classifyRiskSignal(liveAlertsIn[i]);
      if (cls.state === "simulated") simAlertCount += 1;
      else if (cls.state === "stale") staleCount += 1;
      else liveCount += 1;
    }
    const proofsIn = Array.isArray(m.crisisProofs) ? m.crisisProofs : [];
    const proofRows = proofsIn.map(function (p) {
      const it = p && typeof p === "object" ? p : {};
      const nm = String(it.scenario || it.name || it.id || "Scenario").slice(0, 28);
      const survived = it.survived !== false;
      return { name: nm, survived: survived };
    });
    const proofsSurvived = proofRows.filter(function (r) { return r.survived; }).length;
    const simTotal = proofRows.length + simAlertCount;

    /* Cell 1 · Risk posture (live exposure axis; launch-gate axis is explained, never conflated). */
    let postureKey = "UNKNOWN";
    let postureTone = "";
    let postureText = "NOT REPORTED";
    if (isFlatten) { postureKey = "FLATTEN"; postureTone = "bad"; postureText = "FLATTENING POSITIONS"; }
    else if (isHalt) { postureKey = "HALT"; postureTone = "warn"; postureText = "HALTED"; }
    else if (armedRaw === true) {
      postureKey = liveCount > 0 ? "ACTION" : "WATCH";
      postureTone = liveCount > 0 ? "bad" : "warn";
      postureText = liveCount > 0 ? "ACTION NEEDED" : "LIVE ARMED · WATCH";
    } else if (armedRaw === false) { postureKey = "SAFE_LOCK"; postureTone = "ok"; postureText = "SAFE LOCK"; }
    else if (gates.total > 0) { postureKey = "GATES_ONLY"; postureTone = "info"; postureText = "GATES READ · ARM STATE UNKNOWN"; }

    const gateLine = gates.total > 0
      ? gates.pass + " pass · " + gates.warn + " attention · " + gates.block + " blocked launch gate" + (gates.block === 1 ? "" : "s") +
        (gates.block > 0 ? " (a blocked gate means not ready to arm, not an emergency)" : "")
      : "Launch-gate results not reported to this view";
    const postureSub =
      (armedRaw === false && !isHalt && !isFlatten ? "Mainnet is disarmed, so no live orders can be placed. " : "") +
      (armedRaw === true && !isHalt && !isFlatten ? "Live orders are possible; stops and HALT/FLATTEN are enforced. " : "") +
      (isHalt ? "New entries are blocked; exits and HALT/FLATTEN stay open. " : "") +
      (isFlatten ? "Reduce-only close-out in progress. " : "") +
      gateLine + ".";

    /* Cell 2 · Live alerts vs simulated stress proofs. */
    const liveTone = liveCount > 0 ? (armedRaw === true ? "bad" : "warn") : (liveAlertsIn.length || proofsIn.length ? "ok" : "");
    const liveText = liveAlertsIn.length || proofsIn.length
      ? liveCount + " LIVE ALERT" + (liveCount === 1 ? "" : "S")
      : "NO ALERT FEED REPORTED";
    const simLine = simTotal > 0
      ? "Stress proofs: " + (proofRows.length ? proofsSurvived + "/" + proofRows.length + " scenarios survived" : simAlertCount + " simulated row" + (simAlertCount === 1 ? "" : "s")) +
        " (simulated or historical replays such as FTX, Luna and COVID, not happening now)."
      : "No stress-test proofs reported to this view.";
    const staleLine = staleCount > 0 ? " " + staleCount + " stale feed" + (staleCount === 1 ? "" : "s") + " shown separately, not as faults." : "";

    /* Cell 3 · Active vetoes. */
    const vetoText = !vetoReported ? "NOT REPORTED" : (vetoActive ? (vetoCount > 0 ? vetoCount + " VETO" + (vetoCount === 1 ? "" : "ES") : "VETO ACTIVE") : "0 ACTIVE VETOES");
    const vetoTone = !vetoReported ? "" : (vetoActive ? "bad" : "ok");
    const vetoSub = !vetoReported
      ? "Council result not reported to this view."
      : (vetoActive ? "The 3-model AI council blocked launch approval. It is advisory only and has no order authority." : "The 3-model AI council has not blocked anything. It is advisory only and has no order authority.");

    /* Cell 4 · Kill-switch / mainnet arm status. */
    const ksText = isFlatten ? "FLATTEN ACTIVE" : isHalt ? "HALT ACTIVE" : armedRaw === true ? "MAINNET ARMED" : armedRaw === false ? "MAINNET DISARMED" : "ARM STATE NOT REPORTED";
    const ksTone = isFlatten ? "bad" : (isHalt || armedRaw === true) ? "warn" : armedRaw === false ? "ok" : "";
    const ksGate = gates.killSwitch ? " Kill-switch gate: " + gates.killSwitch + "." : "";
    const ksSub = "HALT and FLATTEN are never blocked." + ksGate;

    const chips = proofRows.slice(0, 6).map(function (r) {
      return '<span class="pill ' + (r.survived ? "info" : "warn") + '" data-war-room="stress-proof-chip">' +
        escapeHtml(r.name + " · " + (r.survived ? "SURVIVED" : "LIQUIDATED IN REPLAY") + " · SIMULATED") + '</span>';
    }).join("");
    const chipMore = proofRows.length > 6 ? '<span class="pill" data-war-room="stress-proof-more">+' + (proofRows.length - 6) + ' more</span>' : "";

    return (
      '<div class="wr-glance fos-glance" data-war-room="risk-glance-strip" data-wr-glance-posture="' + escapeHtml(postureKey) + '" ' +
      'data-wr-live-alerts="' + liveCount + '" data-wr-stale-feeds="' + staleCount + '" data-wr-sim-proofs="' + simTotal + '" data-wr-active-vetoes="' + vetoCount + '" ' +
      'role="status" aria-label="3-second risk executive glance" ' +
      'style="display:flex;flex-direction:column;gap:8px;padding:12px;border-radius:12px;background:var(--card,' + T.card + ');border:1px solid var(--edge,' + T.edge + ');">' +
        '<div style="display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 12px;">' +
          '<span style="font-size:11px;font-weight:800;letter-spacing:0.07em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">3-second risk glance · are we safe right now?</span>' +
          '<span class="pill ' + (postureTone || "") + '" data-war-room="glance-posture">' + escapeHtml(postureText) + '</span>' +
        '</div>' +
        '<div style="display:flex;flex-wrap:wrap;gap:8px;">' +
          glanceCell(T, "posture", "Risk posture", postureText, postureTone, escapeHtml(postureSub)) +
          glanceCell(T, "alerts", "Live alerts vs simulated stress", liveText, liveTone, escapeHtml(simLine + staleLine)) +
          glanceCell(T, "vetoes", "Active vetoes", vetoText, vetoTone, escapeHtml(vetoSub)) +
          glanceCell(T, "killswitch", "Kill-switch and mainnet", ksText, ksTone, escapeHtml(ksSub)) +
        '</div>' +
        (chips
          ? '<div data-war-room="stress-proof-row" style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
              '<span style="font-size:11px;font-weight:700;color:var(--muted,' + T.muted + ');">Historical / simulated stress proofs:</span>' +
              chips + chipMore +
            '</div>'
          : "") +
      '</div>'
    );
  }

  /* ------------------------------------------------------------------ 6. Multi-Model AI Council War-Room HTML */
  function renderAiCouncilRoom(council, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(null, o);
    const c = council && typeof council === "object" ? council : {};
    const glanceHtml = o.glance === false
      ? ""
      : renderRiskExecutiveGlanceStrip({
          goLive: o.goLive, aiCouncil: c, mainnet: o.mainnet, mainnetArmed: o.mainnetArmed,
          crisisProofs: o.crisisProofs, liveAlerts: o.liveAlerts,
        }, o);

    const providers = Array.isArray(c.providers) ? c.providers : [];
    const round1 = String(c.round1_status || "COMPLETE").toUpperCase();
    const round2 = String(c.round2_status || "COMPLETE").toUpperCase();
    const vetoTriggered = Boolean(c.veto_triggered) || toFinite(c.veto_count, 0) > 0;
    const vetoCount = Math.max(0, Math.round(toFinite(c.veto_count, 0)));
    const outcome = vetoTriggered ? "VETO_REJECT" : String(c.outcome || "NOT_REPORTED");   // no council record: no verdict claimed
    const consensusPct = clamp(toFinite(c.consensus_score_pct, 0), 0, 100);

    const tallies = c.audit_tallies && typeof c.audit_tallies === "object" ? c.audit_tallies : {};
    const oms = tallies.oms && typeof tallies.oms === "object" ? tallies.oms : null;       // tallies only from the council record
    const term = tallies.terminal && typeof tallies.terminal === "object" ? tallies.terminal : null;
    const tallyPill = function (t, kind, label) {
      if (!t || !Number.isFinite(toFinite(t.closed, NaN)) || !Number.isFinite(toFinite(t.total, NaN))) {
        return '<span class="pill" data-war-room="' + kind + '">' + escapeHtml(label) + ': not reported</span>';
      }
      const cl = Math.max(0, Math.round(toFinite(t.closed, 0))), tot = Math.max(cl, Math.round(toFinite(t.total, 0)));
      return '<span class="pill ' + (cl === tot ? "ok" : "warn") + '" data-war-room="' + kind + '">' + ICONS.check + ' ' + cl + '/' + tot + ' ' + escapeHtml(t.label || label) + '</span>';
    };

    const quorumObj = c.quorum && typeof c.quorum === "object" ? c.quorum : {};
    const qPresent = Math.max(0, Math.round(toFinite(quorumObj.present, providers.length)));
    const qReq = Math.max(1, Math.round(toFinite(quorumObj.required, 3)));

    const vetoBadgeClass = vetoTriggered ? "pill bad" : "pill ok";
    const vetoBadgeLabel = vetoTriggered
      ? ("VETO TRIGGERED (" + vetoCount + ")")
      : "VETO SHIELD ARMED · 0 VETOES";

    const outcomeTone = outcome === "UNANIMOUS_PASS"
      ? "ok"
      : (outcome === "VETO_REJECT" ? "bad" : "warn");

    const providerCardsHtml = providers.map(function (p) {
      const item = p && typeof p === "object" ? p : {};
      const modelName = escapeHtml(item.model || "Unknown Model");
      const providerName = escapeHtml(item.provider || "Provider");
      const roleTitle = escapeHtml(item.role || "Council Member");
      const channel = escapeHtml(item.channel || "official_api");
      const r1 = escapeHtml(String(item.round1_verdict || "approve").toUpperCase());
      const r2Raw = String(item.round2_stance || "agree").toUpperCase();
      const r2 = escapeHtml(r2Raw);
      const r2Cls = r2Raw === "VETO" ? "pill bad" : (r2Raw === "CHALLENGE" ? "pill warn" : "pill ok");
      const hasVeto = Boolean(item.veto_power);
      const focus = escapeHtml(item.focus || "");
      const statusTxt = escapeHtml(String(item.status || "ACTIVE").toUpperCase());

      return (
        '<article class="wow-card wr-council-card" data-war-room="provider-card" ' +
        'style="padding:14px;gap:10px;border:1px solid var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');">' +
          '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;flex-wrap:wrap;">' +
            '<div>' +
              '<div style="font-size:11px;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;">' +
                providerName + ' · ' + statusTxt +
              '</div>' +
              '<h3 style="margin:2px 0 0;font-size:15px;font-weight:700;color:var(--text,' + T.text + ');">' + modelName + '</h3>' +
              '<div style="font-size:12.5px;color:var(--acid,' + T.acid + ');font-weight:600;margin-top:2px;">' + roleTitle + '</div>' +
            '</div>' +
            (hasVeto
              ? '<span class="pill info" data-war-room="veto-authority">' + ICONS.shield + ' VETO POWER</span>'
              : '<span class="pill" data-war-room="coord-badge">' + ICONS.cpu + ' COORDINATOR</span>') +
          '</div>' +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
            '<span class="pill">R1: ' + r1 + '</span>' +
            '<span class="' + r2Cls + '">R2: ' + r2 + '</span>' +
            '<span class="pill" style="font-family:var(--mono,monospace);font-size:11px;">' + channel + '</span>' +
          '</div>' +
          (focus
            ? '<p style="margin:0;font-size:12.5px;line-height:1.45;color:var(--soft,' + T.soft + ');">' + focus + '</p>'
            : "") +
        '</article>'
      );
    }).join("");

    const protocolText = escapeHtml(c.protocol || "Blind Round 1 -> Round 2 Critique -> Deterministic Consensus");
    const plainEnglish = escapeHtml(c.plain_english || "");
    const complianceNote = escapeHtml(c.compliance_note || "Official channels only. Zero OAuth or session-cookie proxying.");

    return (
      '<section class="wow-hero wr-council-room" data-war-room="ai-council" data-advisory-lock="true" ' +
      'aria-label="AI Multi-Model Council War-Room" ' +
      'style="border-color:var(--edge,' + T.edge + ');background-color:var(--card,' + T.card + ');color:var(--text,' + T.text + ');">' +
        glanceHtml +
        '<header class="wow-card-head">' +
          '<div style="display:flex;flex-direction:column;gap:4px;">' +
            '<div class="wow-card-title">' +
              '<span class="wow-beacon-live" aria-hidden="true"></span>' +
              '<span>AI MULTI-MODEL COUNCIL WAR-ROOM</span>' +
            '</div>' +
            '<div style="font-size:12px;color:var(--muted,' + T.muted + ');font-family:var(--mono,monospace);">' +
              protocolText +
            '</div>' +
          '</div>' +
          '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">' +
            renderProvenanceBadgeHtml(c, providers.length ? "PAPER" : "OFFLINE") +
            '<span class="' + vetoBadgeClass + '" data-war-room="veto-shield">' + ICONS.shield + ' ' + escapeHtml(vetoBadgeLabel) + '</span>' +
            '<span class="pill warn" data-war-room="advisory-lock-pill" ' +
            'style="border:1px solid var(--warn,' + T.warn + ');font-weight:700;">' +
              ICONS.lock + ' ' + escapeHtml(ADVISORY_LOCK_TEXT) +
            '</span>' +
          '</div>' +
        '</header>' +

        /* Blind Round 1 -> Round 2 Critique Pipeline + Consensus Score Meter */
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;">' +
          '<div style="padding:12px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');">' +
            '<div style="font-size:11px;font-weight:700;letter-spacing:0.05em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Debate Pipeline</div>' +
            '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:8px;">' +
              '<span class="pill ok">Blind Round 1: ' + escapeHtml(round1) + '</span>' +
              '<span style="color:var(--muted,' + T.muted + ');" aria-hidden="true">-&gt;</span>' +
              '<span class="pill ok">Round 2 Critique: ' + escapeHtml(round2) + '</span>' +
              '<span style="color:var(--muted,' + T.muted + ');" aria-hidden="true">-&gt;</span>' +
              '<span class="pill ' + outcomeTone + '">' + escapeHtml(outcome) + '</span>' +
            '</div>' +
          '</div>' +
          '<div style="padding:12px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');">' +
            '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">' +
              '<span style="font-size:11px;font-weight:700;letter-spacing:0.05em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Consensus Score Meter</span>' +
              '<strong class="wow-num" style="font-size:15px;color:var(--up,' + T.up + ');">' + consensusPct.toFixed(1) + '% (' + qPresent + '/' + qReq + ')</strong>' +
            '</div>' +
            '<div class="bar" role="progressbar" aria-valuenow="' + consensusPct.toFixed(1) + '" aria-valuemin="0" aria-valuemax="100" ' +
            'style="margin-top:8px;height:8px;border-radius:4px;background:var(--line,' + T.line + ');overflow:hidden;">' +
              '<i style="display:block;height:8px;width:' + consensusPct.toFixed(1) + '%;background:' + (vetoTriggered ? ('var(--danger,' + T.danger + ')') : ('var(--up,' + T.up + ')')) + ';"></i>' +
            '</div>' +
          '</div>' +
        '</div>' +

        /* 3-Provider Council Cards */
        '<div class="wow-bento-3" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;">' +
          providerCardsHtml +
        '</div>' +

        /* Cross-Model Audit Resolution Tally */
        '<div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;padding:10px 12px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');">' +
          '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">' +
            tallyPill(oms, "oms-tally", "OMS Findings Closed") +
            tallyPill(term, "terminal-tally", "Terminal Findings Closed") +
          '</div>' +
          '<span style="font-size:11.5px;color:var(--muted,' + T.muted + ');">' + complianceNote + '</span>' +
        '</div>' +

        (plainEnglish
          ? '<p style="margin:0;font-size:12.5px;line-height:1.5;color:var(--soft,' + T.soft + ');">' + plainEnglish + '</p>'
          : "") +
      '</section>'
    );
  }

  /* ------------------------------------------------------------------ 7. Go-Live 10-Gate Mission Control HTML */
  function renderGoLiveMissionControl(report, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(null, o);
    const r = report && typeof report === "object" ? report : {};

    const rawGates = Array.isArray(r.gates) ? r.gates : [];
    let passCount = 0;
    let warnCount = 0;
    let blockCount = 0;

    const normalizedGates = rawGates.map(function (g, idx) {
      const item = g && typeof g === "object" ? g : {};
      const gid = String(item.id || ("gate_" + (idx + 1)));
      let st = String(item.status || "BLOCK").toUpperCase();
      if (st !== "PASS" && st !== "WARN" && st !== "BLOCK") st = "BLOCK";
      /* Fail-closed invariant: Gate 10 owner_signoff_gate can never auto-PASS */
      if (gid === "owner_signoff_gate" && st === "PASS") st = "WARN";
      if (st === "PASS") passCount += 1;
      else if (st === "WARN") warnCount += 1;
      else blockCount += 1;
      return {
        num: idx + 1,
        id: gid,
        category: String(item.category || "Governance"),
        title: String(item.title || gid),
        status: st,
        plainEnglish: String(item.plain_english || ""),
        remediation: String(item.remediation || ""),
        blocking: Boolean(item.blocking) || st === "BLOCK",
      };
    });

    const glanceHtml = o.glance === false
      ? ""
      : renderRiskExecutiveGlanceStrip({
          goLive: r, aiCouncil: o.aiCouncil, mainnet: o.mainnet, mainnetArmed: o.mainnetArmed,
          crisisProofs: o.crisisProofs, liveAlerts: o.liveAlerts,
        }, o);

    const totalGates = normalizedGates.length;
    const computedScore = normalizedGates.length
      ? (100 * (passCount + warnCount * 0.5)) / normalizedGates.length
      : toFinite(r.readiness_score_pct, 0);
    /* Automated readiness score strictly capped at 95.0% while Owner Sign-Off Lock is active */
    const scorePct = clamp(
      Math.min(95.0, Number.isFinite(toFinite(r.readiness_score_pct, NaN)) ? toFinite(r.readiness_score_pct, computedScore) : computedScore),
      0,
      95.0
    );

    const verdictRaw = blockCount > 0
      ? "BLOCKED"
      : String(r.verdict || (warnCount > 1 ? "NEEDS_ATTENTION" : "READY_FOR_OWNER_SIGNOFF"));
    const verdictCls = verdictRaw === "BLOCKED"
      ? "pill bad"
      : (verdictRaw === "READY_FOR_OWNER_SIGNOFF" ? "pill ok" : "pill warn");
    const ringColor = verdictRaw === "BLOCKED"
      ? ("var(--danger," + T.danger + ")")
      : (verdictRaw === "READY_FOR_OWNER_SIGNOFF" ? ("var(--up," + T.up + ")") : ("var(--warn," + T.warn + ")"));

    /* Pure inline SVG circular readiness gauge */
    const radius = 34;
    const circ = 2 * Math.PI * radius;
    const dashOffset = circ * (1 - scorePct / 100);
    const ringSvg =
      '<svg viewBox="0 0 88 88" width="84" height="84" aria-hidden="true" style="flex:none;">' +
        '<circle cx="44" cy="44" r="' + radius + '" fill="none" stroke="var(--line,' + T.line + ')" stroke-width="7"/>' +
        '<circle cx="44" cy="44" r="' + radius + '" fill="none" stroke="' + ringColor + '" stroke-width="7" ' +
          'stroke-linecap="round" stroke-dasharray="' + circ.toFixed(2) + '" stroke-dashoffset="' + dashOffset.toFixed(2) + '" ' +
          'transform="rotate(-90 44 44)"/>' +
        '<text x="44" y="42" text-anchor="middle" dominant-baseline="central" ' +
          'fill="var(--text,' + T.text + ')" font-size="16" font-weight="700" font-family="monospace">' +
          scorePct.toFixed(0) + '%</text>' +
        '<text x="44" y="59" text-anchor="middle" dominant-baseline="central" ' +
          'fill="var(--muted,' + T.muted + ')" font-size="9" font-weight="600" font-family="sans-serif">CAPPED 95%</text>' +
      '</svg>';

    const tilesHtml = normalizedGates.map(function (g) {
      const isPass = g.status === "PASS";
      const isWarn = g.status === "WARN";
      const isSignoff = g.id === "owner_signoff_gate";
      const pillCls = isPass ? "pill ok" : (isWarn ? "pill warn" : "pill bad");
      const borderCol = isSignoff
        ? ("var(--warn," + T.warn + ")")
        : (isPass ? ("var(--line," + T.line + ")") : (isWarn ? ("var(--warn," + T.warn + ")") : ("var(--danger," + T.danger + ")")));
      const iconHtml = isPass ? ICONS.check : (isWarn ? ICONS.warn : ICONS.block);
      const numStr = g.num < 10 ? ("0" + g.num) : String(g.num);

      return (
        '<article class="wow-card wr-gate-tile" data-war-room="gate-tile" data-gate-id="' + escapeHtml(g.id) + '" ' +
        'data-gate-status="' + escapeHtml(g.status) + '" ' +
        'style="padding:13px;gap:8px;border:1px solid ' + borderCol + ';background:var(--raise,' + T.raise + ');">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">' +
            '<span style="font-family:var(--mono,monospace);font-size:11px;color:var(--muted,' + T.muted + ');font-weight:700;">' +
              'GATE ' + numStr + ' · ' + escapeHtml(g.category) +
            '</span>' +
            '<span class="' + pillCls + '">' + iconHtml + ' ' + escapeHtml(g.status) + '</span>' +
          '</div>' +
          '<h3 style="margin:0;font-size:14px;font-weight:700;color:var(--text,' + T.text + ');">' + escapeHtml(g.title) + '</h3>' +
          '<p style="margin:0;font-size:12.5px;line-height:1.45;color:var(--soft,' + T.soft + ');">' + escapeHtml(g.plainEnglish) + '</p>' +
          (g.remediation
            ? '<div style="margin-top:auto;padding:7px 9px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid var(--line,' + T.line + ');font-size:11.5px;color:var(--text2,' + T.text2 + ');display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 6px;line-height:1.45;">' +
                '<span style="color:var(--warn,' + T.warn + ');font-weight:700;">Remediation:</span>' +
                '<code style="font-family:var(--mono,monospace);word-break:break-word;overflow-wrap:anywhere;min-width:0;">' + escapeHtml(g.remediation) + '</code>' +
              '</div>'
            : "") +
        '</article>'
      );
    }).join("");

    const scoreFormula = escapeHtml(
      r.score_formula || "PASS=100%, WARN=50%, BLOCK=0% across all 10 gates; capped at 95.0% pending human owner sign-off"
    );
    const genUtc = escapeHtml(r.generated_at_utc || "offline");

    return (
      '<section class="wow-hero wr-go-live-board" data-war-room="go-live-mission-control" data-owner-signoff-lock="true" ' +
      'aria-label="Go-Live 10-Gate Launch Readiness Board" ' +
      'style="border-color:var(--edge,' + T.edge + ');background-color:var(--card,' + T.card + ');color:var(--text,' + T.text + ');">' +
        glanceHtml +
        '<header style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:14px;">' +
          '<div style="display:flex;align-items:center;gap:14px;min-width:0;flex:1 1 280px;">' +
            ringSvg +
            '<div style="display:flex;flex-direction:column;gap:6px;min-width:0;flex:1 1 auto;">' +
              '<div class="wow-card-title">' +
                ICONS.layers +
                '<span>GO-LIVE 10-GATE MISSION CONTROL</span>' +
              '</div>' +
              '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
                renderProvenanceBadgeHtml(r, normalizedGates.length ? "PAPER" : "OFFLINE") +
                '<span class="' + verdictCls + '" data-war-room="go-live-verdict">' + escapeHtml(verdictRaw) + '</span>' +
                '<span class="pill ok">PASS ' + passCount + '</span>' +
                '<span class="pill warn">WARN ' + warnCount + '</span>' +
                '<span class="pill ' + (blockCount > 0 ? "bad" : "") + '">BLOCK ' + blockCount + '</span>' +
                '<span style="font-size:12px;color:var(--muted,' + T.muted + ');font-family:var(--mono,monospace);">' +
                  scorePct.toFixed(1) + '% / ' + totalGates + ' gates' +
                '</span>' +
              '</div>' +
              '<div class="bar" role="progressbar" aria-valuenow="' + scorePct.toFixed(1) + '" aria-valuemin="0" aria-valuemax="100" ' +
              'style="height:7px;border-radius:4px;background:var(--line,' + T.line + ');overflow:hidden;">' +
                '<i style="display:block;height:7px;width:' + scorePct.toFixed(1) + '%;background:' + ringColor + ';"></i>' +
              '</div>' +
            '</div>' +
          '</div>' +
          '<div data-war-room="owner-signoff-seal" ' +
          'style="display:flex;flex-direction:column;gap:4px;padding:10px 14px;border-radius:10px;' +
          'background:var(--warn-bg,' + T.warnBg + ');border:1px solid var(--warn,' + T.warn + ');max-width:300px;">' +
            '<div style="display:flex;align-items:center;gap:6px;font-size:12px;font-weight:800;letter-spacing:0.05em;color:var(--warn,' + T.warn + ');">' +
              ICONS.lock + ' <span>' + escapeHtml(OWNER_SIGNOFF_SEAL_TEXT) + '</span>' +
            '</div>' +
            '<div style="font-size:11.5px;line-height:1.4;color:var(--text2,' + T.text2 + ');">' +
              'Automated readiness checks never arm mainnet, never place orders, and never raise HARD_CAP_USD.' +
            '</div>' +
          '</div>' +
        '</header>' +

        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;">' +
          tilesHtml +
        '</div>' +

        '<footer style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;font-size:11.5px;color:var(--muted,' + T.muted + ');">' +
          '<span>' + scoreFormula + '</span>' +
          '<span style="font-family:var(--mono,monospace);">Read-Only · Offline · Zero Secret Reads · ' + genUtc + '</span>' +
        '</footer>' +
      '</section>'
    );
  }

  /* ------------------------------------------------------------------ 7b. Wave 49 v23.0 Provenance, Unified Profit Waterfall & Gas-Floor Watchdog */
  const PROVENANCE_TIERS = Object.freeze(["LIVE", "PAPER", "SIMULATED", "OFFLINE"]);
  const PROVENANCE_TONE = Object.freeze({ LIVE: "ok", PAPER: "info", SIMULATED: "warn", OFFLINE: "" });
  const _SIM_RE = /SIMULATED|FIXTURE|SYNTHETIC|SAMPLE|OFFLINE_SAMPLE|BENCHMARK/;
  const _PAPER_RE = /PAPER|SHADOW|DRY_RUN|DEMO|ADVISORY/;
  const _LIVE_RE = /^(?:LIVE|LIVE_PUBLIC|LIVE_REALIZED|REAL_PC_DATA|LOCAL_REAL_PARQUET)$/;

  const GAS_FLOOR_CHAINS = Object.freeze([
    Object.freeze({ id: "hyperevm", name: "HyperEVM", symbol: "HYPE", minFloor: 0.15, role: "Track 1 Primary" }),
    Object.freeze({ id: "avalanche", name: "Avalanche C-Chain", symbol: "AVAX", minFloor: 0.50, role: "Week 2 EVM" }),
    Object.freeze({ id: "xlayer", name: "X Layer", symbol: "OKB", minFloor: 0.10, role: "Week 2 EVM" }),
    Object.freeze({ id: "sui", name: "Sui Mainnet", symbol: "SUI", minFloor: 1.00, role: "Zero-Contract PTB" }),
    Object.freeze({ id: "flare", name: "Flare", symbol: "FLR", minFloor: 250.0, role: "Week 3 EVM" }),
    Object.freeze({ id: "solana", name: "Solana", symbol: "SOL", minFloor: 0.25, role: "Jito Speed Stack" }),
    Object.freeze({ id: "base", name: "Base", symbol: "ETH", minFloor: 0.02, role: "Avantis & Firepit" }),
    Object.freeze({ id: "ethereum", name: "Ethereum", symbol: "ETH", minFloor: 0.05, role: "PegKeeper & Sky" }),
  ]);

  function classifyProvenanceTier(input, fallbackTier) {
    const fb = PROVENANCE_TIERS.indexOf(String(fallbackTier || "").toUpperCase()) >= 0
      ? String(fallbackTier).toUpperCase()
      : "OFFLINE";
    if (typeof input === "string") {
      const up = input.trim().toUpperCase();
      if (PROVENANCE_TIERS.indexOf(up) >= 0) return { tier: up, tone: PROVENANCE_TONE[up], label: up };
      if (_SIM_RE.test(up)) return { tier: "SIMULATED", tone: "warn", label: "SIMULATED" };
      if (_PAPER_RE.test(up)) return { tier: "PAPER", tone: "info", label: "PAPER" };
      if (_LIVE_RE.test(up)) return { tier: "LIVE", tone: "ok", label: "LIVE" };
      return { tier: fb, tone: PROVENANCE_TONE[fb], label: fb };
    }
    if (!input || typeof input !== "object") {
      return { tier: fb, tone: PROVENANCE_TONE[fb], label: fb };
    }
    if (input.available === false || input.status === "not_built" || input.status === "absent") {
      return { tier: "OFFLINE", tone: "", label: "OFFLINE" };
    }
    const origin = String(input.data_origin || input.origin || input.source || "").trim().toUpperCase();
    const mode = String(input.execution_mode || input.mode || "").trim().toUpperCase();
    if (input.is_simulated === true || input.is_sample === true || input.simulated === true || _SIM_RE.test(origin) || _SIM_RE.test(mode)) {
      return { tier: "SIMULATED", tone: "warn", label: "SIMULATED" };
    }
    if (input.paper_shadow_only === true || input.live_order_capable === false || input.advisory_only === true || _PAPER_RE.test(origin) || _PAPER_RE.test(mode)) {
      return { tier: "PAPER", tone: "info", label: "PAPER" };
    }
    if (input.live === true || _LIVE_RE.test(origin)) {
      return { tier: "LIVE", tone: "ok", label: "LIVE" };
    }
    return { tier: fb, tone: PROVENANCE_TONE[fb], label: fb };
  }

  function renderProvenanceBadgeHtml(tierOrObj, fallbackTier) {
    const info = classifyProvenanceTier(tierOrObj, fallbackTier || "OFFLINE");
    return (
      '<span class="pill ' +
      escapeHtml(info.tone) +
      " v23-prov v23-prov-" +
      escapeHtml(info.tier.toLowerCase()) +
      '" data-provenance-badge="' +
      escapeHtml(info.tier) +
      '">' +
      escapeHtml(info.label) +
      "</span>"
    );
  }

  function _wrCsvCell(v) {
    if (v === null || v === undefined) return "";
    let s = typeof v === "number" ? (Number.isFinite(v) ? String(v) : "") : String(v);
    s = s.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, " ")
      .replace(/\b0x[0-9a-fA-F]{64}\b/g, "[REDACTED_HEX64]")
      .replace(/\b0x([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})\b/g, "0x$1…$2");
    if (/^[=+\-@\t\r]/.test(s) && !/^[+-]?\d+(?:\.\d+)?%?$/.test(s)) s = "'" + s;
    return /[",\r\n]/.test(s) ? ('"' + s.replace(/"/g, '""') + '"') : s;
  }

  function _normalizeGasRows(gasInput) {
    const src = gasInput && typeof gasInput === "object" ? gasInput : {};
    const list = Array.isArray(gasInput) ? gasInput : (Array.isArray(src.chains) ? src.chains : []);
    const byId = {};
    list.forEach(function (item) {
      if (item && typeof item === "object") {
        const key = String(item.chain_id || item.id || item.chain || "").trim().toLowerCase();
        if (key) byId[key] = item;
      }
    });
    return GAS_FLOOR_CHAINS.map(function (base) {
      const live = byId[base.id] || (src[base.id] && typeof src[base.id] === "object" ? src[base.id] : null);
      const bal = live ? toFinite(live.balance_native != null ? live.balance_native : live.balance, NaN) : NaN;
      const floor = live ? toFinite(live.min_gas_floor_native != null ? live.min_gas_floor_native : live.floor, base.minFloor) : base.minFloor;
      const hasBal = Number.isFinite(bal) && bal >= 0;
      const headroomPct = hasBal && floor > 0 ? ((bal - floor) / floor) * 100 : null;
      let status = "OFFLINE";
      if (hasBal) {
        if (bal < floor) status = "BELOW_FLOOR";
        else if (bal < floor * 1.5) status = "LOW_GAS";
        else status = "OK";
      }
      return {
        id: base.id,
        name: String((live && live.name) || base.name),
        symbol: String((live && (live.native_symbol || live.symbol)) || base.symbol),
        role: base.role,
        balance: hasBal ? bal : null,
        floor: floor,
        headroomPct: headroomPct,
        status: status,
        burn1hUsd: live ? toFinite(live.rolling_gas_burn_usd_1h, NaN) : NaN,
      };
    });
  }

  function exportProfitWaterfallJson(payload) {
    const p = payload && typeof payload === "object" ? payload : {};
    const wf = p.pnl_waterfall && typeof p.pnl_waterfall === "object" ? normalizeWaterfall(p.pnl_waterfall) : null;
    const gasRows = _normalizeGasRows(p.gas_watchdog || p.gas_floors);
    const out = {
      gas_watchdog: gasRows.map(function (g) {
        return { balance: g.balance, floor: g.floor, id: g.id, status: g.status, symbol: g.symbol };
      }),
      provenance: classifyProvenanceTier(p.pnl_waterfall || p, wf ? "PAPER" : "OFFLINE").tier,
      schema: "apex.export.profit_waterfall_gas.v1",
      waterfall: wf ? {
        end_equity: wf.endEquity,
        financing_borrow: wf.financingBorrow,
        funding_carry: wf.fundingCarry,
        maker_rebates: wf.makerRebates,
        price_alpha: wf.priceAlpha,
        reconciled: wf.reconciled,
        residual_usd: wf.residualUsd,
        slippage_impact: wf.slippageImpact,
        spread_capture: wf.spreadCapture,
        start_equity: wf.startEquity,
        taker_fees: wf.takerFees,
      } : null,
    };
    return JSON.stringify(out, null, 2);
  }

  function exportProfitWaterfallCsv(payload) {
    const p = payload && typeof payload === "object" ? payload : {};
    const gasRows = _normalizeGasRows(p.gas_watchdog || p.gas_floors);
    const headers = ["chain_id", "name", "symbol", "balance_native", "min_floor_native", "headroom_pct", "status"];
    const lines = [headers.map(_wrCsvCell).join(",")];
    gasRows.forEach(function (g) {
      lines.push([
        g.id, g.name, g.symbol,
        g.balance !== null ? g.balance.toFixed(4) : "",
        g.floor.toFixed(4),
        g.headroomPct !== null ? g.headroomPct.toFixed(1) + "%" : "",
        g.status,
      ].map(_wrCsvCell).join(","));
    });
    return lines.join("\n");
  }

  function renderProfitWaterfallGasWatchdogHtml(payload, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    if (String(o.edition || "").toLowerCase() === "terminal") {
      return '<div class="small muted v23-firewalled" data-v23-profit-gas-card="firewalled">Unified Profit Waterfall &amp; Gas-Floor Watchdog is an internal desk view and is not included in APEX TERMINAL.</div>';
    }
    const T = resolveTheme(null, o);
    const p = payload && typeof payload === "object" ? payload : {};
    const rawWf = p.pnl_waterfall && typeof p.pnl_waterfall === "object" ? p.pnl_waterfall : null;
    const wfNorm = rawWf ? normalizeWaterfall(rawWf) : null;
    const wf = wfNorm && wfNorm.hasData ? wfNorm : null;
    const wfProv = classifyProvenanceTier(rawWf || p, wf ? "PAPER" : "OFFLINE");
    const gasRows = _normalizeGasRows(p.gas_watchdog || p.gas_floors);
    const belowCount = gasRows.filter(function (g) { return g.status === "BELOW_FLOOR"; }).length;
    const lowCount = gasRows.filter(function (g) { return g.status === "LOW_GAS"; }).length;
    const monitoredCount = gasRows.filter(function (g) { return g.status !== "OFFLINE"; }).length;
    const gasProv = monitoredCount > 0 ? classifyProvenanceTier(p.gas_watchdog || p, "PAPER").tier : "OFFLINE";

    const fmtUsdSigned = function (v) {
      if (!Number.isFinite(v)) return "–";
      const s = v > 0 ? "+" : (v < 0 ? "-" : "");
      return s + "$" + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    };

    const wfSubheadNote = !wf
      ? "Awaiting realized ledger attribution"
      : wf.isSample
        ? "Sample model · not a realized result"
        : (wf.reconciled ? "Exact Decimal · reconciled bridge" : "Residual drift flagged");

    const wfBodyHtml = wf
      ? '<div class="v23-wf-rows">' +
        [
          ["Start Equity", wf.startEquity, false],
          ["Price Alpha", wf.priceAlpha, true],
          ["Funding Carry", wf.fundingCarry, true],
          ["Spread Capture", wf.spreadCapture, true],
          ["Maker Rebates", wf.makerRebates, true],
          ["Taker Fees", wf.takerFees, true],
          ["Slippage Impact", wf.slippageImpact, true],
          ["Financing / Gas Burn", wf.financingBorrow, true],
          ["End Equity", wf.endEquity, false],
        ].map(function (row) {
          const val = row[1];
          const signed = row[2];
          const tone = !signed ? "" : (val > 0 ? "up" : (val < 0 ? "down" : "muted"));
          const disp = signed ? fmtUsdSigned(val) : ("$" + Math.abs(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
          return (
            '<div class="v23-wf-row">' +
              '<span>' + escapeHtml(row[0]) + '</span>' +
              '<b class="num ' + escapeHtml(tone) + '">' + escapeHtml(disp) + '</b>' +
            '</div>'
          );
        }).join("") +
        '<div class="v23-wf-foot">' +
          '<span class="pill ' + (wf.isSample ? "warn" : (wf.reconciled ? "ok" : "bad")) + '">' +
            escapeHtml(wf.isSample ? "Sample Model · Not Verified" : (wf.reconciled ? "Residual $0.00 Verified" : ("Residual Mismatch " + fmtUsdSigned(wf.residualUsd)))) +
          '</span>' +
          '<span class="small muted">' + escapeHtml(wf.isSample || wfProv.tier === "SIMULATED" ? "Sample / simulated attribution" : "Reconciled attribution bridge") + '</span>' +
        '</div>' +
        '</div>'
      : '<div class="v23-empty-banner" data-v23-empty-state="waterfall"><b>Awaiting Attribution Data</b><span class="small muted">No realized account ledger loaded yet. Attribution components stay honest dashes until paper or live fills arrive.</span></div>';

    const gasRowsHtml = gasRows.map(function (g) {
      const stCls = g.status === "OK" ? "pill ok" : (g.status === "LOW_GAS" ? "pill warn" : (g.status === "BELOW_FLOOR" ? "pill bad" : "pill"));
      const balTxt = g.balance !== null ? (g.balance.toFixed(g.floor >= 10 ? 1 : 3) + " " + g.symbol) : ("– " + g.symbol);
      const flrTxt = g.floor.toFixed(g.floor >= 10 ? 0 : 2) + " " + g.symbol;
      const hdTxt = g.headroomPct !== null ? ((g.headroomPct >= 0 ? "+" : "") + g.headroomPct.toFixed(0) + "%") : "–";
      return (
        '<tr data-v23-gas-chain="' + escapeHtml(g.id) + '">' +
          '<td><b>' + escapeHtml(g.name) + '</b><div class="small muted">' + escapeHtml(g.role) + '</div></td>' +
          '<td class="n mono">' + escapeHtml(balTxt) + '</td>' +
          '<td class="n mono muted">' + escapeHtml(flrTxt) + '</td>' +
          '<td class="n mono">' + escapeHtml(hdTxt) + '</td>' +
          '<td><span class="' + stCls + '">' + escapeHtml(g.status.replace(/_/g, " ")) + '</span></td>' +
        '</tr>'
      );
    }).join("");

    return (
      '<section class="wow-hero v23-profit-gas" data-v23-profit-gas-card="1" data-v23-provenance="' + escapeHtml(wfProv.tier) + '" ' +
      'aria-label="Unified Profit Waterfall and Gas-Floor Watchdog" ' +
      'style="border-color:var(--edge,' + T.edge + ');background-color:var(--card,' + T.card + ');color:var(--text,' + T.text + ');">' +
        '<header class="v23-panel-head">' +
          '<div class="v23-head-l">' +
            '<div class="wow-card-title">' + ICONS.layers + '<span>UNIFIED PROFIT WATERFALL &amp; GAS-FLOOR WATCHDOG</span></div>' +
            '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:4px;">' +
              renderProvenanceBadgeHtml(wfProv.tier) +
              renderProvenanceBadgeHtml(gasProv) +
              '<span class="pill ' + (belowCount > 0 ? "bad" : (lowCount > 0 ? "warn" : "ok")) + '">' +
                escapeHtml(belowCount > 0 ? (belowCount + " BELOW GAS FLOOR") : (lowCount > 0 ? (lowCount + " LOW GAS") : (monitoredCount + "/" + gasRows.length + " GAS FLOORS MONITORED"))) +
              '</span>' +
            '</div>' +
          '</div>' +
          '<div class="v23-export-group" role="group" aria-label="Waterfall and gas watchdog export hooks">' +
            '<button type="button" class="ghost small v23-export-btn" data-v23-export="waterfall-json">Export JSON</button>' +
            '<button type="button" class="ghost small v23-export-btn" data-v23-export="waterfall-csv">Export CSV</button>' +
          '</div>' +
        '</header>' +
        '<div class="v23-split-grid">' +
          '<div class="v23-subpanel">' +
            '<div class="v23-subhead"><b>8-Component Profit Waterfall</b><span class="small muted">' + escapeHtml(wfSubheadNote) + '</span></div>' +
            wfBodyHtml +
          '</div>' +
          '<div class="v23-subpanel">' +
            '<div class="v23-subhead"><b>Multi-Chain Gas-Floor Watchdog</b><span class="small muted">Fail-closed auto-halt below reserve floor</span></div>' +
            '<div class="v23-scroll"><table class="iw-table zc-table v23-table"><thead><tr>' +
              '<th>Chain</th><th class="n">Balance</th><th class="n">Min Floor</th><th class="n">Headroom</th><th>Status</th>' +
            '</tr></thead><tbody>' + gasRowsHtml + '</tbody></table></div>' +
          '</div>' +
        '</div>' +
      '</section>'
    );
  }

  /* ------------------------------------------------------------------ 7c. Wave 59 v26.2.0 Stage 1 Live Fleet & Liquidation Command */
  const STAGE1_CONTRACTS = Object.freeze([
    Object.freeze({
      id: "v25_sealed",
      name: "ApexAtomicFlashExecutor",
      badge: "v2.5 Sealed 18/18",
      tone: "ok",
      scope: "HyperEVM & Multi-Chain Zero-Principal Liquidations",
      summary: "Immutable sealed bytecode (18/18 launch lock), Aave V3 / Morpho Blue atomic flash-loan liquidations, profit swept to cold treasury.",
      tags: Object.freeze(["18/18 SEALED", "ZERO PRINCIPAL", "COLD TREASURY SWEEP"]),
    }),
    Object.freeze({
      id: "v3_executor",
      name: "ApexAtomicFlashExecutorV3",
      badge: "4-Path Additive V3",
      tone: "info",
      scope: "UniV4 / Morpho / Balancer / Aave / Euler / PreLiq / Batch",
      summary: "Additive 4-path zero-principal router: UniV4 PoolManager.unlock, 0-bp Morpho/Balancer/Euler & Aave flash loans, Morpho PreLiq, and atomic Batch.",
      tags: Object.freeze(["4-PATH ATOMIC", "ZERO APPROVAL RESET", "ALLOWLIST ONLY"]),
    }),
    Object.freeze({
      id: "redstone_atom",
      name: "ApexRedStoneAtomAdapter",
      badge: "EIP-191 OEV 78–86%",
      tone: "warn",
      scope: "RedStone Atom OEV Liquidation Auction Adapter",
      summary: "Fronts a second unchanged sealed executor with operator EIP-191 signed callbacks, first-price OEV 78–86% bid band, per-tx/daily caps & single-use bidId.",
      tags: Object.freeze(["EIP-191 SIGNED", "OEV 78–86%", "SINGLE-USE BIDID"]),
    }),
  ]);

  function _s1FmtGas(val, floor) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n) || n < 0) return "–";
    const ref = Number.isFinite(floor) && floor > 0 ? floor : n;
    const dec = ref >= 50 ? 1 : (ref >= 1 ? 2 : 4);
    return n.toFixed(dec);
  }

  function _s1NormalizeSleeve(item, idx, globalHalt) {
    const raw = item && typeof item === "object" ? item : {};
    const id = String(raw.id || raw.bot_id || raw.sleeve_id || ("stage1_" + (idx + 1))).trim();
    const label = String(raw.label || raw.name || id).trim();
    const hostRaw = String(raw.host_profile || raw.hostProfile || raw.profile || "TOKYO").trim().toUpperCase();
    const hostProfile = hostRaw.indexOf("SOL") >= 0 ? "SOLANA" : (hostRaw.indexOf("TOKYO") >= 0 ? "TOKYO" : (hostRaw || "TOKYO"));
    const executionRail = String(raw.execution_rail || raw.executionRail || raw.rail || raw.venue || "Zero-Cap Atomic Rail").trim();
    const liveSignerReady = Boolean(
      raw.live_signer_ready === true ||
      raw.liveSignerReady === true ||
      raw.signer_ready === true
    );
    const armed = Boolean(raw.armed === true || raw.live_armed === true || raw.liveArmed === true);

    const haltRaw = String(raw.halt_state || raw.haltState || raw.state || raw.status || "").trim().toUpperCase();
    const isGlobalHalt = Boolean(globalHalt) || haltRaw.indexOf("GLOBAL_HALT") >= 0;
    const isHalted = !isGlobalHalt && (
      raw.halted === true ||
      haltRaw.indexOf("HALT") >= 0 ||
      haltRaw.indexOf("QUARANTIN") >= 0 ||
      haltRaw.indexOf("BREACH") >= 0 ||
      haltRaw === "STOPPED"
    );

    const gasAsset = String(raw.gas_asset || raw.gasAsset || raw.asset || "ETH").trim().toUpperCase();
    const gasBalRaw = raw.gas_balance !== undefined ? raw.gas_balance : (raw.gasBalance !== undefined ? raw.gasBalance : raw.observed);
    const gasFloorRaw = raw.gas_floor !== undefined ? raw.gas_floor : (raw.gasFloor !== undefined ? raw.gasFloor : raw.floor);
    const gasBalance = toFinite(gasBalRaw, NaN);
    const gasFloor = toFinite(gasFloorRaw, NaN);
    const hasGasBalance = Number.isFinite(gasBalance) && gasBalance >= 0;
    const hasGasFloor = Number.isFinite(gasFloor) && gasFloor > 0;

    const explicitGasStatus = String(raw.gas_status || raw.gasStatus || "").trim().toUpperCase();
    let gasStatus = explicitGasStatus;
    if (!gasStatus) {
      if (hasGasBalance && hasGasFloor) {
        if (gasBalance < gasFloor) gasStatus = "GAS_FLOOR_BREACHED";
        else if (gasBalance < gasFloor * 1.5) gasStatus = "LOW_GAS";
        else gasStatus = "OK";
      } else if (armed) {
        gasStatus = "MISSING_TELEMETRY_FAIL_CLOSED";
      } else {
        gasStatus = "UNREPORTED_PAPER";
      }
    }

    const gasBreached =
      raw.gas_breached === true ||
      gasStatus.indexOf("BREACH") >= 0 ||
      gasStatus.indexOf("BELOW_FLOOR") >= 0 ||
      gasStatus.indexOf("FAIL_CLOSED") >= 0;
    const gasLow = !gasBreached && (gasStatus === "LOW_GAS" || (hasGasBalance && hasGasFloor && gasBalance < gasFloor * 1.5));

    let gasPct = 0;
    if (hasGasBalance && hasGasFloor) {
      gasPct = clamp((gasBalance / (gasFloor * 2)) * 100, 0, 100);
    } else if (hasGasBalance && gasBalance > 0) {
      gasPct = 100;
    }

    const signerLockActive = Boolean(
      raw.signer_lock_active === true ||
      raw.signerLockActive === true ||
      raw.signer_lock === true
    );
    const pendingJournalRaw = raw.pending_journal_count !== undefined
      ? raw.pending_journal_count
      : (raw.pendingJournalCount !== undefined ? raw.pendingJournalCount : raw.pending_journals);
    const pendingJournalCount = Math.max(0, Math.round(toFinite(pendingJournalRaw, 0)));

    const rawTags = Array.isArray(raw.safety_tags)
      ? raw.safety_tags
      : (Array.isArray(raw.safetyTags) ? raw.safetyTags : (Array.isArray(raw.tags) ? raw.tags : []));
    const safetyTags = [];
    for (let i = 0; i < rawTags.length && safetyTags.length < 8; i++) {
      const tg = String(rawTags[i] == null ? "" : rawTags[i]).trim();
      if (tg) safetyTags.push(tg);
    }

    const needsAttention = isGlobalHalt || isHalted || gasBreached || gasLow || armed || pendingJournalCount > 0;

    return {
      id: id,
      label: label,
      hostProfile: hostProfile,
      executionRail: executionRail,
      liveSignerReady: liveSignerReady,
      armed: armed,
      haltState: haltRaw || (isGlobalHalt ? "GLOBAL_HALT" : (isHalted ? "HALTED" : (armed ? "ARMED" : "DISARMED"))),
      isGlobalHalt: isGlobalHalt,
      isHalted: isHalted,
      gasAsset: gasAsset,
      gasBalance: hasGasBalance ? gasBalance : null,
      gasFloor: hasGasFloor ? gasFloor : null,
      gasStatus: gasStatus,
      gasBreached: gasBreached,
      gasLow: gasLow,
      gasPct: gasPct,
      signerLockActive: signerLockActive,
      pendingJournalCount: pendingJournalCount,
      safetyTags: safetyTags,
      needsAttention: needsAttention,
    };
  }

  function normalizeStage1Fleet(raw) {
    const src = raw && typeof raw === "object" && !Array.isArray(raw) ? raw : null;
    const rawList = src
      ? (Array.isArray(src.sleeves)
          ? src.sleeves
          : (Array.isArray(src.bots)
              ? src.bots
              : (Array.isArray(src.runners) ? src.runners : (Array.isArray(src.items) ? src.items : []))))
      : [];

    const ghObj = src && src.global_halt && typeof src.global_halt === "object" ? src.global_halt : null;
    const globalHalt = Boolean(
      src && (
        src.global_halt === true ||
        src.global_halt_active === true ||
        src.globalHalt === true ||
        (ghObj && ghObj.active === true)
      )
    );
    const globalHaltReason = ghObj && ghObj.reason
      ? String(ghObj.reason)
      : (src && src.global_halt_reason ? String(src.global_halt_reason) : "");

    const sleeves = rawList.map(function (item, i) {
      return _s1NormalizeSleeve(item, i, globalHalt);
    });

    const lockObj = src && (src.sealed_lock || src.launch_lock || src.mev_launch_lock);
    const lockChecked = lockObj && typeof lockObj === "object"
      ? Math.max(0, Math.round(toFinite(lockObj.checked_files !== undefined ? lockObj.checked_files : lockObj.verified_files, 18)))
      : (src && src.sealed_lock_count !== undefined ? Math.max(0, Math.round(toFinite(src.sealed_lock_count, 18))) : 18);
    const lockTotal = lockObj && typeof lockObj === "object"
      ? Math.max(1, Math.round(toFinite(lockObj.locked_file_count !== undefined ? lockObj.locked_file_count : lockObj.expected_files, 18)))
      : (src && src.sealed_lock_total !== undefined ? Math.max(1, Math.round(toFinite(src.sealed_lock_total, 18))) : 18);
    const lockOk = lockObj && typeof lockObj === "object"
      ? !(lockObj.verified === false || lockObj.ok === false || lockObj.all_files_verified === false || String(lockObj.status || "").toUpperCase() === "TAMPERED" || String(lockObj.status || "").toUpperCase() === "BREACH")
      : !(src && (src.sealed_lock_ok === false || src.sealed_lock_verified === false));

    const driftBlocked = !(src && (src.drift_blocked === false || src.drift_hard_blocked === false || src.drift_guard_blocked === false));
    const m2Active = !(src && (src.m2_active === false || src.m2_gate_active === false || src.m2_protection_active === false));

    let armedCount = 0;
    let haltedCount = 0;
    let signerReadyCount = 0;
    let gasBreachedCount = 0;
    let gasLowCount = 0;
    let locksActiveCount = 0;
    let pendingJournalsTotal = 0;
    let tokyoCount = 0;
    let solanaCount = 0;
    let attentionCount = 0;

    for (let i = 0; i < sleeves.length; i++) {
      const s = sleeves[i];
      if (s.armed) armedCount += 1;
      if (s.isGlobalHalt || s.isHalted) haltedCount += 1;
      if (s.liveSignerReady) signerReadyCount += 1;
      if (s.gasBreached) gasBreachedCount += 1;
      else if (s.gasLow) gasLowCount += 1;
      if (s.signerLockActive) locksActiveCount += 1;
      pendingJournalsTotal += s.pendingJournalCount;
      if (s.hostProfile === "SOLANA") solanaCount += 1;
      else tokyoCount += 1;
      if (s.needsAttention) attentionCount += 1;
    }

    const fleetArmed = Boolean(
      (src && (src.armed === true || src.fleet_live_armed === true || src.any_armed === true)) ||
      armedCount > 0
    );

    /* Merge optional dynamic contract metadata onto the 3 canonical Stage 1 smart contracts. */
    const rawContracts = src && src.contracts ? src.contracts : null;
    const contractById = Object.create(null);
    if (Array.isArray(rawContracts)) {
      for (let i = 0; i < rawContracts.length; i++) {
        const c = rawContracts[i];
        if (c && typeof c === "object") {
          const cid = String(c.id || c.name || "").trim().toLowerCase();
          if (cid) contractById[cid] = c;
        }
      }
    } else if (rawContracts && typeof rawContracts === "object") {
      const cKeys = Object.keys(rawContracts);
      for (let i = 0; i < cKeys.length; i++) {
        const ck = cKeys[i];
        if (rawContracts[ck] && typeof rawContracts[ck] === "object") {
          contractById[ck.toLowerCase()] = rawContracts[ck];
        }
      }
    }

    const contracts = STAGE1_CONTRACTS.map(function (base) {
      const dyn = contractById[base.id] || contractById[base.name.toLowerCase()] || null;
      const dynTags = dyn && Array.isArray(dyn.tags) ? dyn.tags.map(function (x) { return String(x == null ? "" : x).trim(); }).filter(Boolean) : base.tags.slice();
      const statusLabel = dyn && dyn.status ? String(dyn.status).trim() : (base.id === "v25_sealed" ? (lockOk ? (lockChecked + "/" + lockTotal + " SEALED") : "LOCK BREACH") : base.badge);
      const tone = base.id === "v25_sealed" && !lockOk ? "bad" : (dyn && dyn.tone ? String(dyn.tone).trim().toLowerCase() : base.tone);
      return {
        id: base.id,
        name: dyn && dyn.name ? String(dyn.name) : base.name,
        badge: dyn && dyn.badge ? String(dyn.badge) : base.badge,
        statusLabel: statusLabel,
        tone: tone === "ok" || tone === "info" || tone === "warn" || tone === "bad" ? tone : base.tone,
        scope: dyn && dyn.scope ? String(dyn.scope) : base.scope,
        summary: dyn && dyn.summary ? String(dyn.summary) : base.summary,
        tags: dynTags.slice(0, 5),
      };
    });

    const hasSnapshot = Boolean(src && (sleeves.length > 0 || src.available === true || src.schema));
    const generatedAt = src ? String(src.generated_at_utc || src.updated_at_utc || src.as_of_utc || "").trim() : "";

    return {
      hasSnapshot: hasSnapshot,
      sleeves: sleeves,
      contracts: contracts,
      fleetArmed: fleetArmed,
      globalHalt: globalHalt,
      globalHaltReason: globalHaltReason,
      lockOk: lockOk,
      lockChecked: lockChecked,
      lockTotal: lockTotal,
      driftBlocked: driftBlocked,
      m2Active: m2Active,
      armedCount: armedCount,
      haltedCount: haltedCount,
      signerReadyCount: signerReadyCount,
      gasBreachedCount: gasBreachedCount,
      gasLowCount: gasLowCount,
      locksActiveCount: locksActiveCount,
      pendingJournalsTotal: pendingJournalsTotal,
      tokyoCount: tokyoCount,
      solanaCount: solanaCount,
      attentionCount: attentionCount,
      generatedAt: generatedAt,
      raw: src || {},
    };
  }

  function renderStage1FleetCommand(fleet, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const esc = escapeHtml;
    if (String(o.edition || "").toLowerCase() === "terminal") {
      return '<div class="small muted v23-firewalled" data-war-room="stage1-live-fleet" data-stage1-firewalled="true">Stage 1 Zero-Collateral MEV &amp; Liquidation Fleet is an internal desk view and is not included in APEX TERMINAL.</div>';
    }
    const T = resolveTheme(null, o);
    const m = normalizeStage1Fleet(fleet);
    const activeFilter = String(o.filter || o.hostFilter || "ALL").trim().toUpperCase();
    const validFilter = activeFilter === "TOKYO" || activeFilter === "SOLANA" || activeFilter === "ATTENTION" ? activeFilter : "ALL";

    const armTone = m.fleetArmed ? "warn" : "ok";
    const armText = m.fleetArmed
      ? (m.sleeves.length > 0 ? ("ARMED · " + m.armedCount + "/" + m.sleeves.length) : "ARMED")
      : "DISARMED";
    const ghTone = m.globalHalt ? "bad" : "ok";
    const ghText = m.globalHalt ? "GLOBAL_HALT ACTIVE" : "GLOBAL_HALT CLEAR";
    const lockTone = m.lockOk ? "ok" : "bad";
    const lockText = m.lockOk
      ? (m.lockChecked + "/" + m.lockTotal + " SEALED LOCK")
      : (m.lockChecked + "/" + m.lockTotal + " LOCK BREACH");
    const driftTone = m.driftBlocked ? "info" : "bad";
    const driftText = m.driftBlocked ? "DRIFT BLOCKED" : "DRIFT GUARD CHECK";
    const m2Tone = m.m2Active ? "ok" : "warn";
    const m2Text = m.m2Active ? "M2 ACTIVE" : "M2 INACTIVE";

    const contractsHtml = m.contracts.map(function (c) {
      const tagChips = c.tags.map(function (tg) {
        return '<span class="s1f-tag">' + esc(tg) + '</span>';
      }).join("");
      return (
        '<article class="s1f-contract-card" data-stage1-contract="' + esc(c.id) + '">' +
          '<div class="s1f-contract-head">' +
            '<div class="s1f-contract-title-wrap">' +
              '<h3 class="s1f-contract-name mono">' + esc(c.name) + '</h3>' +
              '<div class="s1f-contract-scope small soft">' + esc(c.scope) + '</div>' +
            '</div>' +
            '<span class="pill ' + esc(c.tone) + '" data-stage1-contract-badge="' + esc(c.id) + '">' + esc(c.badge) + '</span>' +
          '</div>' +
          '<p class="s1f-contract-desc small muted">' + esc(c.summary) + '</p>' +
          '<div class="s1f-tags-row">' + tagChips + '</div>' +
        '</article>'
      );
    }).join("");

    const filteredSleeves = m.sleeves.filter(function (s) {
      if (validFilter === "TOKYO") return s.hostProfile !== "SOLANA";
      if (validFilter === "SOLANA") return s.hostProfile === "SOLANA";
      if (validFilter === "ATTENTION") return s.needsAttention;
      return true;
    });

    const filterDefs = [
      ["ALL", "All Sleeves", m.sleeves.length],
      ["TOKYO", "Tokyo", m.tokyoCount],
      ["SOLANA", "Solana", m.solanaCount],
      ["ATTENTION", "Attention", m.attentionCount],
    ];
    const filterBarHtml = filterDefs.map(function (fd) {
      const isSelected = validFilter === fd[0];
      return (
        '<button type="button" class="s1f-filter-btn' + (isSelected ? " is-on" : "") + '" ' +
        'data-stage1-filter="' + esc(fd[0]) + '" aria-pressed="' + (isSelected ? "true" : "false") + '">' +
          esc(fd[1]) + ' <span class="s1f-filter-cnt">' + fd[2] + '</span>' +
        '</button>'
      );
    }).join("");

    const sleeveCardsHtml = filteredSleeves.map(function (s) {
      let statePillCls = "pill ok";
      let statePillTxt = "DISARMED";
      if (s.isGlobalHalt) {
        statePillCls = "pill bad";
        statePillTxt = "GLOBAL_HALT";
      } else if (s.isHalted) {
        statePillCls = "pill bad";
        statePillTxt = s.haltState.indexOf("HALT") >= 0 && s.haltState !== "HALTED"
          ? ("HALTED · " + s.haltState)
          : "HALTED";
      } else if (s.armed) {
        statePillCls = "pill warn";
        statePillTxt = "ARMED";
      }

      const hostTone = s.hostProfile === "SOLANA" ? "info" : "";
      const signerCls = s.liveSignerReady ? "pill ok" : "pill";
      const signerTxt = s.liveSignerReady ? "SIGNER READY" : "SHADOW / READ-ONLY";
      const lockPillCls = s.signerLockActive ? "pill info" : "pill";
      const lockPillTxt = s.signerLockActive ? "LOCK ACTIVE" : "LOCK IDLE";
      const journalCls = s.pendingJournalCount > 0 ? "pill warn" : "pill";
      const journalTxt = s.pendingJournalCount + " pending journal" + (s.pendingJournalCount === 1 ? "" : "s");

      const gasTone = s.gasBreached ? "bad" : (s.gasLow ? "warn" : (s.gasBalance !== null ? "ok" : ""));
      const gasStatusLabel = s.gasBreached
        ? (s.gasStatus.indexOf("FAIL_CLOSED") >= 0 ? "FAIL-CLOSED" : "GAS BREACH")
        : (s.gasLow ? "LOW GAS" : (s.gasBalance !== null ? "GAS OK" : "PAPER / UNREPORTED"));
      const gasValText = _s1FmtGas(s.gasBalance, s.gasFloor) + " / " + _s1FmtGas(s.gasFloor, s.gasFloor) + " " + s.gasAsset;
      const barFillCol = s.gasBreached
        ? ("var(--danger," + T.danger + ")")
        : (s.gasLow ? ("var(--warn," + T.warn + ")") : (s.gasBalance !== null ? ("var(--up," + T.up + ")") : ("var(--muted," + T.muted + ")")));

      const safetyHtml = s.safetyTags.length
        ? s.safetyTags.map(function (tg) {
            return '<span class="s1f-tag">' + esc(tg) + '</span>';
          }).join("")
        : '<span class="s1f-tag">fail-closed</span>';

      const cardToneCls = (s.isGlobalHalt || s.isHalted || s.gasBreached)
        ? " is-alert"
        : (s.armed || s.gasLow || s.pendingJournalCount > 0 ? " is-warn" : "");

      return (
        '<article class="s1f-sleeve-card' + cardToneCls + '" ' +
        'data-stage1-sleeve="' + esc(s.id) + '" ' +
        'data-stage1-host="' + esc(s.hostProfile) + '" ' +
        'data-stage1-halt="' + esc(s.haltState) + '" ' +
        'data-stage1-gas-status="' + esc(s.gasStatus) + '">' +
          '<div class="s1f-sleeve-head">' +
            '<div class="s1f-sleeve-id-wrap">' +
              '<h4 class="s1f-sleeve-label">' + esc(s.label) + '</h4>' +
              '<span class="s1f-sleeve-id mono small muted">' + esc(s.id) + '</span>' +
            '</div>' +
            '<div class="s1f-sleeve-pills">' +
              '<span class="pill ' + esc(hostTone) + '" data-stage1-host-pill="1">' + esc(s.hostProfile) + '</span>' +
              '<span class="' + statePillCls + '" data-stage1-state-pill="1">' + esc(statePillTxt) + '</span>' +
            '</div>' +
          '</div>' +

          '<div class="s1f-sleeve-meta">' +
            '<span class="s1f-rail mono small">' + esc(s.executionRail) + '</span>' +
            '<span class="' + signerCls + '" data-stage1-signer="1">' + esc(signerTxt) + '</span>' +
            '<span class="' + lockPillCls + '" data-stage1-lock="1">' + ICONS.lock + ' ' + esc(lockPillTxt) + '</span>' +
            '<span class="' + journalCls + '" data-stage1-journal="1">' + esc(journalTxt) + '</span>' +
          '</div>' +

          '<div class="s1f-gas-box" data-stage1-gas-box="1">' +
            '<div class="s1f-gas-top">' +
              '<span class="small muted">Gas Reserve (' + esc(s.gasAsset) + ')</span>' +
              '<span class="s1f-gas-val mono small">' + esc(gasValText) + '</span>' +
              '<span class="pill ' + esc(gasTone) + '" data-stage1-gas-pill="1">' + esc(gasStatusLabel) + '</span>' +
            '</div>' +
            '<div class="s1f-gas-track" role="progressbar" aria-label="Gas balance versus floor for ' + esc(s.id) + '" ' +
            'aria-valuenow="' + s.gasPct.toFixed(0) + '" aria-valuemin="0" aria-valuemax="100">' +
              '<i class="s1f-gas-fill" style="width:' + s.gasPct.toFixed(1) + '%;background:' + barFillCol + ';"></i>' +
              '<span class="s1f-gas-floor-mark" aria-hidden="true"></span>' +
            '</div>' +
          '</div>' +

          '<div class="s1f-tags-row" data-stage1-safety-tags="1">' + safetyHtml + '</div>' +
        '</article>'
      );
    }).join("");

    const kpiStripHtml = m.sleeves.length > 0
      ? '<div class="s1f-kpis" data-stage1-kpis="1">' +
          '<div class="s1f-kpi">' +
            '<span class="s1f-kpi-k">Stage 1 Sleeves</span>' +
            '<strong class="s1f-kpi-v wow-num">' + m.sleeves.length + ' total</strong>' +
            '<span class="small muted">' + m.tokyoCount + ' Tokyo · ' + m.solanaCount + ' Solana</span>' +
          '</div>' +
          '<div class="s1f-kpi">' +
            '<span class="s1f-kpi-k">Live Signers Ready</span>' +
            '<strong class="s1f-kpi-v wow-num ' + (m.signerReadyCount > 0 ? "up" : "") + '">' + m.signerReadyCount + '/' + m.sleeves.length + '</strong>' +
            '<span class="small muted">' + m.armedCount + ' armed · ' + m.haltedCount + ' halted</span>' +
          '</div>' +
          '<div class="s1f-kpi">' +
            '<span class="s1f-kpi-k">Gas-Floor Watchdog</span>' +
            '<strong class="s1f-kpi-v wow-num ' + (m.gasBreachedCount > 0 ? "down" : (m.gasLowCount > 0 ? "warn-t" : "up")) + '">' +
              esc(m.gasBreachedCount > 0 ? (m.gasBreachedCount + " BREACHED") : (m.gasLowCount > 0 ? (m.gasLowCount + " LOW GAS") : "ALL CLEAR")) +
            '</strong>' +
            '<span class="small muted">Fail-closed auto-halt below reserve</span>' +
          '</div>' +
          '<div class="s1f-kpi">' +
            '<span class="s1f-kpi-k">Signer Locks &amp; Journals</span>' +
            '<strong class="s1f-kpi-v wow-num ' + (m.pendingJournalsTotal > 0 ? "warn-t" : "") + '">' + m.locksActiveCount + ' locks · ' + m.pendingJournalsTotal + ' pending</strong>' +
            '<span class="small muted">Exclusive OS lock · durable pre-send journal</span>' +
          '</div>' +
        '</div>'
      : "";

    const fleetBodyHtml = m.sleeves.length > 0
      ? '<div class="s1f-controls">' +
          '<div class="s1f-filters" data-stage1-filters="1" role="group" aria-label="Filter Stage 1 sleeves">' + filterBarHtml + '</div>' +
          '<span class="small muted" data-stage1-count="1">Showing ' + filteredSleeves.length + ' of ' + m.sleeves.length + ' Stage 1 sleeves</span>' +
        '</div>' +
        (filteredSleeves.length > 0
          ? '<div class="s1f-fleet-grid" data-stage1-fleet-grid="1">' + sleeveCardsHtml + '</div>'
          : '<div class="s1f-empty" data-stage1-empty-filter="1"><b>No sleeves match this filter</b><span class="small muted">Select All Sleeves to inspect every Stage 1 runner.</span></div>')
      : '<div class="s1f-empty" data-stage1-empty="1">' +
          '<b>Awaiting Stage 1 fleet telemetry snapshot</b>' +
          '<span class="small muted">No Stage 1 live or paper fleet telemetry has arrived in this War Room snapshot yet. All execution signers stay fail-closed DISARMED until verified telemetry is published.</span>' +
        '</div>';

    const ghAlertHtml = m.globalHalt
      ? '<div class="s1f-halt-banner" data-stage1-global-halt-banner="1" role="alert">' +
          ICONS.block + ' <span><b>GLOBAL_HALT ACTIVE</b> — all Stage 1 live execution rails are halted fail-closed.' +
          (m.globalHaltReason ? (" Reason: " + esc(m.globalHaltReason)) : "") + '</span>' +
        '</div>'
      : "";

    return (
      '<section class="wow-hero wr-stage1-fleet" data-war-room="stage1-live-fleet" ' +
      'data-stage1-state="' + (m.hasSnapshot ? "ready" : "awaiting") + '" ' +
      'data-stage1-armed="' + (m.fleetArmed ? "true" : "false") + '" ' +
      'data-stage1-global-halt="' + (m.globalHalt ? "true" : "false") + '" ' +
      'aria-label="Stage 1 Zero-Collateral MEV and Liquidation Fleet" ' +
      'style="border-color:var(--edge,' + T.edge + ');background-color:var(--card,' + T.card + ');color:var(--text,' + T.text + ');">' +
        '<header class="s1f-header">' +
          '<div class="s1f-header-title">' +
            '<div class="wow-card-title">' +
              ICONS.shield +
              '<span>Stage 1 · Zero-Collateral MEV &amp; Liquidation Fleet</span>' +
            '</div>' +
            '<p class="small soft s1f-subtitle">Zero-principal atomic flash liquidations, OEV auctions, and multi-chain keepers — strictly disarmed by default with OS signer locks and fail-closed gas floors.</p>' +
          '</div>' +
          '<div class="s1f-posture-bar" data-stage1-posture-bar="1">' +
            renderProvenanceBadgeHtml(m.raw, m.hasSnapshot ? (m.fleetArmed ? "LIVE" : "PAPER") : "OFFLINE") +
            '<span class="pill ' + esc(armTone) + '" data-stage1-pill="arming">' + esc(armText) + '</span>' +
            '<span class="pill ' + esc(ghTone) + '" data-stage1-pill="global-halt">' + esc(ghText) + '</span>' +
            '<span class="pill ' + esc(lockTone) + '" data-stage1-pill="sealed-lock">' + ICONS.lock + ' ' + esc(lockText) + '</span>' +
            '<span class="pill ' + esc(driftTone) + '" data-stage1-pill="drift">' + esc(driftText) + '</span>' +
            '<span class="pill ' + esc(m2Tone) + '" data-stage1-pill="m2">' + esc(m2Text) + '</span>' +
            (m.gasBreachedCount > 0 ? '<span class="pill bad" data-stage1-pill="gas-breach">' + m.gasBreachedCount + ' GAS BREACH</span>' : "") +
          '</div>' +
        '</header>' +

        ghAlertHtml +

        '<div class="s1f-contracts-grid" data-stage1-contracts="1">' +
          contractsHtml +
        '</div>' +

        kpiStripHtml +
        fleetBodyHtml +

        '<footer class="s1f-footer small muted">' +
          '<span>Read-Only Stage 1 Command · Zero Order Authority · Never Auto-Arms</span>' +
          '<span class="mono">' + esc(m.generatedAt || "Awaiting snapshot timestamp") + '</span>' +
        '</footer>' +
      '</section>'
    );
  }

  /* ------------------------------------------------------------------ 7d. Wave 61 v26.4.0 Wave 60 Live Stack Status (read-only)
     One card per Wave 60 live component, each read from its own read-only endpoint (GET /api/live/*, Wave 61 B8 #530/#531). Every
     answer carries status OK|UNKNOWN, a reason code and the source's age (age_s). A card reads, in order:
       1. its dedicated feed when it answers status OK (LIVE FEED, labelled with the endpoint and the source's age);
       2. an existing read-only feed covering part of it (/api/kill_status or the overview), only when the dedicated feed is UNKNOWN
          because its source does not exist yet (MISSING, NO_FANOUT_YET, ...). Labelled PARTIAL with both feeds named; never green;
       3. otherwise NO FEED / UNKNOWN with the reason and the age.
     A failed read (403, network error, a non-JSON answer) is NO FEED with the reason, never green. Fail closed throughout. The
     renderer never fetches: app.js hands it what it read. owner_detail is shown only to the owner and never read in viewer mode. */
  const LIVE_STACK_RAILS = Object.freeze([
    Object.freeze({ id: "mt5_bridge", stage: "Stage 4", title: "MT5 live bridge", pr: "#504 · #508",
      source: "apex/live/mt5_live_bridge_server.py · bridge heartbeat.json", endpoint: "/api/live/mt5_bridge", fallback: "",
      wants: "connected · deadman · last heartbeat · armed" }),
    Object.freeze({ id: "stage5_7", stage: "Stage 5–7", title: "Vol, prediction & DeFi executors", pr: "#513",
      source: "apex/live/stage5_7_live_executors.py · state/live/stage5_7_status.json", endpoint: "/api/live/stage5_7", fallback: "",
      wants: "per-rail state · RECONCILE_REQUIRED" }),
    Object.freeze({ id: "fleet_reconcile", stage: "Stage 1–7", title: "Fleet boot reconciler", pr: "#509",
      source: "apex/live/fleet_reconciler.py · fleet_reconcile_receipt.json", endpoint: "/api/live/fleet_reconcile", fallback: "/api/kill_status",
      wants: "FOREIGN_ORDER · ORPHAN_* · UNWIND_SKIPPED · slippage breaker" }),
    Object.freeze({ id: "ws_health", stage: "Market data", title: "Live WSS health", pr: "#506",
      source: "apex/live/live_ws_streams.py health_snapshot() · state/live/ws_health.json", endpoint: "/api/live/ws_health", fallback: "",
      wants: "per venue: connected · gapped streams · control errors · resyncs" }),
    Object.freeze({ id: "carry_fade", stage: "Stage 2", title: "Carry / fade live runner", pr: "#511",
      source: "apex/carry_exec/live_runner.py · state/paper/carry_live_status.json", endpoint: "/api/live/carry_runner", fallback: "/api/kill_status",
      wants: "mode · NETTING_DISABLED · HYPE leg held" }),
    Object.freeze({ id: "relay_fanout", stage: "Stage 1", title: "Multi-builder relay fanout", pr: "#507",
      source: "apex/live/onchain_relay_transports.py FanoutResult · state/live/relay_fanout.json", endpoint: "/api/live/relay_fanout", fallback: "/api/overview",
      wants: "per-builder status · latency_ms" }),
    Object.freeze({ id: "rust_kernels", stage: "Core", title: "Rust execution kernels", pr: "#514",
      source: "apex/core_bridge.py stage kernel status", endpoint: "/api/live/kernels", fallback: "/api/overview",
      wants: "native vs twin per kernel · rebuild needed" }),
  ]);
  /* Reasons that mean "this source does not exist yet" (nothing has written it): the only case a partial fallback is shown. */
  const LIVE_STACK_NO_SOURCE = Object.freeze(["MISSING", "HEARTBEAT_MISSING", "NO_RAILS", "NO_HEALTH", "NO_CONNECTIONS", "NO_FANOUT_YET"]);
  const LIVE_STACK_READ_STALE_S = 180;      // a read this old (tab hidden, refresh stopped) no longer speaks for the source

  function _lsObj(v) { return v && typeof v === "object" && !Array.isArray(v) ? v : null; }
  function _lsTri(v) { return v === true ? true : (v === false ? false : null); }
  function _lsInt(v) { const n = toFinite(v, NaN); return Number.isFinite(n) ? Math.max(0, Math.round(n)) : null; }
  function _lsNum(v, dec) { const n = toFinite(v, NaN); return Number.isFinite(n) ? n.toFixed(dec) : null; }
  function _lsFin(v) { const n = toFinite(v, NaN); return Number.isFinite(n) ? n : null; }
  function _lsAgo(sec) {
    const n = toFinite(sec, NaN);
    if (!Number.isFinite(n) || n < 0) return null;
    if (n < 90) return Math.round(n) + " s ago";
    if (n < 5400) return Math.round(n / 60) + " min ago";
    return (n / 3600).toFixed(1) + " h ago";
  }
  function _lsTone(t) { return t === "ok" || t === "warn" || t === "bad" || t === "info" ? t : ""; }
  function _lsText(v, n) { return String(v === null || v === undefined ? "" : v).slice(0, n || 120); }
  function _lsList(v, n) { return Array.isArray(v) ? v.slice(0, n || 12).map(function (x) { return _lsText(x, 64); }) : []; }

  /* A failed read, classified from the message app.js keeps (api(): the server's error text or "HTTP <code>"). */
  function _lsReadError(err) {
    const msg = _lsText(err, 160);
    const kind = /\b403\b|forbidden|view-only|owner only|licen[cs]e/i.test(msg) ? "FORBIDDEN"
      : /\b401\b|unauthori[sz]ed/i.test(msg) ? "UNAUTHORIZED"
      : /failed to fetch|networkerror|network|load failed|timed? ?out|abort/i.test(msg) ? "NETWORK_ERROR"
      : /\bHTTP \d{3}\b/.test(msg) ? "HTTP_ERROR" : "READ_ERROR";
    return { kind: kind, msg: msg };
  }

  /* The dedicated feed's state: { kind: OK|UNKNOWN|ERROR|READING, reason, detail, age, staleAfter, readAge, body, noSource }.
     sources.live_feeds[id] is { body, read_age_s } or { err }, as app.js hands it; a bare payload at sources[id] is read as a body. */
  function _lsFeed(src, rail) {
    const lf = _lsObj(src.live_feeds);
    let ent = lf ? lf[rail.id] : undefined;
    if (ent === undefined && src[rail.id] !== undefined) ent = { body: src[rail.id] };
    const e = _lsObj(ent);
    const base = { kind: "READING", reason: "NOT_READ_YET", detail: "", age: null, staleAfter: null, readAge: null, body: null, noSource: false };
    if (!e) return base;
    const readAge = _lsFin(e.read_age_s);
    if (e.err !== undefined && e.err !== null && e.err !== false && e.err !== "") {
      const x = _lsReadError(e.err);
      return Object.assign(base, { kind: "ERROR", reason: x.kind, detail: x.msg, readAge: readAge });
    }
    if (e.body === undefined) return base;
    const b = _lsObj(e.body);
    if (!b) return Object.assign(base, { kind: "ERROR", reason: "BAD_PAYLOAD", readAge: readAge });
    const age = _lsFin(b.age_s), staleAfter = _lsFin(b.stale_after_s);   // relay_fanout: age_s is the newest record's age, not board_age_s
    const st = _lsText(b.status, 16).toUpperCase();
    let reason = st === "OK" ? "OK" : _lsText(b.reason || (st ? "STATUS_" + st : "NO_STATUS"), 80);
    let kind = st === "OK" ? "OK" : "UNKNOWN";
    if (kind === "OK" && age !== null && staleAfter !== null && age > staleAfter) { kind = "UNKNOWN"; reason = "STALE"; }
    if (kind === "OK" && readAge !== null && readAge > LIVE_STACK_READ_STALE_S) { kind = "UNKNOWN"; reason = "READ_STALE"; }
    return Object.assign(base, { kind: kind, reason: reason, age: age, staleAfter: staleAfter, readAge: readAge, body: b,
      noSource: kind === "UNKNOWN" && LIVE_STACK_NO_SOURCE.indexOf(reason) >= 0 });
  }

  /* A card model: { wiring: LIVE|PARTIAL|NO_FEED, state, tone, rows: [[label, value, tone]], flags: [[text, tone]], note,
     ownerRows (owner only), feed, sourceKind: dedicated|fallback|none, sourceLabel }. The *Live builders get an OK body only. */
  function _lsMt5Live(b) {
    const connected = _lsTri(b.connected);
    const armed = _lsTri(b.armed);
    const deadTrip = b.deadman_tripped === true || b.deadman_ok === false;
    const age = b.last_heartbeat_age_s !== undefined ? b.last_heartbeat_age_s : b.heartbeat_age_s;
    const flags = [];
    if (deadTrip) flags.push(["DEADMAN TRIPPED", "bad"]);
    if (b.halt === true) flags.push(["BRIDGE GLOBAL_HALT", "bad"]);
    if (b.ea_global_halt === true) flags.push(["EA GLOBAL_HALT", "bad"]);
    if (b.flatten === true) flags.push(["BRIDGE FLATTEN", "bad"]);
    if (connected === false) flags.push(["EA DISCONNECTED", armed ? "bad" : "warn"]);
    if (b.openings_blocked === true) flags.push(["OPENINGS BLOCKED", "warn"]);
    const halted = b.halt === true || b.ea_global_halt === true || b.flatten === true;
    const state = armed === true ? "ARMED" : (armed === false ? "DISARMED" : (connected === true ? "EA CONNECTED" : (connected === false ? "EA DISCONNECTED" : "UNKNOWN")));
    // Arming lives in the bridge process's environment: when the feed cannot see it (armed null) the card is never green.
    const tone = deadTrip || halted || (armed && connected === false) ? "bad" : (armed === true ? "warn" : (armed === false ? "ok" : (connected === true ? "info" : "warn")));
    return {
      state: state, tone: tone,
      rows: [["EA link", connected === true ? "connected" : (connected === false ? "disconnected" : "unknown"), connected === true ? "ok" : "warn"],
             ["Deadman", deadTrip ? "tripped" : (b.deadman_ok === true ? "holding" : "unknown"), deadTrip ? "bad" : (b.deadman_ok === true ? "ok" : "warn")],
             ["Last heartbeat", _lsAgo(age) || _lsText(b.last_heartbeat_utc || "–", 40), ""],
             ["Armed", armed === true ? "yes" : (armed === false ? "no" : "unknown (bridge process env)"), armed === true ? "warn" : (armed === false ? "" : "warn")]],
      flags: flags, note: "",
    };
  }
  function _lsMt5Owner(od) {
    const rows = [];
    if (od.trade_mode) rows.push(["Trade mode", _lsText(od.trade_mode, 16), ""]);
    if (od.open_positions !== undefined && od.open_positions !== null) rows.push(["Open positions", String(_lsInt(od.open_positions) === null ? "–" : _lsInt(od.open_positions)), ""]);
    return rows;
  }

  function _lsStage57Live(s) {
    const rails = Array.isArray(s.rails) ? s.rails : [];
    let recon = 0, armedN = 0;
    const rows = rails.slice(0, 12).map(function (r, i) {
      const o = _lsObj(r) || {};
      const st = _lsText(o.state || o.status || "UNKNOWN", 40).toUpperCase();
      const rr = o.reconcile_required === true || st.indexOf("RECONCILE_REQUIRED") >= 0;
      if (rr) recon += 1;
      if (o.armed === true) armedN += 1;
      return [_lsText(o.rail || o.id || ("rail " + (i + 1)), 64), rr ? st + " · RECONCILE_REQUIRED" : st, rr || st.indexOf("HALT") >= 0 || o.halted === true ? "bad" : (o.armed === true ? "warn" : "")];
    });
    const quiet = _lsList(s.not_reporting);
    const flags = recon ? [[recon + " RECONCILE_REQUIRED", "bad"]] : [];
    if (quiet.length) flags.push([quiet.length + " RAIL" + (quiet.length === 1 ? "" : "S") + " NOT REPORTING", "warn"]);
    if (quiet.length) rows.push(["Not reporting", quiet.join(", "), "warn"]);
    return { state: armedN ? armedN + " ARMED" : "DISARMED", tone: recon ? "bad" : (armedN || quiet.length ? "warn" : "ok"), rows: rows, flags: flags, note: "" };
  }

  function _lsReconcileLive(r) {
    const findings = Array.isArray(r.findings) ? r.findings : [];
    const counts = Object.create(null);
    for (let i = 0; i < findings.length; i++) {
      const f = _lsObj(findings[i]) || {};
      const code = String(f.code || f.kind || "UNKNOWN").toUpperCase().replace(/[^A-Z0-9_]/g, "").slice(0, 40) || "UNKNOWN";
      counts[code] = (counts[code] || 0) + 1;
    }
    const br = _lsObj(r.breaker) || {};
    const tripped = br.tripped === true || r.breaker_tripped === true;
    const keys = Object.keys(counts).sort();
    const halting = keys.filter(function (k) { return k === "FOREIGN_ORDER" || (k.indexOf("ORPHAN_") === 0 && k !== "ORPHAN_CANCELLED"); });
    const flags = keys.map(function (k) { return [k + " ×" + counts[k], halting.indexOf(k) >= 0 ? "bad" : (k === "UNWIND_SKIPPED" ? "warn" : "")]; });
    if (tripped) flags.unshift(["SLIPPAGE BREAKER TRIPPED", "bad"]);
    if (r.global_halt === true) flags.unshift(["GLOBAL_HALT", "bad"]);
    const railsHalted = _lsList(r.rails_halted);
    const total = _lsInt(r.findings_total);
    const bad = tripped || halting.length || r.global_halt === true || railsHalted.length;
    const rows = [["Last pass", _lsText(r.pass_kind || r.kind || "–", 32) + (r.at_utc ? " · " + _lsText(r.at_utc, 40) : ""), ""],
                  ["Findings", String(total !== null ? total : findings.length), findings.length ? "warn" : "ok"],
                  ["Slippage breaker", tripped ? "tripped" : (br.tripped === false ? "clear" : "unknown"), tripped ? "bad" : (br.tripped === false ? "ok" : "warn")]];
    if (r.verdict) rows.splice(1, 0, ["Verdict", _lsText(r.verdict, 32), ""]);
    if (railsHalted.length) rows.push(["Rails halted", railsHalted.join(", "), "bad"]);
    return { state: bad ? "RAIL HALT" : (keys.length ? "FINDINGS" : "CLEAN"), tone: bad ? "bad" : (keys.length ? "warn" : "ok"), rows: rows, flags: flags, note: "" };
  }
  function _lsReconcileOwner(od) {
    const sha = _lsText(od.receipt_sha256, 64);
    return /^[0-9a-f]{12,64}$/.test(sha) ? [["Receipt seal", sha.slice(0, 12) + "…", ""]] : [];
  }
  function _lsReconcileFallback(ks) {
    const s1 = _lsObj(ks && ks.stage1_runtime);
    const sum = s1 && _lsObj(s1.summary);
    if (!sum) return null;
    const pend = _lsInt(sum.pending_journal_total), corrupt = _lsInt(sum.pending_journal_corrupt), unk = _lsInt(sum.unknown_count);
    const flags = [];
    if (corrupt) flags.push([corrupt + " JOURNAL CORRUPT", "bad"]);
    if (pend) flags.push([pend + " PENDING (orphan input)", "warn"]);
    return {
      state: corrupt ? "ATTENTION" : (pend || unk ? "CHECK" : "NO PENDING"), tone: corrupt ? "bad" : (pend || unk ? "warn" : "ok"),
      rows: [["Stage 1 pending journals", pend === null ? "–" : String(pend), pend ? "warn" : ""],
             ["Corrupt journals", corrupt === null ? "–" : String(corrupt), corrupt ? "bad" : ""],
             ["Sleeves unknown", unk === null ? "–" : String(unk), unk ? "warn" : ""]],
      flags: flags, note: "Partial: the Stage 1 pre-send journals the reconciler checks, from /api/kill_status. No reconcile receipt has been written yet.",
    };
  }

  function _lsWsLive(h) {
    const venues = _lsObj(h.venues) || {};
    const names = Object.keys(venues).sort();
    let down = 0, gapped = 0, ctrl = 0;
    const rows = names.slice(0, 12).map(function (v) {
      const x = _lsObj(venues[v]) || {};
      const up = x.connected === true && x.stale === false;
      if (!up) down += 1;
      const g = _lsInt(x.gapped_streams) || 0, c = _lsInt(x.control_errors) || 0, rs = _lsInt(x.resyncs) || 0;
      gapped += g; ctrl += c;
      const conns = _lsInt(x.connections), connsUp = _lsInt(x.connections_up);
      const txt = (up ? "up" : (x.connected === true ? "stale" : "down")) +
        (conns !== null ? " · " + (connsUp === null ? "?" : connsUp) + "/" + conns + " conn" : "") +
        " · gaps " + g + " · ctrl err " + c + " · resyncs " + rs;
      return [_lsText(v, 40), txt, !up ? "bad" : (g || c ? "warn" : "ok")];
    });
    const unused = _lsList(h.unused_venues, 20);
    if (unused.length) rows.push(["Never connected", unused.length + " venue" + (unused.length === 1 ? "" : "s"), ""]);
    const flags = [];
    if (down) flags.push([down + " VENUE DOWN/STALE", "bad"]);
    if (gapped) flags.push([gapped + " GAPPED STREAMS", "warn"]);
    if (ctrl) flags.push([ctrl + " CONTROL ERRORS", "warn"]);
    return { state: !names.length ? "NO VENUES" : (down ? "DEGRADED" : "CONNECTED"), tone: !names.length ? "warn" : (down ? "bad" : (gapped || ctrl ? "warn" : "ok")), rows: rows, flags: flags, note: "" };
  }

  function _lsCarryLive(c) {
    const netOff = c.netting_disabled !== false;
    const frac = _lsNum(c.spot_held_frac, 2);
    const held = c.hype_leg_held === true || (frac !== null && Number(frac) > 0);
    const flags = [];
    if (netOff) flags.push(["NETTING_DISABLED", "info"]);
    if (held) flags.push(["HYPE LEG HELD", "warn"]);
    if (c.halt === true) flags.push(["HALT", "bad"]);
    if (c.flatten === true) flags.push(["FLATTEN", "bad"]);
    if (c.global_halt === true) flags.push(["GLOBAL_HALT", "bad"]);
    if (c.reduce_only === true) flags.push(["REDUCE ONLY", "warn"]);
    const rows = [["Mode", _lsText(c.mode || "–", 32), ""], ["Cross-strategy netting", netOff ? "off (NETTING_DISABLED)" : "on", netOff ? "" : "warn"],
                  ["HYPE spot leg", held ? "held" + (frac !== null ? " · " + frac : "") : (c.hype_leg_held === false ? "not held" : "unknown"), held ? "warn" : ""],
                  ["Sends orders", c.armed === true ? "yes" : (c.armed === false ? "no" : "unknown"), c.armed === true ? "warn" : (c.armed === false ? "" : "warn")]];
    const passes = _lsInt(c.passes);
    if (passes !== null) rows.push(["Passes", String(passes), ""]);
    const stop = c.halt === true || c.flatten === true || c.global_halt === true;
    return { state: _lsText(c.mode || "UNKNOWN", 32).toUpperCase(), tone: stop ? "bad" : (c.armed === true || c.armed !== false ? "warn" : "ok"), rows: rows, flags: flags, note: "" };
  }
  function _lsCarryOwner(od) {
    const rows = [];
    if (Array.isArray(od.blockers)) rows.push(["Blockers", String(od.blockers.length), od.blockers.length ? "warn" : ""]);
    if (Array.isArray(od.refused)) rows.push(["Refused", String(od.refused.length), od.refused.length ? "warn" : ""]);
    return rows;
  }
  function _lsCarryFallback(ks) {
    const ce = _lsObj(ks && ks.carry_exec);
    if (!ce) return null;
    const unknown = ce.fail_closed_unknown === true;
    const st = _lsText(ce.state || "unknown", 32).toUpperCase();
    const flags = [["NETTING_DISABLED (hard-off in #511)", "info"]];
    if (ce.halt_active === true) flags.push(["HALT ACTIVE", "bad"]);
    if (ce.flatten_active === true) flags.push(["FLATTEN ACTIVE", "bad"]);
    if (unknown) flags.push(["FAIL-CLOSED UNKNOWN", "warn"]);
    return {
      state: st, tone: unknown ? "warn" : (ce.halt_active || ce.flatten_active ? "bad" : (ce.armed === true ? "warn" : (st === "DISARMED" ? "ok" : "warn"))),
      rows: [["carry_exec kill path", st, ""], ["Armed (production)", ce.armed === true ? "yes" : (ce.armed === false ? "no" : "unknown"), ce.armed === true ? "warn" : ""],
             ["Runner mode · HYPE leg", "no runner status yet", "warn"]],
      flags: flags, note: "Partial: the carry_exec kill path (state/bn_hl_pair) from /api/kill_status. The #511 runner has not written its status yet.",
    };
  }

  function _lsRelayLive(f) {
    const builders = Array.isArray(f.builders) ? f.builders : [];
    let failed = 0;
    const rows = builders.slice(0, 12).map(function (b, i) {
      const o = _lsObj(b) || {};
      const st = _lsText(o.status || "unknown", 32).toUpperCase();
      const ok = st === "ACCEPTED" || st === "OK";
      if (!ok) failed += 1;
      const lat = _lsNum(o.latency_ms, 1);
      return [_lsText(o.builder || o.name || ("builder " + (i + 1)), 40), st + (lat !== null ? " · " + lat + " ms" : ""), ok ? "ok" : "warn"];
    });
    if (f.family) rows.unshift(["Bundle family", _lsText(f.family, 64), ""]);
    return { state: !builders.length ? "NO BUILDERS" : (failed ? failed + " NOT ACCEPTED" : "ALL ACCEPTED"), tone: !builders.length || failed ? "warn" : "ok", rows: rows, flags: [], note: "" };
  }
  function _lsRelayFallback(intel) {
    const sol = _lsObj(intel && intel.solana_speed_stack);
    const p50 = sol && _lsNum(sol.relay_p50_ms, 1), p95 = sol && _lsNum(sol.relay_p95_ms, 1), p99 = sol && _lsNum(sol.relay_p99_ms, 1);
    if (!sol || (p50 === null && p95 === null && p99 === null)) return null;
    return {
      state: "AGGREGATE ONLY", tone: "info",
      rows: [["Solana relay p50", p50 === null ? "–" : p50 + " ms", ""], ["Solana relay p95", p95 === null ? "–" : p95 + " ms", ""], ["Solana relay p99", p99 === null ? "–" : p99 + " ms", ""]],
      flags: [["PER-BUILDER NOT PUBLISHED", ""]],
      note: "Partial: Solana relay latency aggregate from the intel summary (/api/overview). No fanout has been recorded on the relay board yet.",
    };
  }

  function _lsKernelsLive(k) {
    const km = _lsObj(k.kernels) || {};
    const names = Object.keys(km).sort();
    let twin = 0;
    const rows = names.slice(0, 16).map(function (n) {
      const st = _lsText(km[n] || "unknown", 24).toLowerCase();
      const native = st === "native" || st === "rust";
      if (!native) twin += 1;
      return [_lsText(n, 64), native ? "native" : (st === "twin" || st === "python" ? "twin" : st), native ? "ok" : "warn"];
    });
    const groupTwins = Array.isArray(k.twin_kernels) ? k.twin_kernels.length : null;
    if (k.rust_built !== undefined) rows.push(["Wheel built", k.rust_built === true ? "yes" : "no", k.rust_built === true ? "ok" : "warn"]);
    if (groupTwins !== null) rows.push(["Twins, all groups", String(groupTwins), groupTwins ? "warn" : "ok"]);
    const rebuild = k.rebuild_needed !== false || twin > 0 || !names.length;
    const flags = [];
    if (rebuild) flags.push(["REBUILD: python -m apex.rust_build", "warn"]);
    if (k.wheel_older_than_source === true) flags.push(["WHEEL OLDER THAN SOURCE", "warn"]);
    return { state: rebuild ? "REBUILD NEEDED" : "NATIVE", tone: rebuild ? "warn" : "ok", rows: rows, flags: flags, note: "" };
  }
  function _lsKernelsFallback(intel) {
    const fl = _lsObj(intel && intel.fleet_live_audit);
    const rh = fl && _lsObj(fl.rust_hot_path);
    if (!rh) return null;
    const all = _lsObj(rh.all_kernels) || _lsObj(rh.kernels) || {};
    let native = 0, twin = 0, other = 0;
    Object.keys(all).forEach(function (n) {
      const st = String(all[n] || "").toLowerCase();
      if (st === "rust") native += 1; else if (st === "python") twin += 1; else other += 1;
    });
    const total = _lsInt(rh.total_kernels_count);
    const built = _lsTri(rh.rust_built);
    const rebuild = built !== true || twin > 0;
    const flags = [];
    if (rebuild) flags.push(["REBUILD: python -m apex.rust_build", "warn"]);
    flags.push(["#514 STAGE 1–7 KERNELS NOT REPORTED", ""]);
    return {
      state: rebuild ? "REBUILD NEEDED" : "NATIVE", tone: rebuild ? "warn" : "ok",
      rows: [["Wheel built", built === true ? "yes" : (built === false ? "no" : "unknown"), built === true ? "ok" : "warn"],
             ["Native (Rust)", String(native) + (total !== null ? " of " + total : ""), native ? "ok" : ""],
             ["Python twin", String(twin), twin ? "warn" : ""],
             ["Disabled / unknown", String(other), other ? "warn" : ""]],
      flags: flags,
      note: "Partial: Stage 1 speed-stack and AMM kernels from fleet_live_audit (/api/overview). The six Wave 60 kernels are not reported by this feed.",
    };
  }

  /* What an UNKNOWN answer still says (viewer-safe keys only): shown on the NO FEED card next to the reason. */
  function _lsUnknownDetail(id, b) {
    const rows = [], flags = [];
    if (!b) return { rows: rows, flags: flags };
    if (id === "mt5_bridge" && b.deadman_tripped === true) flags.push(["DEADMAN TRIPPED · OPENINGS REFUSED", "warn"]);
    if (id === "mt5_bridge" && b.halt === true) flags.push(["BRIDGE GLOBAL_HALT", "bad"]);
    if (id === "fleet_reconcile" && b.last_at_utc) rows.push(["Last receipt", _lsText(b.last_at_utc, 40), ""]);
    if (id === "ws_health") {
      const stale = _lsList(b.stale_venues), unused = _lsList(b.unused_venues, 20);
      if (stale.length) rows.push(["Stale venues", stale.join(", "), "warn"]);
      if (unused.length) rows.push(["Never connected", unused.length + " venue" + (unused.length === 1 ? "" : "s"), ""]);
    }
    if ((id === "stage5_7" || id === "ws_health") && Array.isArray(b.errored) && b.errored.length) rows.push(["Faulted sections", _lsList(b.errored).join(", "), "warn"]);
    if (id === "relay_fanout" && b.family) rows.push(["Bundle family", _lsText(b.family, 64), ""]);
    return { rows: rows, flags: flags };
  }

  const LIVE_STACK_BUILDERS = Object.freeze({
    mt5_bridge: { live: _lsMt5Live, owner: _lsMt5Owner, fallback: null },
    stage5_7: { live: _lsStage57Live, owner: null, fallback: null },
    fleet_reconcile: { live: _lsReconcileLive, owner: _lsReconcileOwner, fallback: function (ks) { return _lsReconcileFallback(ks); } },
    ws_health: { live: _lsWsLive, owner: null, fallback: null },
    carry_fade: { live: _lsCarryLive, owner: _lsCarryOwner, fallback: function (ks) { return _lsCarryFallback(ks); } },
    relay_fanout: { live: _lsRelayLive, owner: null, fallback: function (ks, intel) { return _lsRelayFallback(intel); } },
    rust_kernels: { live: _lsKernelsLive, owner: null, fallback: function (ks, intel) { return _lsKernelsFallback(intel); } },
  });

  function _lsAgeLabel(id) { return id === "relay_fanout" ? "Last fanout record" : "Source age"; }

  function _lsCard(rail, feed, ks, intel, viewer) {
    const B = LIVE_STACK_BUILDERS[rail.id];
    const ageRow = [_lsAgeLabel(rail.id), _lsAgo(feed.age) || "–", feed.age !== null && feed.staleAfter !== null && feed.age > feed.staleAfter ? "warn" : ""];
    if (feed.kind === "OK") {
      let m;
      try { m = B.live(feed.body); } catch (e) { m = null; }
      if (m) {
        m.rows = m.rows.concat([ageRow]);
        const od = viewer ? null : _lsObj(feed.body.owner_detail);
        let ownerRows = [];
        if (od && B.owner) { try { ownerRows = B.owner(od); } catch (e) { ownerRows = []; } }
        return Object.assign(m, { wiring: "LIVE", ownerRows: ownerRows, feed: feed, sourceKind: "dedicated", sourceLabel: rail.endpoint });
      }
      feed = Object.assign({}, feed, { kind: "UNKNOWN", reason: "BAD_PAYLOAD", noSource: false });
    }
    if (feed.kind === "UNKNOWN" && feed.noSource && B.fallback) {
      const fb = B.fallback(ks, intel);
      if (fb) {
        // The dedicated feed is UNKNOWN, so the card is never green whatever the partial feed says.
        fb.tone = fb.tone === "ok" ? "info" : fb.tone;
        fb.flags = [["DEDICATED FEED UNKNOWN · " + feed.reason, "warn"]].concat(fb.flags);
        return Object.assign(fb, { wiring: "PARTIAL", ownerRows: [], feed: feed, sourceKind: "fallback", sourceLabel: rail.fallback });
      }
    }
    const extra = feed.kind === "UNKNOWN" ? _lsUnknownDetail(rail.id, feed.body) : { rows: [], flags: [] };
    const reading = feed.kind === "READING";
    const rows = reading ? [] : [["Reason", feed.reason + (feed.detail && feed.detail !== feed.reason ? " · " + feed.detail : ""), feed.noSource ? "" : "warn"], ageRow].concat(extra.rows);
    const note = reading ? "Reading " + rail.endpoint + "…"
      : feed.kind === "ERROR" ? "The read of " + rail.endpoint + " failed; nothing on this card is current."
      : feed.noSource ? "Nothing has written this source yet (" + rail.wants + ")."
      : "The source exists but is not current or not readable, so its last answer is not shown.";
    return {
      wiring: "NO_FEED", state: reading ? "READING…" : (feed.kind === "ERROR" ? "NO FEED" : "UNKNOWN"),
      tone: reading || feed.noSource ? "" : "warn", rows: rows, flags: extra.flags, note: note, ownerRows: [],
      feed: feed, sourceKind: "none", sourceLabel: "",
    };
  }

  function normalizeLiveStack(sources, opts) {
    const src = _lsObj(sources) || {};
    const o = _lsObj(opts) || {};
    const viewer = o.viewer === true;
    const ks = _lsObj(src.kill_status);
    const intel = _lsObj(src.intel_summary);
    const cards = LIVE_STACK_RAILS.map(function (r) { return Object.assign({ rail: r }, _lsCard(r, _lsFeed(src, r), ks, intel, viewer)); });
    const tally = { LIVE: 0, PARTIAL: 0, NO_FEED: 0 };
    cards.forEach(function (c) { tally[c.wiring] = (tally[c.wiring] || 0) + 1; });

    const mn = _lsObj(src.mainnet);
    const kmn = ks && _lsObj(ks.mainnet);
    const uni = ks && _lsObj(ks.unified);
    const armed = mn && typeof mn.armed === "boolean" ? mn.armed : (kmn && typeof kmn.armed === "boolean" ? kmn.armed : null);
    const halt = kmn && _lsObj(kmn.halt) ? _lsTri(kmn.halt.active) : null;
    const flatten = kmn && _lsObj(kmn.flatten) ? _lsTri(kmn.flatten.active) : null;
    return {
      cards: cards,
      tally: tally,
      viewer: viewer,
      killStatus: src.kill_status === undefined ? "reading" : (ks ? "ok" : "unavailable"),
      armed: armed,
      halt: halt,
      flatten: flatten,
      globalHalt: uni ? _lsTri(uni.global_halt_active) : null,
      severity: uni ? String(uni.overall_severity || "unknown").toLowerCase() : null,
      unknownTargets: uni && Array.isArray(uni.unknown_targets) ? uni.unknown_targets.length : 0,
      asOf: ks ? String(ks.as_of_utc || ks.at || "") : "",
      notLive: cards.filter(function (c) { return c.wiring !== "LIVE"; }).map(function (c) { return c.rail.endpoint; }),
    };
  }

  function renderLiveStackStatus(sources, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const esc = escapeHtml;
    if (String(o.edition || "").toLowerCase() === "terminal") {
      return '<div class="small muted v23-firewalled" data-live-stack="1" data-live-stack-firewalled="true">The live stack status is an internal desk view and is not included in APEX TERMINAL.</div>';
    }
    const m = normalizeLiveStack(sources, o);
    const pill = function (text, tone, attr) {
      return '<span class="pill ' + _lsTone(tone) + '"' + (attr ? " " + attr : "") + ">" + esc(text) + "</span>";
    };
    const posture = [];
    posture.push(pill(m.armed === true ? "MAINNET ARMED" : (m.armed === false ? "MAINNET DISARMED" : "MAINNET UNKNOWN"),
      m.armed === true ? "bad" : (m.armed === false ? "ok" : "warn"), 'data-live-stack-pill="mainnet"'));
    if (m.killStatus === "ok") {
      posture.push(pill(m.halt === true ? "HALT ACTIVE" : (m.halt === false ? "HALT CLEAR" : "HALT UNKNOWN"), m.halt === true ? "bad" : (m.halt === false ? "" : "warn"), 'data-live-stack-pill="halt"'));
      posture.push(pill(m.flatten === true ? "FLATTEN ACTIVE" : (m.flatten === false ? "FLATTEN CLEAR" : "FLATTEN UNKNOWN"), m.flatten === true ? "bad" : (m.flatten === false ? "" : "warn"), 'data-live-stack-pill="flatten"'));
      posture.push(pill(m.globalHalt === true ? "GLOBAL_HALT ACTIVE" : (m.globalHalt === false ? "GLOBAL_HALT CLEAR" : "GLOBAL_HALT UNKNOWN"), m.globalHalt === true ? "bad" : (m.globalHalt === false ? "" : "warn"), 'data-live-stack-pill="global-halt"'));
      posture.push(pill("KILL PATH " + String(m.severity || "unknown").toUpperCase() + (m.unknownTargets ? " · " + m.unknownTargets + " UNKNOWN" : ""),
        m.severity === "ok" ? "ok" : (m.severity === "critical" ? "bad" : "warn"), 'data-live-stack-pill="severity"'));
    } else {
      posture.push(pill(m.killStatus === "reading" ? "KILL STATUS READING…" : "KILL STATUS UNAVAILABLE", "warn", 'data-live-stack-pill="kill-status"'));
    }
    posture.push(pill(m.tally.LIVE + " live · " + m.tally.PARTIAL + " partial · " + m.tally.NO_FEED + " no feed", m.tally.LIVE === 7 ? "ok" : "warn", 'data-live-stack-pill="wiring"'));

    const wiringLabel = { LIVE: "LIVE FEED", PARTIAL: "PARTIAL", NO_FEED: "NO FEED" };
    const wiringTone = { LIVE: "ok", PARTIAL: "info", NO_FEED: "" };
    const rowsBlock = function (rows, attr) {
      return rows.length
        ? '<dl class="lsk-rows"' + (attr ? " " + attr : "") + ">" + rows.map(function (row) {
            return '<div class="lsk-row"><dt>' + esc(row[0]) + '</dt><dd class="mono' + (row[2] ? " lsk-t-" + _lsTone(row[2]) : "") + '">' + esc(row[1]) + "</dd></div>";
          }).join("") + "</dl>"
        : "";
    };
    const cardsHtml = m.cards.map(function (c) {
      const r = c.rail, f = c.feed;
      const flagsHtml = c.flags.length
        ? '<div class="lsk-flags">' + c.flags.map(function (fl) { return '<span class="lsk-flag' + (fl[1] ? " lsk-t-" + _lsTone(fl[1]) : "") + '">' + esc(fl[0]) + "</span>"; }).join("") + "</div>"
        : "";
      const ownerHtml = m.viewer ? "" : rowsBlock(c.ownerRows || [], 'data-live-stack-owner="1"');
      const dedicated = "<code>" + esc(r.endpoint) + "</code> " + esc(f.kind === "OK" ? "OK" : (f.kind + (f.reason && f.kind !== "READING" ? " · " + f.reason : ""))) +
        (f.age !== null && f.kind !== "READING" ? " · " + esc((r.id === "relay_fanout" ? "record " : "source ") + (_lsAgo(f.age) || "age unknown")) : "") +
        (f.readAge !== null && f.kind !== "READING" ? '<span class="soft"> · read ' + esc(_lsAgo(f.readAge) || "–") + "</span>" : "");
      const feedHtml = '<div class="lsk-wire small" data-live-stack-feed-line="1">' +
        (c.sourceKind === "dedicated" ? '<span class="muted">Feed</span> ' + dedicated
          : c.sourceKind === "fallback" ? '<span class="muted">Showing</span> <code>' + esc(c.sourceLabel) + "</code> (partial) · " + '<span class="muted">dedicated</span> ' + dedicated
          : '<span class="muted">Dedicated feed</span> ' + dedicated) +
        "</div>";
      return (
        '<article class="lsk-card' + (c.tone === "bad" ? " is-alert" : (c.tone === "warn" ? " is-warn" : "")) + (c.wiring === "NO_FEED" ? " is-unwired" : "") + '" ' +
        'data-live-stack-card="' + esc(r.id) + '" data-live-stack-wiring="' + esc(c.wiring) + '" data-live-stack-state="' + esc(c.state) + '" ' +
        'data-live-stack-source="' + esc(c.sourceKind) + '" data-live-stack-feed="' + esc(f.kind) + '" data-live-stack-reason="' + esc(f.reason) + '" ' +
        'data-live-stack-tone="' + esc(_lsTone(c.tone) || "none") + '">' +
          '<div class="lsk-head"><div class="lsk-title-wrap"><span class="lsk-stage">' + esc(r.stage) + " · " + esc(r.pr) + "</span>" +
            '<h3 class="lsk-title">' + esc(r.title) + "</h3></div>" +
            '<div class="lsk-pills">' + pill(c.state, c.tone, 'data-live-stack-state-pill="1"') + pill(wiringLabel[c.wiring], wiringTone[c.wiring], 'data-live-stack-wiring-pill="1"') + "</div></div>" +
          rowsBlock(c.rows) + ownerHtml + flagsHtml +
          (c.note ? '<p class="lsk-note small muted">' + esc(c.note) + "</p>" : "") +
          feedHtml +
          '<div class="lsk-src small soft mono">' + esc(r.source) + "</div>" +
        "</article>"
      );
    }).join("");

    return (
      '<section class="wow-hero lsk-panel" data-live-stack="1" tabindex="-1" data-live-stack-kill="' + esc(m.killStatus) + '" data-live-stack-viewer="' + (m.viewer ? "true" : "false") + '" ' +
      'data-live-stack-armed="' + (m.armed === true ? "true" : (m.armed === false ? "false" : "unknown")) + '" aria-label="Wave 60 live stack status">' +
        '<header class="lsk-header"><div class="lsk-header-title">' +
          '<div class="wow-card-title">' + ICONS.layers + "<span>Live stack · Wave 60 go-live state</span></div>" +
          '<p class="small soft lsk-subtitle">Every Wave 60 live component, each from its own read-only /api/live feed. Read-only: nothing on this panel arms, cancels or sends. LIVE FEED is the component\'s own status; PARTIAL means its source has not been written yet and an existing feed covers part of it; NO FEED means the source is missing, stale or unreadable, shown with the reason and age and never green.</p>' +
        '</div><div class="lsk-posture" data-live-stack-posture="1">' + posture.join("") + "</div></header>" +
        '<div class="lsk-grid" data-live-stack-grid="1">' + cardsHtml + "</div>" +
        '<footer class="lsk-footer small muted"><span>Read-only · zero order authority · never auto-arms</span>' +
          '<span class="mono">' + esc(m.asOf ? "kill status " + m.asOf : "kill status not read yet") + "</span></footer>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 8. Public Export (Browser + globalThis + CJS) */
  const ApexWarRoom = {
    THEME_PRESETS: THEME_PRESETS,
    PROVENANCE_TIERS: PROVENANCE_TIERS,
    GAS_FLOOR_CHAINS: GAS_FLOOR_CHAINS,
    STAGE1_CONTRACTS: STAGE1_CONTRACTS,
    ADVISORY_LOCK_TEXT: ADVISORY_LOCK_TEXT,
    OWNER_SIGNOFF_SEAL_TEXT: OWNER_SIGNOFF_SEAL_TEXT,
    escapeHtml: escapeHtml,
    resolveTheme: resolveTheme,
    classifyProvenanceTier: classifyProvenanceTier,
    renderProvenanceBadgeHtml: renderProvenanceBadgeHtml,
    normalizeWaterfall: normalizeWaterfall,
    normalizeClusters: normalizeClusters,
    normalizeStage1Fleet: normalizeStage1Fleet,
    renderPnlWaterfall: renderPnlWaterfall,
    renderLiquidationMagnetBar: renderLiquidationMagnetBar,
    renderAiCouncilRoom: renderAiCouncilRoom,
    renderGoLiveMissionControl: renderGoLiveMissionControl,
    renderRiskExecutiveGlanceStrip: renderRiskExecutiveGlanceStrip,
    classifyRiskSignal: classifyRiskSignal,
    renderProfitWaterfallGasWatchdogHtml: renderProfitWaterfallGasWatchdogHtml,
    renderStage1FleetCommand: renderStage1FleetCommand,
    LIVE_STACK_RAILS: LIVE_STACK_RAILS,
    LIVE_STACK_NO_SOURCE: LIVE_STACK_NO_SOURCE,
    normalizeLiveStack: normalizeLiveStack,
    renderLiveStackStatus: renderLiveStackStatus,
    exportProfitWaterfallJson: exportProfitWaterfallJson,
    exportProfitWaterfallCsv: exportProfitWaterfallCsv,
  };

  if (typeof window !== "undefined" && window) {
    window.ApexWarRoom = ApexWarRoom;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexWarRoom = ApexWarRoom;
  }
  if (root && typeof root === "object") {
    root.ApexWarRoom = ApexWarRoom;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexWarRoom;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
