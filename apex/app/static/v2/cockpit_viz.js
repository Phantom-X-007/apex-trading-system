/* APEX Terminal — Interactive Canvas Visual Intelligence Cockpit.
   Institutional Bloomberg x TradingView x Palantir x F1 Telemetry renderers.
   Zero dependencies, 100% CSP 'self' compliant, zero external URLs, zero network calls,
   zero inline event handlers, full devicePixelRatio HiDPI crispness, works in browser & Node VM. */
(function (root) {
  "use strict";

  const THEME = {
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
    cyan: "#38e8d6",
    down: "#ff8a94",
    danger: "#ff4f5e",
    warn: "#ffcf70",
    amber: "#ffb224",
    info: "#9cc3ff",
    violet: "#c08cff",
    okBg: "#1d2a0c",
    warnBg: "#2a2410",
    badBg: "#2a1013",
    infoBg: "#0f1a2a",
    mutedBg: "#1a1d19",
    fontSans: '"Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
    fontMono: '"JetBrains Mono", "Cascadia Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    fontNum: '"Archivo", "Bahnschrift", "DIN Alternate", "Inter", system-ui, sans-serif',
  };

  const DEFAULT_CRISES = [
    { id: "black_thursday", label: "Black Thursday (2020)", survival_pct: 94.8, impact_pct: -5.2 },
    { id: "luna", label: "LUNA Collapse (2022)", survival_pct: 96.4, impact_pct: -3.6 },
    { id: "ftx", label: "FTX Contagion (2022)", survival_pct: 93.1, impact_pct: -6.9 },
    { id: "yen_carry", label: "Yen Carry Unwind (2024)", survival_pct: 97.2, impact_pct: -2.8 },
    { id: "hl_adl", label: "HL ADL Cascade", survival_pct: 95.5, impact_pct: -4.5 },
  ];

  const DEFAULT_GLOSSARY = [
    {
      term: "Gross Leverage",
      plain_english: "Total size of all long and short positions divided by equity. 1.5x means $1.50 exposed per $1.00 of capital.",
    },
    {
      term: "Net Exposure",
      plain_english: "Long exposure minus short exposure. Near 0% means the book is market-neutral and insulated from broad price swings.",
    },
    {
      term: "Margin Utilization",
      plain_english: "Percentage of account collateral currently committed to open trades. Under 50% keeps a wide liquidation buffer.",
    },
    {
      term: "Annualized Carry",
      plain_english: "Projected yearly income from perpetual funding and basis spreads if current rates persist.",
    },
    {
      term: "Max Drawdown",
      plain_english: "Largest peak-to-trough drop in account value over the window. Smaller numbers signal tighter risk control.",
    },
    {
      term: "Sharpe Ratio",
      plain_english: "Return earned per unit of volatility. Above 1.0 is strong; above 2.0 is institutional top decile.",
    },
    {
      term: "VaR 95% / 99%",
      plain_english: "Estimated worst 1-day loss exceeded only 5% or 1% of trading days under historical market conditions.",
    },
    {
      term: "OBI & VPIN",
      plain_english: "Order-Book Imbalance tracks bid vs ask pressure; VPIN flags toxic informed order flow before sudden moves.",
    },
  ];

  /* ------------------------------------------------------------------ pure safety & format helpers */
  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function toNum(v, fallback) {
    if (v === null || v === undefined || v === "" || typeof v === "boolean") return fallback;
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function clamp(v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v);
  }

  function safeText(v, maxLen) {
    const s = String(v === null || v === undefined ? "" : v).replace(/[\u0000-\u001f\u007f]/g, " ");
    if (maxLen && s.length > maxLen) return s.slice(0, Math.max(1, maxLen - 1)) + "…";
    return s;
  }

  function escapeHtml(v) {
    return String(v === null || v === undefined ? "" : v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;")
      .replace(/`/g, "&#96;");
  }

  function fmtNum(v, digits) {
    if (!isFiniteNum(v)) return "--";
    return v.toFixed(digits === undefined ? 1 : digits);
  }

  function fmtSignedPct(v, digits) {
    if (!isFiniteNum(v)) return "--";
    const d = digits === undefined ? 1 : digits;
    return (v > 0 ? "+" : "") + v.toFixed(d) + "%";
  }

  function fmtPx(v) {
    if (!isFiniteNum(v)) return "--";
    const a = Math.abs(v);
    const d = a >= 1000 ? 2 : a >= 10 ? 3 : a >= 1 ? 4 : 5;
    return "$" + v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function fmtUsdCompact(v) {
    if (!isFiniteNum(v)) return "--";
    const a = Math.abs(v);
    const sign = v < 0 ? "-" : "";
    if (a >= 1e9) return sign + "$" + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return sign + "$" + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e3) return sign + "$" + (a / 1e3).toFixed(a >= 1e5 ? 0 : 1) + "k";
    return sign + "$" + a.toFixed(0);
  }

  function resolveTheme(el, overrides) {
    const t = Object.assign({}, THEME);
    if (typeof root.getComputedStyle === "function" && el && (el.nodeType === 1 || typeof el.getBoundingClientRect === "function")) {
      try {
        const cs = root.getComputedStyle(el);
        if (cs && typeof cs.getPropertyValue === "function") {
          const pick = function (prop, fallback) {
            const v = cs.getPropertyValue(prop);
            return v && v.trim() ? v.trim() : fallback;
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
          t.cyan = pick("--cyan", t.cyan);
          t.down = pick("--down", t.down);
          t.danger = pick("--danger", t.danger);
          t.warn = pick("--warn", t.warn);
          t.amber = pick("--amber", t.amber);
          t.info = pick("--info", t.info);
          t.violet = pick("--halt", t.violet);
          t.okBg = pick("--ok-bg", t.okBg);
          t.warnBg = pick("--warn-bg", t.warnBg);
          t.badBg = pick("--bad-bg", t.badBg);
          t.infoBg = pick("--info-bg", t.infoBg);
          t.mutedBg = pick("--muted-bg", t.mutedBg);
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

  function tokenColor(token, T) {
    const map = {
      acid: T.acid,
      cyan: T.cyan,
      info: T.info,
      warn: T.warn,
      amber: T.amber,
      down: T.down,
      danger: T.danger,
      violet: T.violet,
      soft: T.soft,
      muted: T.muted,
    };
    return map[token] || (typeof token === "string" && token.startsWith("#") ? token : T.acid);
  }

  function statusColor(status, T) {
    const s = String(status || "").toUpperCase();
    if (s === "LIVE") return T.acid;
    if (s === "PAPER" || s === "TESTNET") return T.cyan;
    if (s === "SHADOW") return T.info;
    if (s === "SIM_READY" || s === "SIM") return T.warn;
    if (s === "DISCOVERED") return T.violet;
    if (s === "PAUSED" || s === "HALTED") return T.down;
    return T.muted;
  }

  function marginColor(pct, T) {
    if (pct >= 75) return T.danger;
    if (pct >= 50) return T.warn;
    return T.acid;
  }

  function spreadColor(spreadPct, T) {
    if (spreadPct >= 14) return T.acid;
    if (spreadPct >= 7) return T.cyan;
    return T.info;
  }

  function hexToRgba(hex, alpha) {
    if (typeof hex !== "string" || !hex.startsWith("#")) return "rgba(214, 251, 62, " + alpha + ")";
    const clean = hex.slice(1);
    const full = clean.length === 3
      ? clean[0] + clean[0] + clean[1] + clean[1] + clean[2] + clean[2]
      : clean;
    if (full.length !== 6) return "rgba(214, 251, 62, " + alpha + ")";
    const r = parseInt(full.slice(0, 2), 16);
    const g = parseInt(full.slice(2, 4), 16);
    const b = parseInt(full.slice(4, 6), 16);
    if (!Number.isFinite(r) || !Number.isFinite(g) || !Number.isFinite(b)) {
      return "rgba(214, 251, 62, " + alpha + ")";
    }
    return "rgba(" + r + ", " + g + ", " + b + ", " + alpha + ")";
  }

  /* ------------------------------------------------------------------ safe Canvas 2D primitives */
  function safeSetDash(ctx, segs) {
    if (ctx && typeof ctx.setLineDash === "function") {
      ctx.setLineDash(segs);
    }
  }

  function textWidth(ctx, str) {
    if (ctx && typeof ctx.measureText === "function") {
      const m = ctx.measureText(str);
      if (m && isFiniteNum(m.width)) return m.width;
    }
    return String(str || "").length * 6.8;
  }

  function safeRadialFill(ctx, x0, y0, r0, x1, y1, r1, stops, fallbackColor) {
    if (ctx && typeof ctx.createRadialGradient === "function") {
      const grad = ctx.createRadialGradient(x0, y0, r0, x1, y1, r1);
      for (let i = 0; i < stops.length; i++) {
        grad.addColorStop(stops[i][0], stops[i][1]);
      }
      return grad;
    }
    return fallbackColor;
  }

  function safeLinearFill(ctx, x0, y0, x1, y1, stops, fallbackColor) {
    if (ctx && typeof ctx.createLinearGradient === "function") {
      const grad = ctx.createLinearGradient(x0, y0, x1, y1);
      for (let i = 0; i < stops.length; i++) {
        grad.addColorStop(stops[i][0], stops[i][1]);
      }
      return grad;
    }
    return fallbackColor;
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

  function drawPill(ctx, cx, cy, label, fg, bg, border, font) {
    ctx.save();
    ctx.font = font;
    const tw = textWidth(ctx, label);
    const pw = tw + 14;
    const ph = 18;
    roundRectPath(ctx, cx - pw / 2, cy - ph / 2, pw, ph, 9);
    ctx.fillStyle = bg;
    ctx.fill();
    if (border) {
      ctx.strokeStyle = border;
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.fillStyle = fg;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(label, cx, cy + 0.5);
    ctx.restore();
    return { width: pw, height: ph };
  }

  function drawEmptyState(ctx, W, H, title, subtitle, T) {
    ctx.save();
    ctx.fillStyle = T.bg;
    ctx.fillRect(0, 0, W, H);

    /* Subtle tactical reticle */
    const cx = W / 2;
    const cy = H / 2 - 8;
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    safeSetDash(ctx, [4, 4]);
    ctx.beginPath();
    ctx.arc(cx, cy, Math.min(W, H) * 0.18, 0, Math.PI * 2);
    ctx.stroke();
    safeSetDash(ctx, []);

    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = "600 13px " + T.fontSans;
    ctx.fillStyle = T.soft;
    ctx.fillText(safeText(title, 80), cx, cy - 4);
    if (subtitle) {
      ctx.font = "500 11.5px " + T.fontMono;
      ctx.fillStyle = T.muted;
      ctx.fillText(safeText(subtitle, 96), cx, cy + 16);
    }
    ctx.restore();
  }

  function syncHiDpiCanvas(canvas, defaultW, defaultH, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    let w = toNum(o.width, NaN);
    let h = toNum(o.height, NaN);
    if (typeof canvas.getBoundingClientRect === "function") {
      try {
        const rect = canvas.getBoundingClientRect();
        if (!isFiniteNum(w) && rect && rect.width > 0) w = rect.width;
        if (!isFiniteNum(h) && rect && rect.height > 0) h = rect.height;
      } catch (e) {
        /* ignore synthetic rect failures */
      }
    }
    if (!isFiniteNum(w) || w <= 0) w = toNum(canvas.width, defaultW);
    if (!isFiniteNum(h) || h <= 0) h = toNum(canvas.height, defaultH);
    w = Math.max(260, Math.round(w));
    h = Math.max(180, Math.round(h));

    const rawDpr = toNum(o.dpr, toNum(root.devicePixelRatio, 1));
    const dpr = clamp(rawDpr || 1, 1, 3);
    const pxW = Math.round(w * dpr);
    const pxH = Math.round(h * dpr);
    if (canvas.width !== pxW) canvas.width = pxW;
    if (canvas.height !== pxH) canvas.height = pxH;
    if (canvas.style && typeof canvas.style === "object") {
      canvas.style.width = w + "px";
      canvas.style.height = h + "px";
    }
    const ctx = canvas.getContext("2d");
    if (ctx && typeof ctx.setTransform === "function") {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    return { ctx: ctx, width: w, height: h, dpr: dpr };
  }

  function createCanvasLifecycle(canvas, defaultW, defaultH, opts, drawFn, hitFn) {
    if (!canvas || typeof canvas.getContext !== "function") {
      return {
        update: function () {},
        setHover: function () {},
        redraw: function () {},
        getState: function () { return { mounted: false }; },
        destroy: function () {},
      };
    }

    const state = {
      data: null,
      hover: null,
      width: defaultW,
      height: defaultH,
      layout: null,
      destroyed: false,
    };

    function redraw() {
      if (state.destroyed) return;
      const prep = syncHiDpiCanvas(canvas, defaultW, defaultH, opts);
      if (!prep.ctx) return;
      state.width = prep.width;
      state.height = prep.height;
      const theme = resolveTheme(canvas, opts && opts.theme);
      state.layout = drawFn(prep.ctx, prep.width, prep.height, state.data, state.hover, theme, opts || {});
    }

    function onPointerMove(ev) {
      if (state.destroyed || !ev) return;
      let rect = { left: 0, top: 0 };
      if (typeof canvas.getBoundingClientRect === "function") {
        rect = canvas.getBoundingClientRect() || rect;
      }
      const x = toNum(ev.clientX, 0) - toNum(rect.left, 0);
      const y = toNum(ev.clientY, 0) - toNum(rect.top, 0);
      const nextHover = typeof hitFn === "function" ? hitFn(state.layout, x, y) : { x: x, y: y };
      state.hover = nextHover;
      redraw();
    }

    function onPointerLeave() {
      if (state.destroyed) return;
      state.hover = null;
      redraw();
    }

    let resizeObserver = null;
    if (typeof canvas.addEventListener === "function") {
      canvas.addEventListener("pointermove", onPointerMove);
      canvas.addEventListener("mousemove", onPointerMove);
      canvas.addEventListener("pointerleave", onPointerLeave);
      canvas.addEventListener("mouseleave", onPointerLeave);
    }
    if (typeof root.ResizeObserver === "function") {
      try {
        resizeObserver = new root.ResizeObserver(function () {
          redraw();
        });
        resizeObserver.observe(canvas);
      } catch (e) {
        resizeObserver = null;
      }
    }

    return {
      _setInitial: function (initialData) {
        state.data = initialData;
        redraw();
      },
      update: function (nextData) {
        state.data = nextData;
        redraw();
      },
      setHover: function (hoverTarget) {
        if (hoverTarget && typeof hoverTarget === "object" && isFiniteNum(hoverTarget.x) && isFiniteNum(hoverTarget.y) && typeof hitFn === "function") {
          state.hover = hitFn(state.layout, hoverTarget.x, hoverTarget.y) || hoverTarget;
        } else {
          state.hover = hoverTarget === undefined ? null : hoverTarget;
        }
        redraw();
      },
      redraw: redraw,
      getState: function () {
        return {
          mounted: !state.destroyed,
          width: state.width,
          height: state.height,
          hover: state.hover,
          layout: state.layout,
        };
      },
      destroy: function () {
        state.destroyed = true;
        if (typeof canvas.removeEventListener === "function") {
          canvas.removeEventListener("pointermove", onPointerMove);
          canvas.removeEventListener("mousemove", onPointerMove);
          canvas.removeEventListener("pointerleave", onPointerLeave);
          canvas.removeEventListener("mouseleave", onPointerLeave);
        }
        if (resizeObserver && typeof resizeObserver.disconnect === "function") {
          resizeObserver.disconnect();
        }
      },
    };
  }

  /* ================================================================== 1. VENUE CONSTELLATION */
  function drawVenueConstellation(ctx, W, H, data, hover, T) {
    ctx.save();
    ctx.clearRect(0, 0, W, H);

    const rawNodes = data && Array.isArray(data.nodes) ? data.nodes : [];
    const rawEdges = data && Array.isArray(data.edges) ? data.edges : [];
    if (!rawNodes.length) {
      drawEmptyState(ctx, W, H, "Venue constellation offline", "Pass build_venue_constellation() data to visualize routing", T);
      ctx.restore();
      return { nodes: [], edges: [], hub: null };
    }

    /* Deep obsidian radar backdrop */
    ctx.fillStyle = safeRadialFill(
      ctx,
      W * 0.5,
      H * 0.52,
      12,
      W * 0.5,
      H * 0.52,
      Math.max(W, H) * 0.72,
      [
        [0, "#101610"],
        [0.48, "#0a0d0a"],
        [1, T.bg],
      ],
      T.bg
    );
    ctx.fillRect(0, 0, W, H);

    /* Subtle tactical border & header */
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    ctx.strokeRect(0.5, 0.5, W - 1, H - 1);

    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    ctx.fillText("MULTI-VENUE CONSTELLATION · ARBITRAGE ROUTING", 16, 20);

    const hubData = data.hub || rawNodes.find(function (n) { return n && n.is_hub; }) || rawNodes[0];
    const spokes = rawNodes.filter(function (n) { return n && n.id !== hubData.id && !n.is_hub; });

    /* Status count ribbon top-right */
    if (W >= 480) {
      const summary = data.summary || {};
      const liveN = toNum(summary.live_count, spokes.filter(function (n) { return n.status === "LIVE"; }).length);
      const paperN = toNum(summary.paper_count, spokes.filter(function (n) { return n.status === "PAPER"; }).length);
      const shadowN = toNum(summary.shadow_count, spokes.filter(function (n) { return n.status === "SHADOW"; }).length);
      const badgeTxt = liveN + " LIVE · " + paperN + " PAPER · " + shadowN + " SHADOW";
      ctx.textAlign = "right";
      ctx.font = "600 10px " + T.fontMono;
      ctx.fillStyle = T.cyan;
      ctx.fillText(badgeTxt, W - 16, 20);
    }

    const cx = W * 0.5;
    const cy = H * 0.54;
    const rx = Math.max(96, Math.min(W * 0.37, 290));
    const ry = Math.max(76, Math.min(H * 0.34, 178));

    /* Concentric radar orbital rings & subtle axis ticks */
    ctx.save();
    for (let ring = 1; ring <= 3; ring++) {
      const scale = ring / 3;
      ctx.beginPath();
      if (typeof ctx.ellipse === "function") {
        ctx.ellipse(cx, cy, rx * scale, ry * scale, 0, 0, Math.PI * 2);
      } else {
        ctx.arc(cx, cy, Math.min(rx, ry) * scale, 0, Math.PI * 2);
      }
      ctx.strokeStyle = ring === 3 ? "rgba(56, 232, 214, 0.14)" : "rgba(255, 255, 255, 0.05)";
      safeSetDash(ctx, ring === 2 ? [3, 5] : []);
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    safeSetDash(ctx, []);
    ctx.restore();

    /* Compute node screen coordinates */
    const positioned = [];
    const byId = {};
    const hubRadius = clamp(Math.min(W, H) * 0.085, 30, 42);
    const hubPos = {
      id: String(hubData.id || "apex_core"),
      x: cx,
      y: cy,
      r: hubRadius,
      node: hubData,
    };
    positioned.push(hubPos);
    byId[hubPos.id] = hubPos;

    const nodeRadius = clamp(Math.min(W, H) * 0.048, 17, 24);
    for (let i = 0; i < spokes.length; i++) {
      const ang = -Math.PI / 2 + (i * Math.PI * 2) / Math.max(1, spokes.length);
      const nx = cx + Math.cos(ang) * rx;
      const ny = cy + Math.sin(ang) * ry;
      const item = {
        id: String(spokes[i].id || ("v_" + i)),
        x: nx,
        y: ny,
        r: nodeRadius,
        angle: ang,
        node: spokes[i],
      };
      positioned.push(item);
      byId[item.id] = item;
    }

    const hoveredId = typeof hover === "string"
      ? hover
      : (hover && typeof hover === "object" && hover.id ? String(hover.id) : null);

    /* Spokes from core hub to every orbital venue */
    for (let i = 1; i < positioned.length; i++) {
      const p = positioned[i];
      const stCol = statusColor(p.node.status, T);
      const isFocus = !hoveredId || hoveredId === p.id || hoveredId === hubPos.id;
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(p.x, p.y);
      ctx.strokeStyle = hexToRgba(stCol, isFocus ? 0.24 : 0.08);
      ctx.lineWidth = isFocus ? 1.25 : 1;
      if (p.node.status === "SIM_READY" || p.node.status === "DISCOVERED") {
        safeSetDash(ctx, [4, 4]);
      }
      ctx.stroke();
      safeSetDash(ctx, []);
      ctx.restore();
    }

    /* Directed curved arbitrage flow beams */
    const edgeLayouts = [];
    for (let i = 0; i < rawEdges.length; i++) {
      const e = rawEdges[i];
      if (!e) continue;
      const src = byId[String(e.source || "")];
      const dst = byId[String(e.target || "")];
      if (!src || !dst || src.id === dst.id) continue;

      const spread = Math.max(0, toNum(e.spread_ann_pct, 0));
      const col = spreadColor(spread, T);
      const mx = (src.x + dst.x) * 0.5;
      const my = (src.y + dst.y) * 0.5;
      /* Pull control point slightly toward the center core for sleek orbital arcs */
      const cpx = mx + (cx - mx) * 0.42;
      const cpy = my + (cy - my) * 0.42;

      const isEdgeFocus = !hoveredId || hoveredId === src.id || hoveredId === dst.id;
      const lw = clamp(1.3 + spread / 9.0, 1.3, 3.6);

      /* Outer soft glow stroke */
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(src.x, src.y);
      ctx.quadraticCurveTo(cpx, cpy, dst.x, dst.y);
      ctx.strokeStyle = hexToRgba(col, isEdgeFocus ? 0.22 : 0.05);
      ctx.lineWidth = lw + 4;
      ctx.stroke();

      /* Core beam stroke */
      ctx.beginPath();
      ctx.moveTo(src.x, src.y);
      ctx.quadraticCurveTo(cpx, cpy, dst.x, dst.y);
      ctx.strokeStyle = hexToRgba(col, isEdgeFocus ? 0.88 : 0.16);
      ctx.lineWidth = lw;
      ctx.stroke();

      /* Directional arrowhead positioned at t = 0.72 along quadratic Bezier */
      const t = 0.72;
      const omt = 1 - t;
      const ax = omt * omt * src.x + 2 * omt * t * cpx + t * t * dst.x;
      const ay = omt * omt * src.y + 2 * omt * t * cpy + t * t * dst.y;
      const dx = 2 * omt * (cpx - src.x) + 2 * t * (dst.x - cpx);
      const dy = 2 * omt * (cpy - src.y) + 2 * t * (dst.y - cpy);
      const heading = Math.atan2(dy, dx);
      const headLen = 7.5;
      ctx.beginPath();
      ctx.moveTo(ax, ay);
      ctx.lineTo(ax - headLen * Math.cos(heading - 0.45), ay - headLen * Math.sin(heading - 0.45));
      ctx.lineTo(ax - headLen * Math.cos(heading + 0.45), ay - headLen * Math.sin(heading + 0.45));
      ctx.closePath();
      ctx.fillStyle = hexToRgba(col, isEdgeFocus ? 0.95 : 0.2);
      ctx.fill();

      /* Mid-curve spread micro-badge for top 3 or focused beams */
      const bx = 0.25 * src.x + 0.5 * cpx + 0.25 * dst.x;
      const by = 0.25 * src.y + 0.5 * cpy + 0.25 * dst.y;
      if ((i < 3 || (hoveredId && isEdgeFocus)) && spread > 0) {
        drawPill(
          ctx,
          bx,
          by,
          "+" + spread.toFixed(1) + "%",
          col,
          "rgba(6, 7, 6, 0.88)",
          hexToRgba(col, 0.55),
          "700 9.5px " + T.fontMono
        );
      }
      ctx.restore();

      edgeLayouts.push({ source: src.id, target: dst.id, bx: bx, by: by, edge: e });
    }

    /* Draw glowing APEX / Intafaced Core Hub */
    ctx.save();
    const hubHalo = safeRadialFill(
      ctx,
      cx,
      cy,
      hubRadius * 0.4,
      cx,
      cy,
      hubRadius * 2.1,
      [
        [0, "rgba(214, 251, 62, 0.34)"],
        [0.5, "rgba(56, 232, 214, 0.14)"],
        [1, "rgba(6, 7, 6, 0.0)"],
      ],
      "rgba(214, 251, 62, 0.14)"
    );
    ctx.beginPath();
    ctx.arc(cx, cy, hubRadius * 2.0, 0, Math.PI * 2);
    ctx.fillStyle = hubHalo;
    ctx.fill();

    /* Core obsidian body */
    ctx.beginPath();
    ctx.arc(cx, cy, hubRadius, 0, Math.PI * 2);
    ctx.fillStyle = T.card;
    ctx.fill();
    ctx.strokeStyle = hoveredId === hubPos.id ? T.acid : T.cyan;
    ctx.lineWidth = hoveredId === hubPos.id ? 2.5 : 1.8;
    ctx.stroke();

    /* Core aggregate margin arc */
    const coreMargin = clamp(toNum(hubData.margin_util_pct, 0), 0, 100);
    ctx.beginPath();
    ctx.arc(cx, cy, hubRadius + 5, -Math.PI / 2, -Math.PI / 2 + (Math.PI * 2 * coreMargin) / 100);
    ctx.strokeStyle = marginColor(coreMargin, T);
    ctx.lineWidth = 3;
    ctx.stroke();

    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = "700 13px " + T.fontNum;
    ctx.fillStyle = T.acid;
    ctx.fillText("APEX", cx, cy - 8);
    ctx.font = "600 8.5px " + T.fontMono;
    ctx.fillStyle = T.text2;
    ctx.fillText("INTAFACED", cx, cy + 5);
    ctx.fillStyle = T.cyan;
    ctx.fillText("CORE", cx, cy + 16);
    ctx.restore();

    /* Draw orbital venue nodes */
    for (let i = 1; i < positioned.length; i++) {
      const p = positioned[i];
      const n = p.node;
      const stCol = statusColor(n.status, T);
      const isHovered = hoveredId === p.id;
      const dim = hoveredId && hoveredId !== p.id && hoveredId !== hubPos.id;
      const util = clamp(toNum(n.margin_util_pct, 0), 0, 100);
      const lat = toNum(n.latency_ms, NaN);
      const fund = toNum(n.best_funding_ann_pct, NaN);

      ctx.save();
      ctx.globalAlpha = dim ? 0.42 : 1.0;

      /* Subtle outer halo when live or hovered */
      if (isHovered || n.status === "LIVE") {
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r + (isHovered ? 12 : 8), 0, Math.PI * 2);
        ctx.fillStyle = hexToRgba(stCol, isHovered ? 0.22 : 0.10);
        ctx.fill();
      }

      /* Margin-utilization circular track + arc */
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r + 4, 0, Math.PI * 2);
      ctx.strokeStyle = T.line;
      ctx.lineWidth = 2.5;
      ctx.stroke();

      if (util > 0) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r + 4, -Math.PI / 2, -Math.PI / 2 + (Math.PI * 2 * util) / 100);
        ctx.strokeStyle = marginColor(util, T);
        ctx.lineWidth = 2.5;
        ctx.stroke();
      }

      /* Node circle */
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fillStyle = T.raise;
      ctx.fill();
      ctx.strokeStyle = isHovered ? T.acid : stCol;
      ctx.lineWidth = isHovered ? 2.4 : 1.5;
      ctx.stroke();

      /* Short venue code inside node */
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.font = "700 10.5px " + T.fontMono;
      ctx.fillStyle = T.text;
      ctx.fillText(safeText(n.short_label || String(n.label || "").slice(0, 4).toUpperCase(), 6), p.x, p.y - 2);

      /* Annualized funding micro-readout inside node */
      if (isFiniteNum(fund)) {
        ctx.font = "600 8.5px " + T.fontMono;
        ctx.fillStyle = fund >= 0 ? T.acid : T.down;
        ctx.fillText((fund >= 0 ? "+" : "") + fund.toFixed(0) + "%", p.x, p.y + 9);
      }

      /* Label & latency/status micro-pill placed radially outward to prevent overlap */
      const cosA = Math.cos(p.angle);
      const sinA = Math.sin(p.angle);
      const labelOffY = sinA < -0.5 ? -(p.r + 22) : (p.r + 18);
      const labelOffX = Math.abs(cosA) > 0.72 ? (cosA > 0 ? 12 : -12) : 0;
      const lx = clamp(p.x + labelOffX, 58, W - 58);
      const ly = clamp(p.y + labelOffY, 40, H - 24);

      ctx.font = "600 11px " + T.fontSans;
      ctx.fillStyle = isHovered ? T.acid : T.text;
      ctx.fillText(safeText(n.label || p.id, 22), lx, ly);

      const metaPill = (isFiniteNum(lat) ? Math.round(lat) + "ms · " : "") + safeText(n.status || "SHADOW", 12);
      drawPill(
        ctx,
        lx,
        ly + 14,
        metaPill,
        stCol,
        "rgba(13, 15, 13, 0.90)",
        hexToRgba(stCol, 0.42),
        "600 9px " + T.fontMono
      );

      ctx.restore();
    }

    /* Interactive Hover Tooltip Card */
    if (hoveredId && byId[hoveredId]) {
      const target = byId[hoveredId];
      const n = target.node;
      const tipW = Math.min(274, W - 24);
      const tipH = 92;
      let tx = target.x + target.r + 16;
      if (tx + tipW > W - 10) tx = target.x - target.r - tipW - 16;
      tx = clamp(tx, 12, W - tipW - 12);
      const ty = clamp(target.y - tipH / 2, 34, H - tipH - 12);

      ctx.save();
      roundRectPath(ctx, tx, ty, tipW, tipH, 10);
      ctx.fillStyle = "rgba(11, 14, 11, 0.95)";
      ctx.fill();
      ctx.strokeStyle = statusColor(n.status, T);
      ctx.lineWidth = 1.2;
      ctx.stroke();

      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.font = "700 12px " + T.fontSans;
      ctx.fillStyle = T.text;
      ctx.fillText(safeText(n.label || n.id, 30), tx + 12, ty + 10);

      ctx.textAlign = "right";
      ctx.font = "700 10px " + T.fontMono;
      ctx.fillStyle = statusColor(n.status, T);
      ctx.fillText(safeText(n.status || "ACTIVE", 12), tx + tipW - 12, ty + 12);

      ctx.textAlign = "left";
      ctx.font = "500 10.5px " + T.fontMono;
      ctx.fillStyle = T.text2;
      const statsLine =
        "LAT " + fmtNum(toNum(n.latency_ms, NaN), 0) + "ms  ·  " +
        "MGN " + fmtNum(toNum(n.margin_util_pct, NaN), 1) + "%  ·  " +
        "FND " + fmtSignedPct(toNum(n.best_funding_ann_pct, NaN), 1);
      ctx.fillText(statsLine, tx + 12, ty + 32);

      ctx.font = "400 10.5px " + T.fontSans;
      ctx.fillStyle = T.soft;
      const desc = safeText(n.plain_english || n.role || "", 82);
      const midSplit = desc.length > 42 ? desc.lastIndexOf(" ", 42) : -1;
      if (midSplit > 0) {
        ctx.fillText(desc.slice(0, midSplit), tx + 12, ty + 52);
        ctx.fillText(desc.slice(midSplit + 1), tx + 12, ty + 68);
      } else {
        ctx.fillText(desc, tx + 12, ty + 54);
      }
      ctx.restore();
    }

    ctx.restore();
    return { nodes: positioned, edges: edgeLayouts, hub: hubPos };
  }

  function hitVenueConstellation(layout, x, y) {
    if (!layout || !Array.isArray(layout.nodes)) return null;
    for (let i = layout.nodes.length - 1; i >= 0; i--) {
      const p = layout.nodes[i];
      const dx = x - p.x;
      const dy = y - p.y;
      const hitR = p.r + 10;
      if (dx * dx + dy * dy <= hitR * hitR) {
        return { id: p.id, x: p.x, y: p.y };
      }
    }
    return null;
  }

  function renderVenueConstellation(canvas, data, opts) {
    const ctrl = createCanvasLifecycle(canvas, 760, 420, opts, drawVenueConstellation, hitVenueConstellation);
    ctrl._setInitial(data);
    return {
      update: ctrl.update,
      setHover: ctrl.setHover,
      redraw: ctrl.redraw,
      getState: ctrl.getState,
      destroy: ctrl.destroy,
    };
  }

  /* ================================================================== 2. RISK GAUGE DIAL */
  function drawGaugeArc(ctx, cx, cy, r, startA, endA, pct, width, trackCol, fillCol) {
    ctx.save();
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.arc(cx, cy, r, startA, endA);
    ctx.strokeStyle = trackCol;
    ctx.lineWidth = width;
    ctx.stroke();

    const frac = clamp(pct, 0, 1);
    if (frac > 0.002) {
      const activeEnd = startA + (endA - startA) * frac;
      ctx.beginPath();
      ctx.arc(cx, cy, r, startA, activeEnd);
      ctx.strokeStyle = fillCol;
      ctx.lineWidth = width;
      ctx.stroke();

      /* Glowing telemetry cap dot */
      const ex = cx + Math.cos(activeEnd) * r;
      const ey = cy + Math.sin(activeEnd) * r;
      ctx.beginPath();
      ctx.arc(ex, ey, width * 0.55, 0, Math.PI * 2);
      ctx.fillStyle = "#ffffff";
      ctx.fill();
    }
    ctx.restore();
  }

  function drawRiskGaugeDial(ctx, W, H, data, hover, T, opts) {
    ctx.save();
    ctx.clearRect(0, 0, W, H);

    if (!data || typeof data !== "object" || Object.keys(data).length === 0) {
      drawEmptyState(ctx, W, H, "No risk telemetry available", "Provide leverage, margin, VaR, and crisis scenarios", T);
      ctx.restore();
      return { crises: [] };
    }

    ctx.fillStyle = T.bg;
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    ctx.strokeRect(0.5, 0.5, W - 1, H - 1);

    /* Header */
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    ctx.fillText("RISK TELEMETRY COCKPIT · LEVERAGE / VAR / CRISIS SURVIVAL", 16, 20);

    const progress = clamp(toNum(opts && opts.progress, 1), 0.05, 1);
    const maxLev = Math.max(1, toNum(data.max_leverage, 5.0));
    const gross = Math.max(0, toNum(data.gross, toNum(data.gross_leverage, 0)));
    const net = toNum(data.net, toNum(data.net_exposure, 0));
    let marginPct = toNum(data.margin_util_pct, NaN);
    if (!isFiniteNum(marginPct)) {
      const rawM = toNum(data.margin_util, 0);
      marginPct = rawM <= 1 && rawM >= 0 ? rawM * 100 : rawM;
    }
    marginPct = clamp(marginPct, 0, 100);

    const var95 = Math.abs(toNum(data.var_95_pct, toNum(data.var_95, 1.8) * (Math.abs(toNum(data.var_95, 1.8)) <= 0.5 ? 100 : 1)));
    const var99 = Math.max(var95, Math.abs(toNum(data.var_99_pct, toNum(data.var_99, 3.4) * (Math.abs(toNum(data.var_99, 3.4)) <= 0.5 ? 100 : 1))));

    const stacked = W < 540;
    const dialW = stacked ? W - 24 : Math.floor(W * 0.43);
    const dialCx = stacked ? W * 0.5 : dialW * 0.52;
    const dialCy = stacked ? 132 : H * 0.56;
    const outerR = clamp(Math.min(dialW * 0.36, (stacked ? 170 : H - 64) * 0.42), 54, 96);
    const innerR = outerR - 17;

    const startA = Math.PI * 0.78;
    const endA = Math.PI * 2.22;
    const spanA = endA - startA;

    /* Risk Zone Color Ring (Green / Amber / Crimson) outside outer arc */
    const zones = [
      { from: 0.0, to: 0.45, color: hexToRgba(T.acid, 0.35) },
      { from: 0.45, to: 0.72, color: hexToRgba(T.warn, 0.40) },
      { from: 0.72, to: 1.0, color: hexToRgba(T.danger, 0.45) },
    ];
    for (let i = 0; i < zones.length; i++) {
      ctx.beginPath();
      ctx.arc(dialCx, dialCy, outerR + 10, startA + spanA * zones[i].from, startA + spanA * zones[i].to);
      ctx.strokeStyle = zones[i].color;
      ctx.lineWidth = 3;
      ctx.stroke();
    }

    /* Radial precision ticks */
    for (let t = 0; t <= 10; t++) {
      const a = startA + (spanA * t) / 10;
      const major = t % 2 === 0;
      const r0 = outerR + (major ? 14 : 13);
      const r1 = outerR + (major ? 20 : 16);
      ctx.beginPath();
      ctx.moveTo(dialCx + Math.cos(a) * r0, dialCy + Math.sin(a) * r0);
      ctx.lineTo(dialCx + Math.cos(a) * r1, dialCy + Math.sin(a) * r1);
      ctx.strokeStyle = major ? T.muted : T.line;
      ctx.lineWidth = 1;
      ctx.stroke();
    }

    const levFrac = clamp((gross / maxLev) * progress, 0, 1);
    const levCol = gross >= maxLev * 0.72 ? T.danger : (gross >= maxLev * 0.45 ? T.warn : T.acid);
    drawGaugeArc(ctx, dialCx, dialCy, outerR, startA, endA, levFrac, 9, T.line, levCol);

    const mgnFrac = clamp((marginPct / 100) * progress, 0, 1);
    const mgnCol = marginPct >= 75 ? T.danger : (marginPct >= 50 ? T.warn : T.cyan);
    drawGaugeArc(ctx, dialCx, dialCy, innerR, startA, endA, mgnFrac, 7, T.line, mgnCol);

    /* Center Dial Readouts */
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.font = "700 24px " + T.fontNum;
    ctx.fillStyle = levCol;
    ctx.fillText(gross.toFixed(2) + "x", dialCx, dialCy - 10);

    ctx.font = "600 9.5px " + T.fontMono;
    ctx.fillStyle = T.muted;
    ctx.fillText("GROSS LEVERAGE", dialCx, dialCy + 10);

    ctx.font = "700 11px " + T.fontMono;
    ctx.fillStyle = mgnCol;
    ctx.fillText("MGN " + marginPct.toFixed(1) + "%", dialCx, dialCy + 28);

    const netPct = Math.abs(net) <= 2 ? net * 100 : net;
    drawPill(
      ctx,
      dialCx,
      dialCy + outerR * 0.78,
      "NET " + fmtSignedPct(netPct, 1),
      Math.abs(netPct) <= 20 ? T.acid : T.warn,
      T.raise,
      T.edge,
      "600 10px " + T.fontMono
    );

    /* Right Panel: VaR 95% / 99% Tail Risk Bar + Crisis Survival Bars */
    const rx = stacked ? 18 : dialW + 14;
    const rw = stacked ? W - 36 : W - rx - 18;
    const varTop = stacked ? 256 : 44;

    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    ctx.fillText("DAILY TAIL RISK (VaR 95% / 99%)", rx, varTop);

    ctx.textAlign = "right";
    ctx.fillStyle = T.text;
    ctx.fillText("-" + var95.toFixed(2) + "% / -" + var99.toFixed(2) + "%", rx + rw, varTop);

    const barY = varTop + 14;
    const barH = 14;
    const varScale = Math.max(8, Math.ceil(var99 * 1.4));

    roundRectPath(ctx, rx, barY, rw, barH, 6);
    ctx.fillStyle = T.raise;
    ctx.fill();
    ctx.strokeStyle = T.edge;
    ctx.lineWidth = 1;
    ctx.stroke();

    /* VaR 99% crimson fill */
    const w99 = clamp((var99 / varScale) * progress, 0, 1) * rw;
    if (w99 > 2) {
      roundRectPath(ctx, rx, barY, w99, barH, 6);
      ctx.fillStyle = hexToRgba(T.danger, 0.52);
      ctx.fill();
    }

    /* VaR 95% amber fill */
    const w95 = clamp((var95 / varScale) * progress, 0, 1) * rw;
    if (w95 > 2) {
      roundRectPath(ctx, rx, barY, w95, barH, 6);
      ctx.fillStyle = hexToRgba(T.warn, 0.85);
      ctx.fill();
    }

    /* Tick markers */
    ctx.fillStyle = T.warn;
    ctx.fillRect(rx + w95 - 1, barY - 3, 2, barH + 6);
    ctx.fillStyle = T.danger;
    ctx.fillRect(rx + w99 - 1, barY - 3, 2, barH + 6);

    ctx.font = "500 9.5px " + T.fontMono;
    ctx.textAlign = "left";
    ctx.fillStyle = T.muted;
    ctx.fillText("0%", rx, barY + barH + 11);
    ctx.textAlign = "right";
    ctx.fillText("-" + varScale + "% Limit", rx + rw, barY + barH + 11);

    /* Crisis Survival Bars */
    const crisesRaw = Array.isArray(data.crises) && data.crises.length
      ? data.crises
      : (Array.isArray(data.stress_scenarios) && data.stress_scenarios.length ? data.stress_scenarios : DEFAULT_CRISES);

    const crisisTop = barY + barH + 30;
    ctx.textAlign = "left";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    ctx.fillText("CRISIS SURVIVAL STRESS SUITE", rx, crisisTop);

    const rowGap = 28;
    const crisisLayouts = [];
    for (let i = 0; i < crisesRaw.length; i++) {
      const c = crisesRaw[i] || {};
      const ryRow = crisisTop + 18 + i * rowGap;
      if (ryRow + 18 > H - 8) break;

      let surv = toNum(c.survival_pct, NaN);
      let impact = toNum(c.impact_pct, NaN);
      if (!isFiniteNum(surv) && isFiniteNum(impact)) {
        surv = clamp(100 - Math.abs(impact), 0, 100);
      } else if (isFiniteNum(surv) && !isFiniteNum(impact)) {
        impact = -(100 - surv);
      }
      if (!isFiniteNum(surv)) {
        surv = 95.0;
        impact = -5.0;
      }
      surv = clamp(surv, 0, 100);
      const col = surv >= 92 ? T.acid : (surv >= 82 ? T.warn : T.danger);
      const isHov = hover && hover.id === (c.id || c.label || ("c_" + i));

      ctx.font = (isHov ? "700 " : "500 ") + "11px " + T.fontSans;
      ctx.textAlign = "left";
      ctx.fillStyle = isHov ? T.text : T.text2;
      ctx.fillText(safeText(c.label || c.name || ("Scenario " + (i + 1)), 28), rx, ryRow);

      ctx.font = "600 10.5px " + T.fontMono;
      ctx.textAlign = "right";
      ctx.fillStyle = col;
      ctx.fillText(surv.toFixed(1) + "% (" + fmtSignedPct(impact, 1) + ")", rx + rw, ryRow);

      const trackY = ryRow + 9;
      const trackH = 7;
      roundRectPath(ctx, rx, trackY, rw, trackH, 3.5);
      ctx.fillStyle = T.line;
      ctx.fill();

      const fillW = clamp((surv / 100) * progress, 0, 1) * rw;
      if (fillW > 2) {
        roundRectPath(ctx, rx, trackY, fillW, trackH, 3.5);
        ctx.fillStyle = col;
        ctx.fill();
      }

      crisisLayouts.push({
        id: c.id || c.label || ("c_" + i),
        x: rx,
        y: ryRow - 8,
        w: rw,
        h: rowGap - 2,
        scenario: c,
      });
    }

    ctx.restore();
    return { crises: crisisLayouts };
  }

  function hitRiskGauge(layout, x, y) {
    if (!layout || !Array.isArray(layout.crises)) return null;
    for (let i = 0; i < layout.crises.length; i++) {
      const b = layout.crises[i];
      if (x >= b.x && x <= b.x + b.w && y >= b.y && y <= b.y + b.h) {
        return { id: b.id, x: x, y: y };
      }
    }
    return null;
  }

  function renderRiskGaugeDial(canvas, data, opts) {
    const o = Object.assign({}, opts || {});
    let rafId = null;
    const ctrl = createCanvasLifecycle(canvas, 680, 310, o, drawRiskGaugeDial, hitRiskGauge);

    function cancelAnim() {
      if (rafId !== null && typeof root.cancelAnimationFrame === "function") {
        root.cancelAnimationFrame(rafId);
      }
      rafId = null;
    }

    function shouldAnimate() {
      if (!o.animate || typeof root.requestAnimationFrame !== "function") return false;
      if (typeof root.matchMedia === "function") {
        try {
          if (root.matchMedia("(prefers-reduced-motion: reduce)").matches) return false;
        } catch (e) {
          /* ignore synthetic matchMedia errors */
        }
      }
      return true;
    }

    function runWithAnimation(nextData) {
      cancelAnim();
      if (!shouldAnimate()) {
        o.progress = isFiniteNum(opts && opts.progress) ? opts.progress : 1;
        ctrl.update(nextData);
        return;
      }
      const durationMs = Math.max(120, toNum(o.durationMs, 420));
      const startTs = typeof Date.now === "function" ? Date.now() : 0;
      o.progress = 0.08;
      ctrl.update(nextData);
      function step() {
        const now = typeof Date.now === "function" ? Date.now() : durationMs;
        const raw = clamp((now - startTs) / durationMs, 0, 1);
        /* Cubic ease-out for crisp telemetry needle & survival bar sweep */
        o.progress = 1 - Math.pow(1 - raw, 3);
        ctrl.redraw();
        if (raw < 1 && ctrl.getState().mounted) {
          rafId = root.requestAnimationFrame(step);
        } else {
          rafId = null;
          o.progress = 1;
        }
      }
      rafId = root.requestAnimationFrame(step);
    }

    runWithAnimation(data);
    return {
      update: runWithAnimation,
      setHover: ctrl.setHover,
      redraw: ctrl.redraw,
      getState: ctrl.getState,
      destroy: function () {
        cancelAnim();
        ctrl.destroy();
      },
    };
  }

  /* ================================================================== 3. REGIME RIBBON + SLEEVE DNA */
  function drawRegimeRibbon(ctx, W, H, data, hover, T) {
    ctx.save();
    ctx.clearRect(0, 0, W, H);

    const regimes = data && Array.isArray(data.regimes) ? data.regimes : [];
    const sleeves = data && Array.isArray(data.sleeves) ? data.sleeves : [];
    if (!regimes.length && !sleeves.length) {
      drawEmptyState(ctx, W, H, "No regime or strategy DNA data", "Pass build_regime_dna_payload() output to render", T);
      ctx.restore();
      return { segments: [] };
    }

    ctx.fillStyle = T.bg;
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    ctx.strokeRect(0.5, 0.5, W - 1, H - 1);

    const padX = 16;
    const innerW = W - padX * 2;
    const segments = [];

    /* Top Header */
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    ctx.fillText("MARKET REGIME PROBABILITY RIBBON", padX, 20);

    const activeReg = regimes.find(function (r) { return r && r.active; }) || regimes[0];
    if (activeReg && W >= 400) {
      const aCol = tokenColor(activeReg.color_token, T);
      const aLabel = "ACTIVE: " + safeText(activeReg.label || activeReg.id, 24).toUpperCase() + " · " + fmtNum(toNum(activeReg.pct, toNum(activeReg.probability, 0) * 100), 0) + "%";
      ctx.textAlign = "right";
      ctx.font = "700 10px " + T.fontMono;
      ctx.fillStyle = aCol;
      ctx.fillText(aLabel, W - padX, 20);
    }

    /* 4-State Regime Ribbon Bar */
    const ribY = 36;
    const ribH = 34;
    const totalProb = regimes.reduce(function (acc, r) {
      return acc + Math.max(0, toNum(r && r.probability, toNum(r && r.pct, 0) / 100));
    }, 0) || 1;

    let curX = padX;
    for (let i = 0; i < regimes.length; i++) {
      const r = regimes[i] || {};
      const p = Math.max(0, toNum(r.probability, toNum(r.pct, 0) / 100)) / totalProb;
      const segW = i === regimes.length - 1 ? Math.max(2, padX + innerW - curX) : Math.max(2, innerW * p);
      const col = tokenColor(r.color_token, T);
      const segId = "regime:" + String(r.id || i);
      const isHov = hover && (hover.id === segId || hover === r.id);

      roundRectPath(ctx, curX + 1, ribY, Math.max(2, segW - 2), ribH, 6);
      ctx.fillStyle = hexToRgba(col, r.active || isHov ? 0.28 : 0.14);
      ctx.fill();
      ctx.strokeStyle = isHov ? T.text : hexToRgba(col, r.active ? 0.95 : 0.45);
      ctx.lineWidth = r.active || isHov ? 1.8 : 1;
      ctx.stroke();

      /* Segment labels if wide enough */
      if (segW >= 54) {
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "700 10px " + T.fontMono;
        ctx.fillStyle = col;
        const txt = segW >= 112 ? safeText(r.label || r.id, 18) : safeText(r.short_label || r.id, 8);
        ctx.fillText(txt, curX + segW / 2, ribY + 12);
        ctx.font = "600 10px " + T.fontMono;
        ctx.fillStyle = T.text;
        ctx.fillText((p * 100).toFixed(0) + "%", curX + segW / 2, ribY + 25);
      }

      segments.push({
        id: segId,
        kind: "regime",
        x: curX,
        y: ribY,
        w: segW,
        h: ribH,
        title: safeText(r.label || r.id, 28),
        badge: (p * 100).toFixed(1) + "% PROB",
        detail: safeText(r.plain_english || "", 110),
        color: col,
      });
      curX += segW;
    }

    /* Strategy Sleeve DNA Section */
    const dnaHeadY = 92;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    ctx.fillText("STRATEGY SLEEVE DNA · RISK BUDGET ALLOCATION", padX, dnaHeadY);

    if (data.sleeve_summary && W >= 420) {
      ctx.textAlign = "right";
      ctx.font = "600 10px " + T.fontMono;
      ctx.fillStyle = T.muted;
      ctx.fillText(
        toNum(data.sleeve_summary.active_count, 0) + "/" + toNum(data.sleeve_summary.total_sleeves, sleeves.length) +
        " ACTIVE · DIV " + fmtNum(toNum(data.sleeve_summary.diversification_score, 0), 0) + "%",
        W - padX,
        dnaHeadY
      );
    }

    const dnaY = 106;
    const dnaH = 22;
    const totalShare = sleeves.reduce(function (acc, s) {
      return acc + Math.max(0, toNum(s && s.risk_budget_share, toNum(s && s.risk_budget_pct, 0) / 100));
    }, 0) || 1;

    let sx = padX;
    for (let i = 0; i < sleeves.length; i++) {
      const s = sleeves[i] || {};
      const sh = Math.max(0, toNum(s.risk_budget_share, toNum(s.risk_budget_pct, 0) / 100)) / totalShare;
      const sw = i === sleeves.length - 1 ? Math.max(2, padX + innerW - sx) : Math.max(2, innerW * sh);
      const col = tokenColor(s.color_token, T);
      const segId = "sleeve:" + String(s.id || i);
      const isHov = hover && (hover.id === segId || hover === s.id);

      roundRectPath(ctx, sx + 0.75, dnaY, Math.max(1.5, sw - 1.5), dnaH, 4);
      ctx.fillStyle = isHov ? col : hexToRgba(col, 0.82);
      ctx.fill();
      if (isHov) {
        ctx.strokeStyle = T.text;
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }

      if (sw >= 42) {
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.font = "700 9.5px " + T.fontMono;
        ctx.fillStyle = T.bg;
        ctx.fillText((sh * 100).toFixed(0) + "%", sx + sw / 2, dnaY + dnaH / 2 + 0.5);
      }

      segments.push({
        id: segId,
        kind: "sleeve",
        x: sx,
        y: dnaY,
        w: sw,
        h: dnaH,
        title: safeText(s.name || s.id, 34),
        badge: safeText(s.status || "SHADOW", 12) + " · " + (sh * 100).toFixed(1) + "% RISK",
        detail: safeText(s.plain_english || "", 115),
        color: col,
      });
      sx += sw;
    }

    /* Tabular Legend Grid below DNA bar */
    const legendTop = 144;
    const cols = W >= 560 ? 2 : 1;
    const colGap = 18;
    const colW = (innerW - colGap * (cols - 1)) / cols;
    const rowH = 22;
    const reserveFooter = 34;
    const maxRows = Math.max(1, Math.floor((H - legendTop - reserveFooter) / rowH));

    for (let i = 0; i < sleeves.length; i++) {
      const colIdx = i % cols;
      const rowIdx = Math.floor(i / cols);
      if (rowIdx >= maxRows) break;

      const s = sleeves[i] || {};
      const lx = padX + colIdx * (colW + colGap);
      const ly = legendTop + rowIdx * rowH;
      const col = tokenColor(s.color_token, T);
      const segId = "sleeve:" + String(s.id || i);
      const isHov = hover && (hover.id === segId || hover === s.id);
      const pct = (Math.max(0, toNum(s.risk_budget_share, toNum(s.risk_budget_pct, 0) / 100)) / totalShare) * 100;

      if (isHov) {
        roundRectPath(ctx, lx - 4, ly - 9, colW + 8, rowH - 2, 5);
        ctx.fillStyle = T.hover;
        ctx.fill();
      }

      /* Color swatch */
      roundRectPath(ctx, lx, ly - 4, 8, 8, 2);
      ctx.fillStyle = col;
      ctx.fill();

      /* Name */
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.font = (isHov ? "700 " : "500 ") + "11px " + T.fontSans;
      ctx.fillStyle = isHov ? T.text : T.text2;
      ctx.fillText(safeText(s.name || s.id, cols === 2 ? 26 : 38), lx + 14, ly);

      /* Status + Risk Budget % right-aligned */
      ctx.textAlign = "right";
      ctx.font = "600 10px " + T.fontMono;
      ctx.fillStyle = statusColor(s.status, T);
      ctx.fillText(safeText(s.status || "SHADOW", 10), lx + colW - 44, ly);

      ctx.fillStyle = T.text;
      ctx.fillText(pct.toFixed(1) + "%", lx + colW, ly);

      segments.push({
        id: segId,
        kind: "sleeve",
        x: lx - 4,
        y: ly - 9,
        w: colW + 8,
        h: rowH - 2,
        title: safeText(s.name || s.id, 34),
        badge: safeText(s.status || "SHADOW", 12) + " · " + pct.toFixed(1) + "% RISK",
        detail: safeText(s.plain_english || "", 115),
        color: col,
      });
    }

    /* Bottom Plain-English Readout Strip (shows hovered item or active regime summary) */
    const footY = H - 28;
    roundRectPath(ctx, padX, footY, innerW, 22, 6);
    ctx.fillStyle = T.raise;
    ctx.fill();
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    ctx.stroke();

    const hovSeg = hover && segments.find(function (sg) {
      return sg.id === (typeof hover === "string" ? hover : hover.id);
    });
    const readTitle = hovSeg ? hovSeg.title : (activeReg ? safeText(activeReg.label || activeReg.id, 24) : "Regime");
    const readDetail = hovSeg ? hovSeg.detail : safeText((activeReg && activeReg.plain_english) || data.regime_headline || "", 108);
    const readCol = hovSeg ? hovSeg.color : (activeReg ? tokenColor(activeReg.color_token, T) : T.acid);

    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10px " + T.fontMono;
    ctx.fillStyle = readCol;
    const prefixTxt = readTitle.toUpperCase() + ": ";
    ctx.fillText(prefixTxt, padX + 10, footY + 11.5);
    const prefW = textWidth(ctx, prefixTxt);
    ctx.font = "400 10.5px " + T.fontSans;
    ctx.fillStyle = T.text2;
    ctx.fillText(safeText(readDetail, Math.max(24, Math.floor((innerW - prefW - 22) / 5.8))), padX + 10 + prefW, footY + 11.5);

    ctx.restore();
    return { segments: segments };
  }

  function hitRegimeRibbon(layout, x, y) {
    if (!layout || !Array.isArray(layout.segments)) return null;
    for (let i = layout.segments.length - 1; i >= 0; i--) {
      const s = layout.segments[i];
      if (x >= s.x && x <= s.x + s.w && y >= s.y && y <= s.y + s.h) {
        return { id: s.id, x: x, y: y };
      }
    }
    return null;
  }

  function renderRegimeRibbon(canvas, data, opts) {
    const ctrl = createCanvasLifecycle(canvas, 700, 276, opts, drawRegimeRibbon, hitRegimeRibbon);
    ctrl._setInitial(data);
    return {
      update: ctrl.update,
      setHover: ctrl.setHover,
      redraw: ctrl.redraw,
      getState: ctrl.getState,
      destroy: ctrl.destroy,
    };
  }

  /* ================================================================== 4. LIQUIDITY HEATMAP (BOOKMAP-STYLE) */
  function parseHeatLevel(item) {
    if (!item) return null;
    let px = NaN;
    let sz = NaN;
    if (Array.isArray(item) && item.length >= 2) {
      px = toNum(item[0], NaN);
      sz = toNum(item[1], NaN);
    } else if (typeof item === "object") {
      px = toNum(item.px !== undefined ? item.px : item.price, NaN);
      sz = toNum(item.sz !== undefined ? item.sz : (item.size !== undefined ? item.size : item.qty), NaN);
    }
    if (!isFiniteNum(px) || !isFiniteNum(sz) || px <= 0 || sz <= 0) return null;
    return [px, sz, px * sz];
  }

  function heatColor(side, intensity) {
    const k = clamp(intensity, 0, 1);
    if (side === "bid") {
      /* Obsidian -> Deep Cyan -> Acid Lime */
      const r = Math.round(14 + k * k * 200);
      const g = Math.round(62 + k * 189);
      const b = Math.round(92 + (k < 0.6 ? k * 170 : (1 - k) * 140));
      const a = 0.14 + k * 0.78;
      return "rgba(" + r + ", " + g + ", " + b + ", " + a.toFixed(3) + ")";
    }
    /* Ask: Obsidian -> Deep Crimson -> Amber Coral */
    const r = Math.round(115 + k * 140);
    const g = Math.round(28 + k * k * 165);
    const b = Math.round(52 + k * 62);
    const a = 0.14 + k * 0.78;
    return "rgba(" + r + ", " + g + ", " + b + ", " + a.toFixed(3) + ")";
  }

  function drawLiquidityHeatmap(ctx, W, H, levelsHistory, hover, T) {
    ctx.save();
    ctx.clearRect(0, 0, W, H);

    const rawHist = Array.isArray(levelsHistory)
      ? levelsHistory
      : (levelsHistory && Array.isArray(levelsHistory.history) ? levelsHistory.history : []);

    const snaps = [];
    for (let i = 0; i < rawHist.length; i++) {
      const s = rawHist[i];
      if (!s || typeof s !== "object") continue;
      const bids = (Array.isArray(s.bids) ? s.bids : []).map(parseHeatLevel).filter(Boolean);
      const asks = (Array.isArray(s.asks) ? s.asks : []).map(parseHeatLevel).filter(Boolean);
      let mid = toNum(s.mid, NaN);
      if (!isFiniteNum(mid) && bids.length && asks.length) {
        mid = 0.5 * (bids[0][0] + asks[0][0]);
      } else if (!isFiniteNum(mid) && bids.length) {
        mid = bids[0][0];
      } else if (!isFiniteNum(mid) && asks.length) {
        mid = asks[0][0];
      }
      if (!isFiniteNum(mid) && !bids.length && !asks.length) continue;
      snaps.push({
        t: toNum(s.t, i),
        mid: mid,
        bids: bids,
        asks: asks,
        obi: toNum(s.obi, NaN),
        vpin: toNum(s.vpin, NaN),
      });
    }

    if (!snaps.length) {
      drawEmptyState(ctx, W, H, "No orderbook heatmap history", "Stream L2 snapshots to render resting bid/ask depth bands", T);
      ctx.restore();
      return { plot: null, snaps: [] };
    }

    ctx.fillStyle = T.bg;
    ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = T.line;
    ctx.lineWidth = 1;
    ctx.strokeRect(0.5, 0.5, W - 1, H - 1);

    const padL = 14;
    const padR = 72;
    const padT = 36;
    const padB = 26;
    const plotX = padL;
    const plotY = padT;
    const plotW = Math.max(80, W - padL - padR);
    const plotH = Math.max(80, H - padT - padB);

    /* Find global price bounds & max level USD for log-intensity normalization */
    let pMin = Infinity;
    let pMax = -Infinity;
    let maxUsd = 0;
    for (let i = 0; i < snaps.length; i++) {
      const sn = snaps[i];
      if (isFiniteNum(sn.mid)) {
        if (sn.mid < pMin) pMin = sn.mid;
        if (sn.mid > pMax) pMax = sn.mid;
      }
      for (let j = 0; j < sn.bids.length; j++) {
        if (sn.bids[j][0] < pMin) pMin = sn.bids[j][0];
        if (sn.bids[j][0] > pMax) pMax = sn.bids[j][0];
        if (sn.bids[j][2] > maxUsd) maxUsd = sn.bids[j][2];
      }
      for (let j = 0; j < sn.asks.length; j++) {
        if (sn.asks[j][0] < pMin) pMin = sn.asks[j][0];
        if (sn.asks[j][0] > pMax) pMax = sn.asks[j][0];
        if (sn.asks[j][2] > maxUsd) maxUsd = sn.asks[j][2];
      }
    }
    if (!Number.isFinite(pMin) || !Number.isFinite(pMax) || pMax - pMin <= 1e-12) {
      const ref = isFiniteNum(snaps[0].mid) ? snaps[0].mid : 100;
      pMin = ref * 0.995;
      pMax = ref * 1.005;
    } else {
      const pad = (pMax - pMin) * 0.06;
      pMin -= pad;
      pMax += pad;
    }

    const pSpan = pMax - pMin;
    const bins = clamp(Math.floor(plotH / 7), 18, 46);
    const binH = plotH / bins;
    const colW = plotW / snaps.length;
    const logMax = Math.log1p(Math.max(1, maxUsd));
    const yOf = function (px) {
      return plotY + (1 - (px - pMin) / pSpan) * plotH;
    };

    /* Header & OBI/VPIN Toxicity Pulse Badge */
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "700 10.5px " + T.fontMono;
    ctx.fillStyle = T.soft;
    const sym = levelsHistory && typeof levelsHistory === "object" && levelsHistory.symbol
      ? safeText(levelsHistory.symbol, 16) + " · "
      : "";
    ctx.fillText(sym + "LIQUIDITY DEPTH HEATMAP", padL, 18);

    const latest = snaps[snaps.length - 1];
    let latestObi = latest.obi;
    if (!isFiniteNum(latestObi)) {
      const bVol = latest.bids.slice(0, 5).reduce(function (a, b) { return a + b[1]; }, 0);
      const aVol = latest.asks.slice(0, 5).reduce(function (a, b) { return a + b[1]; }, 0);
      latestObi = (bVol + aVol) > 0 ? (bVol - aVol) / (bVol + aVol) : 0;
    }
    let latestVpin = latest.vpin;
    if (!isFiniteNum(latestVpin)) {
      latestVpin = clamp(Math.abs(latestObi) * 0.72 + 0.12, 0.05, 0.95);
    }
    const vpinCol = latestVpin >= 0.65 ? T.danger : (latestVpin >= 0.42 ? T.warn : T.cyan);
    const vpinTag = latestVpin >= 0.65 ? "TOXIC" : (latestVpin >= 0.42 ? "ELEVATED" : "CLEAN");
    const badgeText = "OBI " + fmtSignedPct(latestObi * 100, 0) + " · VPIN " + latestVpin.toFixed(2) + " " + vpinTag;
    const badgeW = textWidth(ctx, badgeText) + 28;
    const badgeX = W - padR - badgeW;

    if (badgeX > 180) {
      roundRectPath(ctx, badgeX, 8, badgeW, 20, 10);
      ctx.fillStyle = T.raise;
      ctx.fill();
      ctx.strokeStyle = hexToRgba(vpinCol, 0.55);
      ctx.lineWidth = 1;
      ctx.stroke();

      /* Toxicity pulse concentric indicator dot */
      ctx.beginPath();
      ctx.arc(badgeX + 11, 18, 5.5, 0, Math.PI * 2);
      ctx.fillStyle = hexToRgba(vpinCol, 0.25);
      ctx.fill();
      ctx.beginPath();
      ctx.arc(badgeX + 11, 18, 2.8, 0, Math.PI * 2);
      ctx.fillStyle = vpinCol;
      ctx.fill();

      ctx.textAlign = "left";
      ctx.font = "600 10px " + T.fontMono;
      ctx.fillStyle = vpinCol;
      ctx.fillText(badgeText, badgeX + 21, 18.5);
    }

    /* Plot interior backdrop */
    ctx.fillStyle = "#070907";
    ctx.fillRect(plotX, plotY, plotW, plotH);

    /* Render heat bands per time column */
    for (let i = 0; i < snaps.length; i++) {
      const sn = snaps[i];
      const bidBins = new Array(bins).fill(0);
      const askBins = new Array(bins).fill(0);

      for (let j = 0; j < sn.bids.length; j++) {
        const bIdx = clamp(Math.floor(((sn.bids[j][0] - pMin) / pSpan) * bins), 0, bins - 1);
        bidBins[bIdx] += sn.bids[j][2];
      }
      for (let j = 0; j < sn.asks.length; j++) {
        const aIdx = clamp(Math.floor(((sn.asks[j][0] - pMin) / pSpan) * bins), 0, bins - 1);
        askBins[aIdx] += sn.asks[j][2];
      }

      const cxCell = plotX + i * colW;
      for (let b = 0; b < bins; b++) {
        const cyCell = plotY + plotH - (b + 1) * binH;
        if (bidBins[b] > 0) {
          const inten = Math.log1p(bidBins[b]) / logMax;
          ctx.fillStyle = heatColor("bid", inten);
          ctx.fillRect(cxCell, cyCell, Math.ceil(colW) + 0.5, Math.ceil(binH) + 0.4);
        }
        if (askBins[b] > 0) {
          const inten = Math.log1p(askBins[b]) / logMax;
          ctx.fillStyle = heatColor("ask", inten);
          ctx.fillRect(cxCell, cyCell, Math.ceil(colW) + 0.5, Math.ceil(binH) + 0.4);
        }
      }
    }

    /* Subtle horizontal grid + right price axis */
    ctx.font = "500 10px " + T.fontMono;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    for (let g = 0; g <= 4; g++) {
      const frac = g / 4;
      const py = plotY + (1 - frac) * plotH;
      const pVal = pMin + frac * pSpan;
      ctx.strokeStyle = "rgba(255, 255, 255, 0.06)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(plotX, py);
      ctx.lineTo(plotX + plotW, py);
      ctx.stroke();

      ctx.fillStyle = T.muted;
      ctx.fillText(fmtPx(pVal), plotX + plotW + 6, py);
    }

    /* Mid-price glowing line overlay */
    ctx.save();
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < snaps.length; i++) {
      if (!isFiniteNum(snaps[i].mid)) continue;
      const mx = plotX + (i + 0.5) * colW;
      const my = yOf(snaps[i].mid);
      if (!started) {
        ctx.moveTo(mx, my);
        started = true;
      } else {
        ctx.lineTo(mx, my);
      }
    }
    if (started) {
      ctx.strokeStyle = "rgba(56, 232, 214, 0.35)";
      ctx.lineWidth = 4.5;
      ctx.stroke();
      ctx.strokeStyle = T.text;
      ctx.lineWidth = 1.8;
      ctx.stroke();
    }
    ctx.restore();

    /* Latest mid-price pill on right axis */
    if (isFiniteNum(latest.mid)) {
      const ly = clamp(yOf(latest.mid), plotY + 9, plotY + plotH - 9);
      roundRectPath(ctx, plotX + plotW + 2, ly - 9, padR - 4, 18, 4);
      ctx.fillStyle = T.acid;
      ctx.fill();
      ctx.font = "700 10px " + T.fontMono;
      ctx.fillStyle = T.bg;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(fmtPx(latest.mid), plotX + plotW + 6, ly + 0.5);
    }

    /* Bottom time legend */
    ctx.font = "500 10px " + T.fontMono;
    ctx.fillStyle = T.muted;
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    ctx.fillText("T-" + snaps.length + " snaps", plotX, H - 12);
    ctx.textAlign = "center";
    ctx.fillStyle = T.acid;
    ctx.fillText("■ BID WALLS", plotX + plotW * 0.38, H - 12);
    ctx.fillStyle = T.down;
    ctx.fillText("■ ASK WALLS", plotX + plotW * 0.62, H - 12);
    ctx.textAlign = "right";
    ctx.fillStyle = T.cyan;
    ctx.fillText("NOW", plotX + plotW, H - 12);

    /* Hover crosshair & readout */
    if (hover && isFiniteNum(hover.x) && hover.x >= plotX && hover.x <= plotX + plotW) {
      const idx = clamp(Math.floor(((hover.x - plotX) / plotW) * snaps.length), 0, snaps.length - 1);
      const sn = snaps[idx];
      const hx = plotX + (idx + 0.5) * colW;
      const hy = isFiniteNum(hover.y) ? clamp(hover.y, plotY, plotY + plotH) : yOf(sn.mid);
      const cursorPx = pMin + (1 - (hy - plotY) / plotH) * pSpan;

      ctx.save();
      safeSetDash(ctx, [3, 3]);
      ctx.strokeStyle = "rgba(228, 233, 220, 0.45)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hx, plotY);
      ctx.lineTo(hx, plotY + plotH);
      ctx.moveTo(plotX, hy);
      ctx.lineTo(plotX + plotW, hy);
      ctx.stroke();
      safeSetDash(ctx, []);

      const tipW = 178;
      const tipH = 54;
      const tipX = hx + 12 + tipW > plotX + plotW ? Math.max(plotX + 6, hx - tipW - 12) : hx + 12;
      const tipY = clamp(hy - tipH / 2, plotY + 6, plotY + plotH - tipH - 6);
      roundRectPath(ctx, tipX, tipY, tipW, tipH, 7);
      ctx.fillStyle = "rgba(11, 14, 11, 0.94)";
      ctx.fill();
      ctx.strokeStyle = T.cyan;
      ctx.lineWidth = 1;
      ctx.stroke();

      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.font = "700 10px " + T.fontMono;
      ctx.fillStyle = T.cyan;
      ctx.fillText("MID " + fmtPx(sn.mid) + " · SNAP #" + (idx + 1), tipX + 8, tipY + 8);
      ctx.font = "500 10px " + T.fontMono;
      ctx.fillStyle = T.text;
      ctx.fillText("CURSOR " + fmtPx(cursorPx), tipX + 8, tipY + 23);
      const bTot = sn.bids.reduce(function (a, b) { return a + b[2]; }, 0);
      const aTot = sn.asks.reduce(function (a, b) { return a + b[2]; }, 0);
      ctx.fillStyle = T.text2;
      ctx.fillText("B " + fmtUsdCompact(bTot) + " / A " + fmtUsdCompact(aTot), tipX + 8, tipY + 37);
      ctx.restore();
    }

    ctx.restore();
    return { plot: { x: plotX, y: plotY, w: plotW, h: plotH }, snaps: snaps };
  }

  function renderLiquidityHeatmap(canvas, levelsHistory, opts) {
    const ctrl = createCanvasLifecycle(canvas, 720, 300, opts, drawLiquidityHeatmap, null);
    ctrl._setInitial(levelsHistory);
    return {
      update: ctrl.update,
      setHover: ctrl.setHover,
      redraw: ctrl.redraw,
      getState: ctrl.getState,
      destroy: ctrl.destroy,
    };
  }

  /* ================================================================== 5. PLAIN-ENGLISH 5-SECOND BRIEF */
  function sanitizeGrade(raw) {
    const g = String(raw || "").trim().toUpperCase();
    if (g === "A+" || g === "A" || g === "B" || g === "C" || g === "D") return g;
    return "B";
  }

  function gradeClass(grade) {
    const g = sanitizeGrade(grade);
    if (g === "A+") return "grade-ap ok";
    if (g === "A") return "grade-a ok";
    if (g === "B") return "grade-b info";
    if (g === "C") return "grade-c warn";
    return "grade-d bad";
  }

  function renderPlainEnglishBrief(narrative, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const title = escapeHtml(o.title || "5-Second Desk Brief");

    if (!narrative || typeof narrative !== "object") {
      return (
        '<section class="card cockpit-brief cockpit-empty" aria-label="' + title + '">' +
        '<header class="cockpit-brief-head">' +
        '<span class="cockpit-grade pill">--</span>' +
        '<div class="cockpit-brief-copy">' +
        '<h2>' + title + '</h2>' +
        '<p class="muted">Waiting for a portfolio risk snapshot to generate your plain-English summary.</p>' +
        '</div>' +
        '</header>' +
        '</section>'
      );
    }

    const grade = sanitizeGrade(narrative.health_grade);
    const gCls = gradeClass(grade);
    const scoreVal = toNum(narrative.health_score, NaN);
    const scoreBadge = isFiniteNum(scoreVal)
      ? '<span class="pill num cockpit-score">' + Math.round(scoreVal) + '/100</span>'
      : "";
    const headline = escapeHtml(narrative.headline || "Portfolio status loaded.");
    const nextAction = escapeHtml(narrative.next_action || "No immediate action required.");

    const bullets = Array.isArray(narrative.bullets) ? narrative.bullets : [];
    const bulletItems = bullets
      .filter(function (b) { return b !== null && b !== undefined && String(b).trim() !== ""; })
      .map(function (b) { return '<li class="cockpit-bullet">' + escapeHtml(b) + '</li>'; })
      .join("");

    /* Compact KPI strip with plain-English tooltip definitions */
    const m = narrative.metrics && typeof narrative.metrics === "object" ? narrative.metrics : null;
    let kpiHtml = "";
    if (m) {
      const grossTxt = isFiniteNum(m.gross) ? m.gross.toFixed(2) + "x" : "--";
      const netVal = toNum(m.net, NaN);
      const netTxt = isFiniteNum(netVal) ? fmtSignedPct(Math.abs(netVal) <= 2 ? netVal * 100 : netVal, 1) : "--";
      const mgnTxt = isFiniteNum(m.margin_util_pct) ? m.margin_util_pct.toFixed(1) + "%" : "--";
      const carryTxt = isFiniteNum(m.carry_ann_pct) ? fmtSignedPct(m.carry_ann_pct, 1) : "--";
      const ddTxt = isFiniteNum(m.max_dd_pct) ? "-" + Math.abs(m.max_dd_pct).toFixed(1) + "%" : "--";
      const shTxt = isFiniteNum(m.sharpe) ? m.sharpe.toFixed(2) : "--";

      const cells = [
        ["Gross Lev", "Total long + short positions divided by equity", grossTxt],
        ["Net Exp", "Directional market tilt (0% = market-neutral)", netTxt],
        ["Margin Used", "Share of collateral locked in open positions", mgnTxt],
        ["Carry APR", "Estimated yearly perpetual funding yield", carryTxt],
        ["Max DD", "Largest peak-to-trough drop in equity", ddTxt],
        ["Sharpe", "Return per unit of volatility", shTxt],
      ];
      kpiHtml =
        '<div class="cockpit-kpis">' +
        cells.map(function (c) {
          return (
            '<div class="cockpit-kpi">' +
            '<span class="lbl"><abbr title="' + escapeHtml(c[1]) + '">' + escapeHtml(c[0]) + '</abbr></span>' +
            '<b class="num">' + escapeHtml(c[2]) + '</b>' +
            '</div>'
          );
        }).join("") +
        '</div>';
    }

    const glossaryList = Array.isArray(narrative.glossary) && narrative.glossary.length
      ? narrative.glossary
      : DEFAULT_GLOSSARY;
    const glossaryItems = glossaryList
      .filter(function (g) { return g && typeof g === "object" && g.term; })
      .map(function (g) {
        return (
          '<dt>' + escapeHtml(g.term) + '</dt>' +
          '<dd>' + escapeHtml(g.plain_english || "") + '</dd>'
        );
      })
      .join("");

    const openAttr = o.glossaryOpen ? " open" : "";

    return (
      '<section class="card cockpit-brief" aria-label="' + title + '">' +
      '<header class="cockpit-brief-head">' +
      '<div class="cockpit-grade-emblem pill ' + escapeHtml(gCls) + '" aria-label="Health Grade ' + escapeHtml(grade) + '">' +
      '<span class="cockpit-grade-letter">' + escapeHtml(grade) + '</span>' +
      '</div>' +
      '<div class="cockpit-brief-copy">' +
      '<div class="cockpit-brief-title-row">' +
      '<h2>' + title + '</h2>' +
      scoreBadge +
      '</div>' +
      '<p class="cockpit-headline">' + headline + '</p>' +
      '</div>' +
      '</header>' +
      kpiHtml +
      (bulletItems ? '<ul class="cockpit-bullets">' + bulletItems + '</ul>' : "") +
      '<div class="banner cockpit-next-action"><strong>Next action:</strong> ' + nextAction + '</div>' +
      '<details class="cockpit-glossary"' + openAttr + '>' +
      '<summary>Explain every metric</summary>' +
      '<dl class="cockpit-glossary-list">' + glossaryItems + '</dl>' +
      '</details>' +
      '</section>'
    );
  }

  const ApexCockpit = {
    version: "1.0.0",
    THEME: THEME,
    escapeHtml: escapeHtml,
    resolveTheme: resolveTheme,
    renderVenueConstellation: renderVenueConstellation,
    renderRiskGaugeDial: renderRiskGaugeDial,
    renderRegimeRibbon: renderRegimeRibbon,
    renderLiquidityHeatmap: renderLiquidityHeatmap,
    renderPlainEnglishBrief: renderPlainEnglishBrief,
  };

  if (typeof window !== "undefined" && window) {
    window.ApexCockpit = ApexCockpit;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexCockpit = ApexCockpit;
  }
  if (root && typeof root === "object") {
    root.ApexCockpit = ApexCockpit;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexCockpit;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
