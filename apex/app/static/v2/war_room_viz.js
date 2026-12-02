/* APEX Terminal Frontier UI #4 — War-Room Visualizations (window.ApexWarRoom).
   Includes:
     1. renderPnlWaterfall(canvas, waterfall, opts)         — HiDPI Canvas 8-Component PnL Attribution Bridge
     2. renderLiquidationMagnetBar(canvas, clusters, opts)  — HiDPI Canvas Liquidation-Cluster Magnet Ladder
     3. renderAiCouncilRoom(council, opts)                  — Escaped HTML Multi-Model AI Council War-Room
     4. renderGoLiveMissionControl(report, opts)            — Escaped HTML Go-Live 10-Gate Mission Control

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

  /* ------------------------------------------------------------------ 8. Public Export (Browser + globalThis + CJS) */
  const ApexWarRoom = {
    THEME_PRESETS: THEME_PRESETS,
    PROVENANCE_TIERS: PROVENANCE_TIERS,
    GAS_FLOOR_CHAINS: GAS_FLOOR_CHAINS,
    ADVISORY_LOCK_TEXT: ADVISORY_LOCK_TEXT,
    OWNER_SIGNOFF_SEAL_TEXT: OWNER_SIGNOFF_SEAL_TEXT,
    escapeHtml: escapeHtml,
    resolveTheme: resolveTheme,
    classifyProvenanceTier: classifyProvenanceTier,
    renderProvenanceBadgeHtml: renderProvenanceBadgeHtml,
    normalizeWaterfall: normalizeWaterfall,
    normalizeClusters: normalizeClusters,
    renderPnlWaterfall: renderPnlWaterfall,
    renderLiquidationMagnetBar: renderLiquidationMagnetBar,
    renderAiCouncilRoom: renderAiCouncilRoom,
    renderGoLiveMissionControl: renderGoLiveMissionControl,
    renderRiskExecutiveGlanceStrip: renderRiskExecutiveGlanceStrip,
    classifyRiskSignal: classifyRiskSignal,
    renderProfitWaterfallGasWatchdogHtml: renderProfitWaterfallGasWatchdogHtml,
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
