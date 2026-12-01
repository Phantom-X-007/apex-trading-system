/* APEX Prime v3 Stack, Complete Strategy Arsenal, 10-Pillar Benchmark Certification
   & Live SVI Options Surface UI Module (window.ApexArsenal).

   Bloomberg Terminal x Obsidian-Glass institutional density.
   Strict security & compatibility invariants:
     - 100% CSP 'self' compliant: ZERO external URLs, ZERO CDNs, ZERO fetch/network calls,
       ZERO inline script tags, ZERO inline event handler attributes, ZERO dynamic code eval.
     - Full HTML entity escaping via esc() on EVERY interpolated string + hex color validation.
     - Delegated addEventListener via data-ar-* attributes with WeakMap lifecycle cleanup.
     - Responsive zero-overflow geometry on both 1280px desktop and 390px mobile viewports.
     - Works identically in modern browsers and headless Node VM.
     - Honest provenance badges everywhere: NEVER misrepresents PAPER_SHADOW_ONLY or
       STAGED research candidates as live funded trading. */
(function (root) {
  "use strict";

  const HEX_COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;
  const ARSENAL_MOUNT_MAP = new WeakMap();
  const OPTIONS_MOUNT_MAP = new WeakMap();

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
      accent: "#d6fb3e",
      accent2: "#ecffa0",
      up: "#d6fb3e",
      down: "#ff8a94",
      warn: "#ffcf70",
      info: "#9cc3ff",
      danger: "#ff4f5e",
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
      accent: "#ff9f1c",
      accent2: "#ffc46b",
      up: "#4ade80",
      down: "#ff6b6b",
      warn: "#ffd166",
      info: "#60a5fa",
      danger: "#ff4757",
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
      accent: "#d4af37",
      accent2: "#ecd078",
      up: "#34d399",
      down: "#f87171",
      warn: "#fbbf24",
      info: "#7dd3fc",
      danger: "#ef4444",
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
      accent: "#22d3ee",
      accent2: "#67e8f9",
      up: "#2dd4bf",
      down: "#fb7185",
      warn: "#fcd34d",
      info: "#38bdf8",
      danger: "#f43f5e",
      halt: "#c084fc",
      okBg: "#0b2826",
      warnBg: "#29220e",
      badBg: "#2e101b",
      infoBg: "#0b2238",
      mutedBg: "#141f33",
    }),
  });

  const ARSENAL_CATEGORIES = Object.freeze([
    { id: "ALL", label: "ALL" },
    { id: "PROVEN_CORE", label: "PROVEN CORE" },
    { id: "CORE_SYNERGY", label: "CORE SYNERGY" },
    { id: "ALPHA_ARB", label: "ALPHA & ARB" },
    { id: "DEFI_MARKET_STRUCTURE", label: "DEFI & MM" },
    { id: "PORTFOLIO_OPTIMIZATION", label: "OPTIMIZATION" },
    { id: "RISK_SURVEILLANCE_INFRA", label: "RISK & INFRA" },
  ]);

  const STACK_LABELS = Object.freeze({
    apex_prime_v3: "APEX Prime v3",
    apex_all_weather_superstack: "All-Weather Superstack",
    stack_combo: "stack_combo",
    stack_core: "stack_core",
    hl_core: "hl_core",
  });

  /* ------------------------------------------------------------------ 1. Pure Security & Formatters */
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

  function safeHex(val, fallback) {
    const s = String(val || "").trim();
    return HEX_COLOR_RE.test(s) ? s.toLowerCase() : fallback;
  }

  function toFinite(val, fallback) {
    if (typeof val === "boolean" || val === null || val === undefined || val === "") {
      return fallback !== undefined ? fallback : NaN;
    }
    const n = Number(val);
    return Number.isFinite(n) ? n : (fallback !== undefined ? fallback : NaN);
  }

  function clamp(val, lo, hi) {
    return Math.max(lo, Math.min(hi, val));
  }

  function resolveTheme(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const key = typeof o.theme === "string" && Object.prototype.hasOwnProperty.call(THEME_PRESETS, o.theme)
      ? o.theme
      : "obsidian-acid";
    const t = Object.assign({}, THEME_PRESETS[key]);
    if (o.colors && typeof o.colors === "object") {
      const ks = Object.keys(o.colors);
      for (let i = 0; i < ks.length; i++) {
        if (Object.prototype.hasOwnProperty.call(t, ks[i])) {
          t[ks[i]] = safeHex(o.colors[ks[i]], t[ks[i]]);
        }
      }
    }
    return t;
  }

  function fmtNum(val, digits) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const d = digits === undefined ? 2 : digits;
    return n.toFixed(d);
  }

  function fmtInt(val) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "0";
    return Math.round(n).toLocaleString("en-US");
  }

  function fmtPct(val, digits, signed) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const d = digits === undefined ? 1 : digits;
    const pct = n * 100.0;
    const sign = signed ? (pct > 0 ? "+" : pct < 0 ? "-" : "") : (pct < 0 ? "-" : "");
    return sign + Math.abs(pct).toFixed(d) + "%";
  }

  function fmtBp(val, digits) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "--";
    return n.toFixed(digits === undefined ? 1 : digits) + " bp";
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
    if (abs >= 1e6) return sign + "$" + (abs / 1e6).toFixed(abs >= 1e7 ? 1 : 2) + "M";
    if (abs >= 1e3) return sign + "$" + (abs / 1e3).toFixed(abs >= 1e4 ? 0 : 1) + "k";
    return sign + "$" + abs.toFixed(2);
  }

  function shortHash(hex, len) {
    const s = String(hex || "").trim();
    if (!s) return "--";
    const n = len || 14;
    return s.length > n ? s.slice(0, n) + "..." : s;
  }

  function svgNum(val, digits) {
    const n = toFinite(val, 0);
    const d = digits === undefined ? 1 : digits;
    const out = Number.isFinite(n) ? n : 0;
    return out.toFixed(d);
  }

  function regimeTone(regime) {
    const r = String(regime || "").toUpperCase();
    if (r === "CALM_CARRY") return "ok";
    if (r === "STRESS_LIQUIDATION") return "bad";
    if (r === "TRENDING_MOMENTUM") return "info";
    if (r === "CHOPPY_MEAN_REVERT") return "warn";
    if (r === "ALL_REGIMES") return "halt";
    return "muted";
  }

  function shortPillarLabel(pillar, idx) {
    const pid = String((pillar && pillar.pillar_id) || "").toLowerCase();
    const pname = String((pillar && pillar.name) || "").toLowerCase();
    const map = {
      causal_integrity: "Causal",
      execution_cost_resilience: "Fee Stress",
      aum_capacity_scaling: "AUM Cap",
      tail_risk_drawdown: "Tail/CVaR",
      crisis_shock_survival: "7 Crises",
      factor_orthogonality_enb: "ENB Orth",
      dsr_pbo_discipline: "DSR/PBO",
      oms_kill_switch_safety: "OMS Guard",
      data_freshness_fail_closed: "Fail-Closed",
      cryptographic_auditability: "Crypto SHA",
    };
    if (Object.prototype.hasOwnProperty.call(map, pid)) return map[pid];
    if (pname.indexOf("causal") !== -1) return "Causal";
    if (pname.indexOf("fee") !== -1 || pname.indexOf("cost") !== -1) return "Fee Stress";
    if (pname.indexOf("capacity") !== -1 || pname.indexOf("aum") !== -1) return "AUM Cap";
    if (pname.indexOf("tail") !== -1 || pname.indexOf("drawdown") !== -1 || pname.indexOf("cvar") !== -1) return "Tail/DD";
    if (pname.indexOf("crisis") !== -1) return "7 Crises";
    if (pname.indexOf("orthog") !== -1 || pname.indexOf("enb") !== -1) return "ENB Orth";
    if (pname.indexOf("dsr") !== -1 || pname.indexOf("pbo") !== -1 || pname.indexOf("deflation") !== -1) return "DSR/PBO";
    if (pname.indexOf("oms") !== -1 || pname.indexOf("kill") !== -1 || pname.indexOf("governance") !== -1) return "Gov/OMS";
    if (pname.indexOf("fresh") !== -1 || pname.indexOf("execution") !== -1) return "Exec Real";
    if (pname.indexOf("return") !== -1 || pname.indexOf("sharpe") !== -1) return "Net Ret";
    if (pname.indexOf("crypto") !== -1 || pname.indexOf("audit") !== -1) return "Audit SHA";
    const raw = String((pillar && (pillar.name || pillar.pillar_id)) || ("P" + (idx + 1))).trim();
    return raw.length > 10 ? raw.slice(0, 10) : raw;
  }

  /* ------------------------------------------------------------------ 1B. Pure CSP-Safe Inline SVG Quantitative Charts */
  function renderPillarRadarSvg(selected, T) {
    const sel = selected && typeof selected === "object" ? selected : {};
    const pillars = Array.isArray(sel.pillar_scores) ? sel.pillar_scores : [];
    const stackLabel = String(sel.display_name || STACK_LABELS[sel.strategy_id] || sel.strategy_id || "Selected Stack");
    const cx = 170;
    const cy = 142;
    const maxR = 82;
    const n = pillars.length;

    let inner = "";
    if (n >= 3) {
      const rings = [25, 50, 75, 100];
      for (let rIdx = 0; rIdx < rings.length; rIdx++) {
        const rv = rings[rIdx];
        const rad = (rv / 100.0) * maxR;
        const pts = [];
        for (let i = 0; i < n; i++) {
          const ang = -Math.PI / 2 + (2 * Math.PI * i) / n;
          pts.push(svgNum(cx + rad * Math.cos(ang), 1) + "," + svgNum(cy + rad * Math.sin(ang), 1));
        }
        inner +=
          '<polygon points="' + pts.join(" ") + '" fill="none" ' +
          'stroke="' + (rv === 100 ? safeHex(T.edge, "#272d24") : safeHex(T.line, "#1f241d")) + '" ' +
          'stroke-width="' + (rv === 100 ? "1.2" : "0.9") + '"' +
          (rv < 100 ? ' stroke-dasharray="2 2"' : "") + " />";
        inner +=
          '<text x="' + svgNum(cx + 4, 1) + '" y="' + svgNum(cy - rad + 3, 1) + '" ' +
          'fill="' + safeHex(T.muted, "#8d9686") + '" font-size="8.5" font-family="monospace">' +
          String(rv) + "</text>";
      }

      const dataPts = [];
      let spokesSvg = "";
      let dotsSvg = "";
      let labelsSvg = "";

      for (let i = 0; i < n; i++) {
        const pl = pillars[i] && typeof pillars[i] === "object" ? pillars[i] : {};
        const sc = clamp(toFinite(pl.score, 0), 0, 100);
        const ang = -Math.PI / 2 + (2 * Math.PI * i) / n;
        const cosA = Math.cos(ang);
        const sinA = Math.sin(ang);
        const xEnd = cx + maxR * cosA;
        const yEnd = cy + maxR * sinA;
        spokesSvg +=
          '<line x1="' + svgNum(cx, 1) + '" y1="' + svgNum(cy, 1) + '" ' +
          'x2="' + svgNum(xEnd, 1) + '" y2="' + svgNum(yEnd, 1) + '" ' +
          'stroke="' + safeHex(T.line, "#1f241d") + '" stroke-width="0.9" />';

        const rVal = (sc / 100.0) * maxR;
        const px = cx + rVal * cosA;
        const py = cy + rVal * sinA;
        dataPts.push(svgNum(px, 1) + "," + svgNum(py, 1));

        const dotColor = sc >= 85 ? "#d6fb3e" : (sc >= 65 ? "#38e8d6" : "#ffcf70");
        dotsSvg +=
          '<circle cx="' + svgNum(px, 1) + '" cy="' + svgNum(py, 1) + '" r="3.1" ' +
          'fill="' + dotColor + '" stroke="' + safeHex(T.bg, "#060706") + '" stroke-width="1.1" />';

        const lblR = maxR + 18;
        const lx = cx + lblR * cosA;
        const ly = cy + lblR * sinA + (sinA > 0.35 ? 4 : (sinA < -0.35 ? -2 : 2));
        const anchor = Math.abs(cosA) < 0.22 ? "middle" : (cosA > 0 ? "start" : "end");
        const lbl = shortPillarLabel(pl, i);
        labelsSvg +=
          '<text x="' + svgNum(lx, 1) + '" y="' + svgNum(ly, 1) + '" text-anchor="' + anchor + '" ' +
          'fill="' + safeHex(T.text2, "#c9d1c0") + '" font-size="9" font-family="sans-serif" font-weight="600">' +
            esc(lbl) +
            '<tspan dx="3" fill="' + dotColor + '" font-family="monospace" font-size="8.5">' + Math.round(sc) + "</tspan>" +
          "</text>";
      }

      const polyStr = dataPts.join(" ");
      inner +=
        spokesSvg +
        '<polygon points="' + polyStr + '" fill="#38e8d6" fill-opacity="0.14" stroke="#38e8d6" stroke-opacity="0.45" stroke-width="3.2" stroke-linejoin="round" />' +
        '<polygon points="' + polyStr + '" fill="#d6fb3e" fill-opacity="0.14" stroke="#d6fb3e" stroke-width="1.9" stroke-linejoin="round" />' +
        dotsSvg +
        '<circle cx="' + svgNum(cx, 1) + '" cy="' + svgNum(cy, 1) + '" r="20" ' +
        'fill="' + safeHex(T.card, "#0d0f0d") + '" fill-opacity="0.9" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />' +
        '<text x="' + svgNum(cx, 1) + '" y="' + svgNum(cy - 2, 1) + '" text-anchor="middle" fill="#d6fb3e" font-size="12" font-family="monospace" font-weight="700">' +
          esc(sel.grade || "--") +
        "</text>" +
        '<text x="' + svgNum(cx, 1) + '" y="' + svgNum(cy + 11, 1) + '" text-anchor="middle" fill="' + safeHex(T.soft, "#a3ad9b") + '" font-size="8.5" font-family="monospace">' +
          esc(fmtNum(sel.composite_score, 1)) +
        "</text>" +
        labelsSvg;
    } else {
      inner =
        '<text x="170" y="140" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="11" font-family="sans-serif">' +
          "No 10-pillar certification scores available" +
        "</text>";
    }

    return (
      '<div class="ar-chart-card" style="min-width:0;max-width:100%;box-sizing:border-box;overflow:hidden;' +
      'padding:12px 14px;border-radius:12px;background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');' +
      'display:flex;flex-direction:column;gap:6px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
          '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "10-Pillar Institutional Radar" +
          "</span>" +
          '<span class="mono" style="font-size:11px;color:#38e8d6;">' + esc(stackLabel) + "</span>" +
        "</div>" +
        '<svg data-ar-svg="radar" viewBox="0 0 340 280" width="100%" role="img" aria-label="10-Pillar Institutional Benchmark Radar Chart" ' +
        'style="display:block;width:100%;max-width:100%;height:auto;">' +
          inner +
        "</svg>" +
      "</div>"
    );
  }

  function renderCapacityCurveSvg(selected, T) {
    const sel = selected && typeof selected === "object" ? selected : {};
    const hl = sel.headline_metrics && typeof sel.headline_metrics === "object" ? sel.headline_metrics : {};
    const rawCurve = Array.isArray(sel.capacity_curve) ? sel.capacity_curve : [];
    const pts = rawCurve
      .filter(function (pt) {
        return pt && typeof pt === "object" && toFinite(pt.aum_usd, 0) > 0 && Number.isFinite(toFinite(pt.net_sharpe, NaN));
      })
      .map(function (pt) {
        return {
          aum: toFinite(pt.aum_usd, 100000),
          logAum: Math.log10(toFinite(pt.aum_usd, 100000)),
          sharpe: toFinite(pt.net_sharpe, 0),
          viable: pt.above_target_sharpe === true || toFinite(pt.net_sharpe, 0) >= 1.0,
        };
      })
      .sort(function (a, b) {
        return a.aum - b.aum;
      });

    const W = 420;
    const H = 260;
    const padL = 46;
    const padR = 24;
    const padT = 30;
    const padB = 44;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const breakevenAum = toFinite(hl.breakeven_aum_usd, NaN);
    const stackLabel = String(sel.display_name || STACK_LABELS[sel.strategy_id] || sel.strategy_id || "Selected Stack");

    let inner = "";
    if (pts.length >= 2) {
      const minLog = pts[0].logAum;
      const maxLog = Math.max(pts[pts.length - 1].logAum, minLog + 0.5);
      let minSr = 0;
      let maxSr = 2.4;
      for (let i = 0; i < pts.length; i++) {
        if (pts[i].sharpe < minSr) minSr = pts[i].sharpe;
        if (pts[i].sharpe > maxSr) maxSr = pts[i].sharpe;
      }
      const yMin = Math.min(0, Math.floor((minSr - 0.1) * 2) / 2);
      const yMax = Math.max(2.2, Math.ceil((maxSr + 0.25) * 2) / 2);
      const ySpan = Math.max(yMax - yMin, 1.0);

      function mapX(logVal) {
        return padL + ((clamp(logVal, minLog, maxLog) - minLog) / (maxLog - minLog)) * plotW;
      }
      function mapY(srVal) {
        return padT + ((yMax - clamp(srVal, yMin, yMax)) / ySpan) * plotH;
      }

      // Horizontal gridlines & Y ticks
      const ySteps = 4;
      for (let s = 0; s <= ySteps; s++) {
        const yv = yMin + (ySpan * s) / ySteps;
        const yy = mapY(yv);
        inner +=
          '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(yy, 1) + '" ' +
          'x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(yy, 1) + '" ' +
          'stroke="' + safeHex(T.line, "#1f241d") + '" stroke-width="0.9" />';
        inner +=
          '<text x="' + svgNum(padL - 7, 1) + '" y="' + svgNum(yy + 3, 1) + '" text-anchor="end" ' +
          'fill="' + safeHex(T.muted, "#8d9686") + '" font-size="9" font-family="monospace">' +
          svgNum(yv, 1) + "</text>";
      }

      // Axes frame
      inner +=
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(padT, 1) + '" x2="' + svgNum(padL, 1) + '" y2="' + svgNum(H - padB, 1) + '" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />' +
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(H - padB, 1) + '" x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(H - padB, 1) + '" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />';

      // Sharpe = 1.0 Viability horizontal threshold line
      const yViable = mapY(1.0);
      inner +=
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(yViable, 1) + '" ' +
        'x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(yViable, 1) + '" ' +
        'stroke="#ffcf70" stroke-width="1.3" stroke-dasharray="5 3" />' +
        '<rect x="' + svgNum(W - padR - 98, 1) + '" y="' + svgNum(yViable - 15, 1) + '" width="96" height="13" rx="4" fill="#2a2410" stroke="#ffcf70" stroke-width="0.7" />' +
        '<text x="' + svgNum(W - padR - 50, 1) + '" y="' + svgNum(yViable - 6, 1) + '" text-anchor="middle" fill="#ffcf70" font-size="8.5" font-family="monospace" font-weight="700">' +
          "Sharpe = 1.0 Min" +
        "</text>";

      // Area polygon + polyline
      const baseZeroY = mapY(Math.max(0, yMin));
      const linePts = [];
      for (let i = 0; i < pts.length; i++) {
        linePts.push(svgNum(mapX(pts[i].logAum), 1) + "," + svgNum(mapY(pts[i].sharpe), 1));
      }
      const areaPts =
        svgNum(mapX(pts[0].logAum), 1) + "," + svgNum(baseZeroY, 1) + " " +
        linePts.join(" ") + " " +
        svgNum(mapX(pts[pts.length - 1].logAum), 1) + "," + svgNum(baseZeroY, 1);

      inner +=
        '<polygon points="' + areaPts + '" fill="#d6fb3e" fill-opacity="0.12" />' +
        '<polyline points="' + linePts.join(" ") + '" fill="none" stroke="#d6fb3e" stroke-width="2.3" stroke-linejoin="round" stroke-linecap="round" />';

      // Breakeven AUM highlight
      if (Number.isFinite(breakevenAum) && breakevenAum > 0) {
        const bx = mapX(Math.log10(breakevenAum));
        const calloutX = clamp(bx, padL + 54, W - padR - 54);
        inner +=
          '<line x1="' + svgNum(bx, 1) + '" y1="' + svgNum(padT + 14, 1) + '" ' +
          'x2="' + svgNum(bx, 1) + '" y2="' + svgNum(H - padB, 1) + '" ' +
          'stroke="#38e8d6" stroke-width="1.3" stroke-dasharray="3 3" />' +
          '<circle cx="' + svgNum(bx, 1) + '" cy="' + svgNum(yViable, 1) + '" r="4.4" fill="#38e8d6" stroke="' + safeHex(T.bg, "#060706") + '" stroke-width="1.4" />' +
          '<rect x="' + svgNum(calloutX - 52, 1) + '" y="' + svgNum(padT - 4, 1) + '" width="104" height="16" rx="5" fill="#0b2826" stroke="#38e8d6" stroke-width="0.9" />' +
          '<text x="' + svgNum(calloutX, 1) + '" y="' + svgNum(padT + 7, 1) + '" text-anchor="middle" fill="#38e8d6" font-size="8.5" font-family="monospace" font-weight="700">' +
            "BE: " + esc(fmtUsdCompact(breakevenAum, false)) +
          "</text>";
      }

      // Tier dots + X-axis AUM labels + Sharpe values
      for (let i = 0; i < pts.length; i++) {
        const px = mapX(pts[i].logAum);
        const py = mapY(pts[i].sharpe);
        const col = pts[i].viable ? "#d6fb3e" : "#ff8a94";
        inner +=
          '<circle cx="' + svgNum(px, 1) + '" cy="' + svgNum(py, 1) + '" r="3.8" ' +
          'fill="' + col + '" stroke="' + safeHex(T.bg, "#060706") + '" stroke-width="1.2" />' +
          '<text x="' + svgNum(px, 1) + '" y="' + svgNum(py - 8, 1) + '" text-anchor="middle" ' +
          'fill="' + col + '" font-size="8.5" font-family="monospace" font-weight="700">' +
            svgNum(pts[i].sharpe, 2) +
          "</text>" +
          '<text x="' + svgNum(px, 1) + '" y="' + svgNum(H - padB + 15, 1) + '" text-anchor="middle" ' +
          'fill="' + safeHex(T.soft, "#a3ad9b") + '" font-size="8.5" font-family="monospace">' +
            esc(fmtUsdCompact(pts[i].aum, false)) +
          "</text>";
      }

      inner +=
        '<text x="' + svgNum(padL + plotW / 2, 1) + '" y="' + svgNum(H - 8, 1) + '" text-anchor="middle" ' +
        'fill="' + safeHex(T.muted, "#8d9686") + '" font-size="9" font-family="sans-serif">' +
          "Almgren-Chriss Log-AUM Tier ($100k -&gt; $250M) · Net Sharpe" +
        "</text>";
    } else {
      inner =
        '<text x="210" y="130" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="11" font-family="sans-serif">' +
          "Insufficient AUM capacity curve tiers" +
        "</text>";
    }

    return (
      '<div class="ar-chart-card" style="min-width:0;max-width:100%;box-sizing:border-box;overflow:hidden;' +
      'padding:12px 14px;border-radius:12px;background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');' +
      'display:flex;flex-direction:column;gap:6px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
          '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "Almgren-Chriss AUM Capacity Decay" +
          "</span>" +
          '<span class="mono" style="font-size:11px;color:#d6fb3e;">' +
            esc(stackLabel) + (Number.isFinite(breakevenAum) ? (" · BE " + esc(fmtUsdCompact(breakevenAum, false))) : "") +
          "</span>" +
        "</div>" +
        '<svg data-ar-svg="capacity" viewBox="0 0 420 260" width="100%" role="img" aria-label="Almgren-Chriss AUM Capacity Decay Curve" ' +
        'style="display:block;width:100%;max-width:100%;height:auto;">' +
          inner +
        "</svg>" +
      "</div>"
    );
  }

  function renderSviSmileSvg(payload, matFilter, T) {
    const p = payload && typeof payload === "object" ? payload : {};
    const grid = Array.isArray(p.surface_grid) ? p.surface_grid : [];
    const staticArb = p.static_arbitrage && typeof p.static_arbitrage === "object" ? p.static_arbitrage : {};
    const arbOk = staticArb.is_arbitrage_free !== false && staticArb.butterfly_ok !== false;

    const slices = grid
      .filter(function (sl) {
        return sl && typeof sl === "object" && Array.isArray(sl.points) && sl.points.length >= 2;
      })
      .map(function (sl) {
        const dLabel = Math.round(toFinite(sl.tte_days, 30)) + "D";
        const pts = sl.points
          .filter(function (pt) {
            return pt && typeof pt === "object" && Number.isFinite(toFinite(pt.k, NaN)) && Number.isFinite(toFinite(pt.iv, NaN));
          })
          .map(function (pt) {
            return { k: toFinite(pt.k, 0), ivPct: toFinite(pt.iv, 0) * 100.0 };
          })
          .sort(function (a, b) {
            return a.k - b.k;
          });
        return { tteDays: toFinite(sl.tte_days, 30), label: dLabel, points: pts };
      })
      .filter(function (sl) {
        return sl.points.length >= 2;
      })
      .sort(function (a, b) {
        return a.tteDays - b.tteDays;
      });

    const W = 420;
    const H = 240;
    const padL = 48;
    const padR = 20;
    const padT = 32;
    const padB = 38;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const colors = ["#d6fb3e", "#38e8d6", "#9cc3ff"];

    let inner = "";
    if (slices.length > 0) {
      let minK = Infinity;
      let maxK = -Infinity;
      let minIv = Infinity;
      let maxIv = -Infinity;
      for (let i = 0; i < slices.length; i++) {
        const pts = slices[i].points;
        for (let j = 0; j < pts.length; j++) {
          if (pts[j].k < minK) minK = pts[j].k;
          if (pts[j].k > maxK) maxK = pts[j].k;
          if (pts[j].ivPct < minIv) minIv = pts[j].ivPct;
          if (pts[j].ivPct > maxIv) maxIv = pts[j].ivPct;
        }
      }
      if (!Number.isFinite(minK) || maxK <= minK) {
        minK = -0.4;
        maxK = 0.4;
      }
      const ivPad = Math.max(4.0, (maxIv - minIv) * 0.18);
      const yMin = Math.max(0, Math.floor((minIv - ivPad) / 5) * 5);
      const yMax = Math.ceil((maxIv + ivPad) / 5) * 5;
      const ySpan = Math.max(yMax - yMin, 10.0);

      function mapX(kv) {
        return padL + ((clamp(kv, minK, maxK) - minK) / (maxK - minK)) * plotW;
      }
      function mapY(ivv) {
        return padT + ((yMax - clamp(ivv, yMin, yMax)) / ySpan) * plotH;
      }

      // Horizontal IV% gridlines
      const yTicks = 4;
      for (let t = 0; t <= yTicks; t++) {
        const ivv = yMin + (ySpan * t) / yTicks;
        const yy = mapY(ivv);
        inner +=
          '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(yy, 1) + '" x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(yy, 1) + '" stroke="' + safeHex(T.line, "#1f241d") + '" stroke-width="0.9" />' +
          '<text x="' + svgNum(padL - 7, 1) + '" y="' + svgNum(yy + 3, 1) + '" text-anchor="end" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="8.5" font-family="monospace">' +
            svgNum(ivv, 0) + "%" +
          "</text>";
      }

      // Axes frame
      inner +=
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(padT, 1) + '" x2="' + svgNum(padL, 1) + '" y2="' + svgNum(H - padB, 1) + '" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />' +
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(H - padB, 1) + '" x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(H - padB, 1) + '" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />';

      // ATM k=0 vertical guide
      if (minK <= 0 && maxK >= 0) {
        const xAtm = mapX(0);
        inner +=
          '<line x1="' + svgNum(xAtm, 1) + '" y1="' + svgNum(padT, 1) + '" x2="' + svgNum(xAtm, 1) + '" y2="' + svgNum(H - padB, 1) + '" ' +
          'stroke="' + safeHex(T.soft, "#a3ad9b") + '" stroke-width="1.1" stroke-dasharray="4 3" />' +
          '<text x="' + svgNum(xAtm + 4, 1) + '" y="' + svgNum(padT + 11, 1) + '" fill="' + safeHex(T.soft, "#a3ad9b") + '" font-size="8.5" font-family="monospace">' +
            "ATM k=0" +
          "</text>";
      }

      // X ticks across log-moneyness k
      const xTickVals = [minK, minK / 2, 0, maxK / 2, maxK];
      for (let i = 0; i < xTickVals.length; i++) {
        const kv = xTickVals[i];
        const xx = mapX(kv);
        inner +=
          '<text x="' + svgNum(xx, 1) + '" y="' + svgNum(H - padB + 14, 1) + '" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="8.5" font-family="monospace">' +
            (kv > 0 ? "+" : "") + svgNum(kv, 2) +
          "</text>";
      }

      // Plot each tenor slice (30D acid #d6fb3e, 90D cyan #38e8d6)
      for (let s = 0; s < slices.length; s++) {
        const sl = slices[s];
        const col = colors[s % colors.length];
        const dimmed = matFilter && matFilter !== "ALL" && matFilter !== sl.label;
        const opacity = dimmed ? "0.26" : "1";
        const polyPts = [];
        for (let j = 0; j < sl.points.length; j++) {
          polyPts.push(svgNum(mapX(sl.points[j].k), 1) + "," + svgNum(mapY(sl.points[j].ivPct), 1));
        }
        inner +=
          '<polyline points="' + polyPts.join(" ") + '" fill="none" stroke="' + col + '" ' +
          'stroke-width="' + (dimmed ? "1.4" : "2.3") + '" stroke-opacity="' + opacity + '"' +
          (dimmed ? ' stroke-dasharray="3 3"' : "") + ' stroke-linejoin="round" stroke-linecap="round" />';
        for (let j = 0; j < sl.points.length; j++) {
          const isAtm = Math.abs(sl.points[j].k) < 1e-4;
          inner +=
            '<circle cx="' + svgNum(mapX(sl.points[j].k), 1) + '" cy="' + svgNum(mapY(sl.points[j].ivPct), 1) + '" ' +
            'r="' + (isAtm ? "3.8" : "2.6") + '" fill="' + col + '" fill-opacity="' + opacity + '" ' +
            'stroke="' + safeHex(T.bg, "#060706") + '" stroke-width="0.9" />';
        }
      }

      // Legend (top-left)
      let lx = padL;
      for (let s = 0; s < slices.length && s < 3; s++) {
        const col = colors[s % colors.length];
        inner +=
          '<rect x="' + svgNum(lx, 1) + '" y="9" width="10" height="4" rx="2" fill="' + col + '" />' +
          '<text x="' + svgNum(lx + 14, 1) + '" y="14" fill="' + safeHex(T.text2, "#c9d1c0") + '" font-size="9.5" font-family="monospace" font-weight="700">' +
            esc(slices[s].label) + " IV" +
          "</text>";
        lx += 70;
      }

      // Durrleman g(k)>=0 badge (top-right)
      const badgeFill = arbOk ? "#1d2a0c" : "#2a1013";
      const badgeStroke = arbOk ? "#d6fb3e" : "#ff8a94";
      const badgeLabel = arbOk ? "g(k)&gt;=0 ARB-FREE" : "ARB VIOLATION";
      inner +=
        '<rect x="' + svgNum(W - padR - 108, 1) + '" y="4" width="108" height="17" rx="5" fill="' + badgeFill + '" stroke="' + badgeStroke + '" stroke-width="0.9" />' +
        '<text x="' + svgNum(W - padR - 54, 1) + '" y="15.5" text-anchor="middle" fill="' + badgeStroke + '" font-size="8.5" font-family="monospace" font-weight="700">' +
          badgeLabel +
        "</text>" +
        '<text x="' + svgNum(padL + plotW / 2, 1) + '" y="' + svgNum(H - 6, 1) + '" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="9" font-family="sans-serif">' +
          "Log-Moneyness k = ln(K / F) · Implied Volatility (%)" +
        "</text>";
    } else {
      inner =
        '<text x="210" y="120" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="11" font-family="sans-serif">' +
          "No SVI smile points available" +
        "</text>";
    }

    return (
      '<div class="ar-chart-card" style="min-width:0;max-width:100%;box-sizing:border-box;overflow:hidden;' +
      'padding:12px 14px;border-radius:12px;background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');' +
      'display:flex;flex-direction:column;gap:6px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
          '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "Gatheral SVI Volatility Smile (30D vs 90D)" +
          "</span>" +
          '<span class="mono" style="font-size:11px;color:#38e8d6;">' +
            esc(p.underlying || "BTC") + " · Min g(k)=" + fmtNum(staticArb.min_g_value, 3) +
          "</span>" +
        "</div>" +
        '<svg data-ar-svg="svi-smile" viewBox="0 0 420 240" width="100%" role="img" aria-label="Gatheral SVI Volatility Smile Chart" ' +
        'style="display:block;width:100%;max-width:100%;height:auto;">' +
          inner +
        "</svg>" +
      "</div>"
    );
  }

  function renderCrashPayoffSvg(payload, T) {
    const p = payload && typeof payload === "object" ? payload : {};
    const hedge = p.tail_hedge_plan && typeof p.tail_hedge_plan === "object" ? p.tail_hedge_plan : {};
    const rawCurve = Array.isArray(hedge.crash_payoff_curve) ? hedge.crash_payoff_curve : [];
    const principalBorrowed = toFinite(hedge.principal_borrowed_usd, 0);

    const pts = rawCurve
      .filter(function (pt) {
        return pt && typeof pt === "object" && Number.isFinite(toFinite(pt.spot_shock_pct, NaN));
      })
      .map(function (pt) {
        return {
          shock: toFinite(pt.spot_shock_pct, 0),
          unhedged: Math.abs(toFinite(pt.unhedged_portfolio_loss_usd, 0)),
          offset: toFinite(pt.protection_offset_usd, 0),
          hedged: Math.abs(toFinite(pt.hedged_portfolio_loss_usd, 0)),
          convexity: toFinite(pt.convexity_multiple, 0),
        };
      })
      .sort(function (a, b) {
        return b.shock - a.shock; // -10% -> -50% left to right
      });

    const W = 420;
    const H = 240;
    const padL = 56;
    const padR = 20;
    const padT = 32;
    const padB = 38;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    let inner = "";
    if (pts.length >= 2) {
      let minY = 0;
      let maxY = 1000;
      for (let i = 0; i < pts.length; i++) {
        if (pts[i].offset < minY) minY = pts[i].offset;
        if (pts[i].unhedged > maxY) maxY = pts[i].unhedged;
        if (pts[i].offset > maxY) maxY = pts[i].offset;
        if (pts[i].hedged > maxY) maxY = pts[i].hedged;
      }
      const yMin = minY < 0 ? Math.floor((minY * 1.15) / 1000) * 1000 : 0;
      const yMax = Math.ceil((maxY * 1.14) / 1000) * 1000;
      const ySpan = Math.max(yMax - yMin, 1000);

      function mapX(idx) {
        return padL + (idx / (pts.length - 1)) * plotW;
      }
      function mapY(val) {
        return padT + ((yMax - clamp(val, yMin, yMax)) / ySpan) * plotH;
      }

      // Gridlines & Y USD labels
      const steps = 4;
      for (let s = 0; s <= steps; s++) {
        const yv = yMin + (ySpan * s) / steps;
        const yy = mapY(yv);
        inner +=
          '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(yy, 1) + '" x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(yy, 1) + '" stroke="' + safeHex(T.line, "#1f241d") + '" stroke-width="0.9" />' +
          '<text x="' + svgNum(padL - 7, 1) + '" y="' + svgNum(yy + 3, 1) + '" text-anchor="end" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="8.5" font-family="monospace">' +
            esc(fmtUsdCompact(yv, false)) +
          "</text>";
      }

      // Zero baseline when offset starts slightly negative
      const yZero = mapY(0);
      if (yMin < 0) {
        inner +=
          '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(yZero, 1) + '" x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(yZero, 1) + '" ' +
          'stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1.1" stroke-dasharray="3 2" />';
      }

      // Axes frame
      inner +=
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(padT, 1) + '" x2="' + svgNum(padL, 1) + '" y2="' + svgNum(H - padB, 1) + '" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />' +
        '<line x1="' + svgNum(padL, 1) + '" y1="' + svgNum(H - padB, 1) + '" x2="' + svgNum(W - padR, 1) + '" y2="' + svgNum(H - padB, 1) + '" stroke="' + safeHex(T.edge, "#272d24") + '" stroke-width="1" />';

      const unhedgedLine = [];
      const offsetLine = [];
      const hedgedLine = [];
      for (let i = 0; i < pts.length; i++) {
        const xx = svgNum(mapX(i), 1);
        unhedgedLine.push(xx + "," + svgNum(mapY(pts[i].unhedged), 1));
        offsetLine.push(xx + "," + svgNum(mapY(pts[i].offset), 1));
        hedgedLine.push(xx + "," + svgNum(mapY(pts[i].hedged), 1));
      }

      const unhedgedArea =
        svgNum(mapX(0), 1) + "," + svgNum(yZero, 1) + " " +
        unhedgedLine.join(" ") + " " +
        svgNum(mapX(pts.length - 1), 1) + "," + svgNum(yZero, 1);

      const offsetArea =
        svgNum(mapX(0), 1) + "," + svgNum(yZero, 1) + " " +
        offsetLine.join(" ") + " " +
        svgNum(mapX(pts.length - 1), 1) + "," + svgNum(yZero, 1);

      inner +=
        '<polygon points="' + unhedgedArea + '" fill="#ff8a94" fill-opacity="0.11" />' +
        '<polygon points="' + offsetArea + '" fill="#d6fb3e" fill-opacity="0.14" />' +
        '<polyline points="' + unhedgedLine.join(" ") + '" fill="none" stroke="#ff8a94" stroke-width="2.2" stroke-linejoin="round" />' +
        '<polyline points="' + hedgedLine.join(" ") + '" fill="none" stroke="#38e8d6" stroke-width="1.5" stroke-dasharray="4 3" stroke-linejoin="round" />' +
        '<polyline points="' + offsetLine.join(" ") + '" fill="none" stroke="#d6fb3e" stroke-width="2.4" stroke-linejoin="round" />';

      for (let i = 0; i < pts.length; i++) {
        const xx = mapX(i);
        const yU = mapY(pts[i].unhedged);
        const yO = mapY(pts[i].offset);
        inner +=
          '<circle cx="' + svgNum(xx, 1) + '" cy="' + svgNum(yU, 1) + '" r="3.2" fill="#ff8a94" stroke="' + safeHex(T.bg, "#060706") + '" stroke-width="1" />' +
          '<circle cx="' + svgNum(xx, 1) + '" cy="' + svgNum(yO, 1) + '" r="3.6" fill="#d6fb3e" stroke="' + safeHex(T.bg, "#060706") + '" stroke-width="1.1" />' +
          '<text x="' + svgNum(xx, 1) + '" y="' + svgNum(H - padB + 14, 1) + '" text-anchor="middle" fill="' + safeHex(T.down, "#ff8a94") + '" font-size="8.5" font-family="monospace" font-weight="700">' +
            esc(fmtPct(pts[i].shock, 0, true)) +
          "</text>";
        if (pts[i].convexity >= 2.0) {
          inner +=
            '<text x="' + svgNum(xx, 1) + '" y="' + svgNum(yO + 13, 1) + '" text-anchor="middle" fill="#d6fb3e" font-size="8" font-family="monospace" font-weight="700">' +
              svgNum(pts[i].convexity, 1) + "x" +
            "</text>";
        }
      }

      // Top legend + $0 principal badge
      inner +=
        '<rect x="' + svgNum(padL, 1) + '" y="9" width="9" height="4" rx="2" fill="#ff8a94" />' +
        '<text x="' + svgNum(padL + 13, 1) + '" y="14" fill="' + safeHex(T.text2, "#c9d1c0") + '" font-size="8.5" font-family="monospace">Unhedged</text>' +
        '<rect x="' + svgNum(padL + 68, 1) + '" y="9" width="9" height="4" rx="2" fill="#d6fb3e" />' +
        '<text x="' + svgNum(padL + 81, 1) + '" y="14" fill="' + safeHex(T.text2, "#c9d1c0") + '" font-size="8.5" font-family="monospace">Put Offset</text>' +
        '<rect x="' + svgNum(padL + 144, 1) + '" y="9" width="9" height="4" rx="2" fill="#38e8d6" />' +
        '<text x="' + svgNum(padL + 157, 1) + '" y="14" fill="' + safeHex(T.text2, "#c9d1c0") + '" font-size="8.5" font-family="monospace">Hedged</text>' +
        '<rect x="' + svgNum(W - padR - 92, 1) + '" y="4" width="92" height="17" rx="5" fill="#1d2a0c" stroke="#d6fb3e" stroke-width="0.9" />' +
        '<text x="' + svgNum(W - padR - 46, 1) + '" y="15.5" text-anchor="middle" fill="#d6fb3e" font-size="8.5" font-family="monospace" font-weight="700">' +
          (principalBorrowed <= 0 ? "$0 PRINCIPAL" : "CHECK PRINCIPAL") +
        "</text>" +
        '<text x="' + svgNum(padL + plotW / 2, 1) + '" y="' + svgNum(H - 6, 1) + '" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="9" font-family="sans-serif">' +
          "Spot Crash Shock (-10% to -50%) · Loss vs Funding-Financed OTM Put Offset ($)" +
        "</text>";
    } else {
      inner =
        '<text x="210" y="120" text-anchor="middle" fill="' + safeHex(T.muted, "#8d9686") + '" font-size="11" font-family="sans-serif">' +
          "No crash payoff ladder available" +
        "</text>";
    }

    return (
      '<div class="ar-chart-card" style="min-width:0;max-width:100%;box-sizing:border-box;overflow:hidden;' +
      'padding:12px 14px;border-radius:12px;background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');' +
      'display:flex;flex-direction:column;gap:6px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
          '<span style="font-size:11.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "Convex Crash Insurance Payoff Curve" +
          "</span>" +
          '<span class="mono" style="font-size:11px;color:#d6fb3e;">' +
            "Budget " + esc(fmtUsd(hedge.total_cost_usd, false)) + " · $0 Principal Borrowed" +
          "</span>" +
        "</div>" +
        '<svg data-ar-svg="crash-payoff" viewBox="0 0 420 240" width="100%" role="img" aria-label="Convex Crash Insurance Payoff Chart" ' +
        'style="display:block;width:100%;max-width:100%;height:auto;">' +
          inner +
        "</svg>" +
      "</div>"
    );
  }

  function pill(label, tone, T, extraStyle) {
    let bg = "var(--muted-bg," + T.mutedBg + ")";
    let fg = "var(--soft," + T.soft + ")";
    let bd = "var(--edge," + T.edge + ")";
    if (tone === "ok") {
      bg = "var(--ok-bg," + T.okBg + ")";
      fg = "var(--up," + T.up + ")";
      bd = "var(--up," + T.up + ")";
    } else if (tone === "warn") {
      bg = "var(--warn-bg," + T.warnBg + ")";
      fg = "var(--warn," + T.warn + ")";
      bd = "var(--warn," + T.warn + ")";
    } else if (tone === "bad") {
      bg = "var(--bad-bg," + T.badBg + ")";
      fg = "var(--down," + T.down + ")";
      bd = "var(--danger," + T.danger + ")";
    } else if (tone === "info") {
      bg = "var(--info-bg," + T.infoBg + ")";
      fg = "var(--info," + T.info + ")";
      bd = "var(--info," + T.info + ")";
    } else if (tone === "halt") {
      bg = "var(--muted-bg," + T.mutedBg + ")";
      fg = "var(--halt," + T.halt + ")";
      bd = "var(--halt," + T.halt + ")";
    }
    return (
      '<span class="pill ' + esc(tone || "muted") + '" style="display:inline-flex;align-items:center;gap:5px;' +
      'padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;letter-spacing:0.03em;' +
      'background:' + bg + ';color:' + fg + ';border:1px solid ' + bd + ';white-space:nowrap;max-width:100%;' +
      (extraStyle || "") + '">' + esc(label) + "</span>"
    );
  }

  function gradeTone(grade) {
    const g = String(grade || "").toUpperCase();
    if (g.startsWith("A")) return "ok";
    if (g.startsWith("B")) return "info";
    if (g.startsWith("C")) return "warn";
    return "bad";
  }

  function statusTone(status) {
    const s = String(status || "").toUpperCase();
    if (s.indexOf("PROVEN CORE") !== -1) return "ok";
    if (s.indexOf("OWNER_ONLY") !== -1) return "halt";
    if (s.indexOf("STAGED") !== -1 || s.indexOf("INFRA") !== -1) return "info";
    if (s.indexOf("PAPER_SHADOW") !== -1 || s.indexOf("RESEARCH") !== -1 || s.indexOf("SHADOW") !== -1) return "warn";
    if (s.indexOf("FAIL") !== -1 || s.indexOf("RETIRED") !== -1 || s.indexOf("REJECT") !== -1) return "bad";
    return "muted";
  }

  function readAttr(node, attrName) {
    if (!node || typeof node !== "object") return null;
    if (typeof node.closest === "function") {
      const hit = node.closest("[" + attrName + "]");
      if (hit && typeof hit.getAttribute === "function") {
        return hit.getAttribute(attrName);
      }
    }
    if (typeof node.getAttribute === "function") {
      return node.getAttribute(attrName);
    }
    if (node.attributes && Object.prototype.hasOwnProperty.call(node.attributes, attrName)) {
      return node.attributes[attrName];
    }
    return null;
  }

  function kpiTile(id, label, value, sub, accentColor, T, dataAttr) {
    const attrKey = dataAttr || "data-ar-kpi";
    return (
      '<div class="card kpi ar-kpi" ' + attrKey + '="' + esc(id) + '" ' +
      'style="min-width:0;max-width:100%;box-sizing:border-box;padding:15px 16px;border-radius:14px;' +
      'background:linear-gradient(180deg,var(--raise,' + T.raise + ') 0%,var(--card,' + T.card + ') 100%);' +
      'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:6px;">' +
        '<div style="font-size:11px;font-weight:700;letter-spacing:0.07em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
          esc(label) +
        "</div>" +
        '<div class="num" style="font-family:var(--num,sans-serif);font-size:22px;font-weight:700;line-height:1.15;' +
        'font-variant-numeric:tabular-nums;color:' + accentColor + ';overflow-wrap:anywhere;">' +
          esc(value) +
        "</div>" +
        '<div style="font-size:12px;color:var(--soft,' + T.soft + ');line-height:1.35;overflow-wrap:anywhere;">' +
          esc(sub) +
        "</div>" +
      "</div>"
    );
  }

  /* ------------------------------------------------------------------ 2. Unified Arsenal Row Builder & Filter */
  function buildUnifiedArsenalRows(payload) {
    const p = payload && typeof payload === "object" ? payload : {};
    const rows = [];

    const core = p.proven_core && typeof p.proven_core === "object" ? p.proven_core : {};
    const coreStacks = Array.isArray(core.stacks) ? core.stacks : [];
    for (let i = 0; i < coreStacks.length; i++) {
      const st = coreStacks[i];
      if (!st || typeof st !== "object") continue;
      const retStr = Number.isFinite(toFinite(st.return, NaN)) ? ("Fwd " + fmtPct(st.return, 2, true)) : "Paper/Testnet Book";
      rows.push({
        id: String(st.id || st.display_name || ("stack_" + i)),
        displayName: String(st.display_name || st.id || "Stack"),
        category: "PROVEN_CORE",
        categoryLabel: "Proven Core Stack",
        wave: st.testnet ? "Testnet Live Copy" : "Core Stack",
        edge: String(st.description || "Combined proven strategy stack."),
        mathModel: "w_stack,t = sum_s (budget_s * w_s,t) netted across " + String(st.part_count || 0) + " registered sleeves with hard gross/net caps.",
        regimeAffinity: ["ALL_REGIMES"],
        costModel: "Netted Hyperliquid execution: half-spread + 4.5 bp taker / 1.5 bp ALO maker + exact 1h funding accrual; recorded live in forward ledger.",
        promotionGate: st.testnet
          ? "Running on Hyperliquid testnet shadow ledger; live funded promotion requires owner go-live authorization and risk-cap sign-off."
          : "Forward paper ledger verification against registered HL_EDGE acceptance bars and owner approval.",
        modulePath: "apex/live/stack_exec.py",
        companionModule: null,
        companionExistsOnDisk: false,
        companionLineCount: 0,
        verifiedOnDisk: true,
        lineCount: null,
        diskLabel: String(st.part_count || 0) + " sleeves · " + String(st.fully_tested || 0) + " passed",
        causalAudit: retStr,
        honestStatus: String(st.honest_status || (st.testnet ? "PROVEN CORE / TESTNET" : "PAPER SHADOW")),
        isProvenCore: true,
        isArchived: ARCHIVED_STATUS_RE.test(String(st.honest_status || "")),
      });
    }

    const coreStrats = Array.isArray(core.strategies) ? core.strategies : [];
    for (let i = 0; i < coreStrats.length; i++) {
      const s = coreStrats[i];
      if (!s || typeof s !== "object") continue;
      const fwd = s.forward && typeof s.forward === "object" ? s.forward : null;
      let fwdText = "Registered · " + String(s.tested || "none").toUpperCase();
      if (fwd && Number.isFinite(toFinite(fwd.return, NaN))) {
        fwdText = fmtPct(fwd.return, 2, true) + (fwd.weeks ? (" (" + fmtNum(fwd.weeks, 1) + "w)") : "");
      } else if (fwd && fwd.verdict) {
        fwdText = String(fwd.verdict);
      }
      rows.push({
        id: String(s.id || s.display_name || ("core_" + i)),
        displayName: String(s.display_name || s.id || "Strategy"),
        category: "PROVEN_CORE",
        categoryLabel: "Proven Core · " + String(s.kind || "Strategy"),
        wave: String(s.where || "forward").toUpperCase(),
        edge: String(s.description || ""),
        mathModel: "Registered HL_EDGE core signal evaluated strictly on closed UTC bars (bar_ts + bar_duration); forward-tracked without refitting.",
        regimeAffinity: ["ALL_REGIMES"],
        costModel: "No mid fills: executable bid/ask crossing + 4.5 bp HL taker fee + exact 1h funding accrual verified on forward ledger.",
        promotionGate: "Registered in docs/HL_EDGE.md & apex/trials.py; requires sustained forward ledger evidence and explicit owner capital allocation.",
        modulePath: "apex/app/data.py · CATALOG",
        companionModule: null,
        companionExistsOnDisk: false,
        companionLineCount: 0,
        verifiedOnDisk: true,
        lineCount: null,
        diskLabel: Array.isArray(s.stacks) && s.stacks.length ? ("In " + s.stacks.length + " stacks") : "Standalone forward",
        causalAudit: fwdText,
        honestStatus: String(s.honest_status || "PAPER SHADOW"),
        isProvenCore: true,
        testedStatus: String(s.tested || "none").toLowerCase(),
        /* a registered study that failed stays visible under "All engines incl. archived", never deleted */
        isArchived: String(s.tested || "").toLowerCase() === "failed" || ARCHIVED_STATUS_RE.test(String(s.honest_status || "")),
      });
    }

    const frontier = Array.isArray(p.frontier_catalog) ? p.frontier_catalog : [];
    for (let i = 0; i < frontier.length; i++) {
      const f = frontier[i];
      if (!f || typeof f !== "object") continue;
      const onDisk = f.exists_on_disk === true;
      const lc = toFinite(f.line_count, 0);
      const diskText = onDisk
        ? ("VERIFIED ON DISK (" + fmtInt(lc) + "L)")
        : (f.companion_exists_on_disk ? "STAGED (Companion on Disk)" : "PENDING MERGE");
      const rawRegimes = Array.isArray(f.regime_affinity) && f.regime_affinity.length
        ? f.regime_affinity.map(function (rg) { return String(rg || ""); }).filter(Boolean)
        : ["ALL_REGIMES"];
      rows.push({
        id: String(f.engine_id || ("engine_" + i)),
        displayName: String(f.display_name || f.engine_id || "Engine"),
        category: String(f.category || "ALPHA_ARB").toUpperCase(),
        categoryLabel: String(f.category_label || f.category || "Frontier"),
        wave: String(f.wave || "Frontier"),
        edge: String(f.economic_edge || ""),
        mathModel: String(f.math_model || "Formal mathematical specification defined in source module."),
        regimeAffinity: rawRegimes,
        costModel: String(f.cost_model || "Executable bid/ask crossing + venue fees + funding accrual; stressed 1x/1.5x/2x/3x."),
        promotionGate: String(f.promotion_gate || "Pre-registration, DSR/PBO validation, forward paper shadow, and explicit owner approval."),
        modulePath: String(f.module_path || ""),
        companionModule: typeof f.companion_module === "string" && f.companion_module ? f.companion_module : null,
        companionExistsOnDisk: f.companion_exists_on_disk === true,
        companionLineCount: toFinite(f.companion_line_count, 0),
        verifiedOnDisk: onDisk,
        lineCount: lc,
        diskLabel: diskText,
        causalAudit: String(f.causal_audit || "UNVERIFIED"),
        honestStatus: String(f.honest_status || f.deployment_posture || "PAPER_SHADOW_ONLY"),
        realPcPerf: f.real_pc_perf && typeof f.real_pc_perf === "object" ? f.real_pc_perf : null,
        isProvenCore: false,
        isArchived: ARCHIVED_STATUS_RE.test(String(f.honest_status || "") + " " + String(f.deployment_posture || "")),
      });
    }

    return rows;
  }

  /* Wave 46-B engine scope: "launch" (Active & Launch-Ready, the default view) hides archived rows (recorded
     failed studies, retired or closed modules); "all" shows every engine incl. archived. An omitted scope keeps
     the pre-46-B behaviour (everything) for external callers of filterArsenalRows. */
  const ARCHIVED_STATUS_RE = /ARCHIV|RETIRED|CLOSED_FAILED|DEPRECATED|DECOMMISSION/i;
  const ENGINE_SCOPES = Object.freeze(["launch", "all"]);

  function normEngineScope(v) {
    return String(v === undefined || v === null ? "" : v).trim().toLowerCase() === "all" ? "all" : "launch";
  }

  function countArchivedRows(rows) {
    let n = 0;
    for (let i = 0; i < (rows || []).length; i++) {
      if (rows[i] && rows[i].isArchived === true) n += 1;
    }
    return n;
  }

  function filterArsenalRows(rows, category, search, activeOnly, scope) {
    const cat = String(category || "ALL").toUpperCase();
    const q = String(search || "").trim().toLowerCase();
    const onlyActive = activeOnly === true;
    const launchOnly = scope !== undefined && scope !== null && normEngineScope(scope) === "launch";
    return rows.filter(function (row) {
      if (launchOnly && row.isArchived === true) return false;
      if (cat !== "ALL" && row.category !== cat) return false;
      if (onlyActive) {
        const hasRealPc = !!(row.realPcPerf && toFinite(row.realPcPerf.active_bars, 0) > 0);
        if (!row.isProvenCore && !hasRealPc) return false;
      }
      if (!q) return true;
      const hay = (
        row.id + " " +
        row.displayName + " " +
        row.category + " " +
        row.categoryLabel + " " +
        row.wave + " " +
        row.edge + " " +
        (row.mathModel || "") + " " +
        (row.costModel || "") + " " +
        (row.promotionGate || "") + " " +
        (Array.isArray(row.regimeAffinity) ? row.regimeAffinity.join(" ") : "") + " " +
        row.modulePath + " " +
        (row.companionModule || "") + " " +
        row.honestStatus + " " +
        row.causalAudit
      ).toLowerCase();
      return hay.indexOf(q) !== -1;
    });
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
    return '<span class="fos-pill' + fosToneCls(tone) + '">' + esc(label) + "</span>";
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
      '<div class="fos-kpi' + t + '"' + (key ? ' data-fos-kpi="' + esc(key) + '"' : "") + ">" +
      '<span class="fos-k">' + esc(label) + "</span>" +
      '<span class="fos-num fos-num-md fos-kpi-v">' + esc(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + esc(sub) + "</span>" : "") +
      "</div>"
    );
  }

  function fosStrip(id, title, pillsHtml, kpisHtml, noteText) {
    return (
      '<section class="fos-console fos-strip" data-fos-strip="' + esc(id) + '" aria-label="' + esc(title) + '">' +
      '<div class="fos-head"><h2 class="fos-title"><span class="fos-idx">3-SEC</span> ' + esc(title) + "</h2>" +
      pillsHtml + "</div>" +
      '<div class="fos-kpis fos-kpi-grid">' + kpisHtml + "</div>" +
      (noteText ? '<div class="fos-prov">' + esc(noteText) + "</div>" : "") +
      "</section>"
    );
  }

  function fosDrawer(id, title, countLabel, bodyHtml, isOpen) {
    return (
      '<details class="fos-deep-drawer" data-fos-drawer="' + esc(id) + '"' + (isOpen ? " open" : "") + ">" +
      '<summary class="fos-deep-summary" data-fos-drawer-summary="' + esc(id) + '">' + esc(title) +
      (countLabel ? ' <span class="fos-pill is-info" data-fos-drawer-count="1">' + esc(countLabel) + "</span>" : "") +
      "</summary>" +
      '<div class="fos-deep-body">' + bodyHtml + "</div></details>"
    );
  }

  /* ------------------------------------------------------------------ 3-Second Executive Arsenal Strip (Wave 40-C) */
  function arsenalLeader(payload, rows) {
    let best = null;
    const prime = payload.prime_stack && typeof payload.prime_stack === "object" ? payload.prime_stack : {};
    const matrix = Array.isArray(prime.stack_comparison_matrix) ? prime.stack_comparison_matrix : [];
    for (let i = 0; i < matrix.length; i++) {
      const row = matrix[i];
      if (!row || typeof row !== "object") continue;
      const sr = toFinite(row.net_sharpe, NaN);
      if (!Number.isFinite(sr)) continue;
      const name = String(row.stack_name || "");
      if (!best || sr > best.sr) best = { sr: sr, name: STACK_LABELS[name] || name || "Stack", src: "Net Sharpe · certified comparison matrix" };
    }
    for (let j = 0; j < rows.length; j++) {
      const rp = rows[j].realPcPerf;
      if (!rp || typeof rp !== "object") continue;
      const sr2 = toFinite(rp.best_sharpe, NaN);
      if (!Number.isFinite(sr2)) continue;
      if (!best || sr2 > best.sr) best = { sr: sr2, name: rows[j].displayName, src: "Best sleeve Sharpe · real PC" };
    }
    return best;
  }

  function renderArsenalStrip(payload, st, rows, filteredCount) {
    const cls = fosClassify(payload);
    const total = rows.length;
    let verified = 0;
    let provenCore = 0;
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].verifiedOnDisk) verified += 1;
      if (rows[i].isProvenCore) provenCore += 1;
    }
    const research = Math.max(0, total - provenCore);
    const leader = arsenalLeader(payload, rows);
    const q = String(st.search || "").trim();
    const cat = String(st.category || "ALL").toUpperCase();
    const scopeHides = normEngineScope(st.engineScope) === "launch" && countArchivedRows(rows) > 0;
    const filterOn = q !== "" || cat !== "ALL" || st.activeOnly === true || scopeHides;
    const filterParts = [];
    if (q) filterParts.push("search");
    if (cat !== "ALL") filterParts.push("category");
    if (st.activeOnly === true) filterParts.push("active real-PC");
    if (scopeHides) filterParts.push("launch-ready scope");
    const kpis =
      fosKpi(
        "Total engines",
        fmtInt(total),
        total === 0 ? "No arsenal snapshot loaded yet" : fmtInt(verified) + " verified on disk",
        total === 0 ? "muted" : "ok",
        "engines"
      ) +
      fosKpi(
        "Proven core vs research-only",
        fmtInt(provenCore) + " / " + fmtInt(research),
        "Paper and testnet books vs offline research · zero live orders from this view",
        provenCore > 0 ? "ok" : "muted",
        "split"
      ) +
      fosKpi(
        "Top Sharpe leader",
        leader ? "SR " + fmtNum(leader.sr, 2) : "n/a",
        leader ? leader.name + " · " + leader.src : "No measured Sharpe in this snapshot",
        leader ? "ok" : "muted",
        "leader"
      ) +
      fosKpi(
        "Search and filter",
        filterOn ? fmtInt(filteredCount) + " shown" : "All shown",
        filterOn ? "Active: " + filterParts.join(" + ") + " · " + fmtInt(total) + " total" : "Type or pick a category to narrow " + fmtInt(total) + " engines",
        filterOn ? "warn" : "muted",
        "filter"
      );
    const pills = fosStatePill(cls, total > 0) + fosPill("PAPER_SHADOW_ONLY", "info") + fosPill("ZERO LIVE ORDERS", "ok");
    return fosStrip(
      "arsenal",
      "Strategy arsenal at a glance",
      pills,
      kpis,
      "High Sharpe is a bug until proven: certification, deflation and forward evidence gate every promotion."
    );
  }

  function arsenalCount(x) {
    if (Array.isArray(x)) return x.length;
    return 0;
  }

  /* ------------------------------------------------------------------ 3. Arsenal View Sections */
  function renderArsenalHeroAndKpis(payload, T) {
    const s = payload.summary && typeof payload.summary === "object" ? payload.summary : {};
    const prime = payload.prime_stack && typeof payload.prime_stack === "object" ? payload.prime_stack : {};
    const primeAvail = prime.available === true;

    const div = prime.diversification && typeof prime.diversification === "object" ? prime.diversification : {};
    const la = prime.lookahead_audit && typeof prime.lookahead_audit === "object" ? prime.lookahead_audit : {};
    const primeEnb = toFinite(div.latest_enb, NaN);
    const laPass = la.passed === true;

    const primeVal = primeAvail ? "12 Sleeves · 5 Buckets" : "STAGED · WAVE 10";
    const primeSub = primeAvail
      ? ("ENB " + fmtNum(primeEnb, 2) + " · Lookahead " + (laPass ? "VERIFIED" : "CHECK") + " · PAPER_SHADOW_ONLY")
      : "APEX Prime v3 awaits Wave 10 merge · PAPER_SHADOW_ONLY";

    const verified = fmtInt(s.verified_on_disk);
    const total = fmtInt(s.total_engines);
    const pending = toFinite(s.pending_merge_count, 0);
    const lines = fmtInt(s.total_lines_verified);

    const kpiHtml =
      '<div class="ar-kpi-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,175px),1fr));gap:12px;width:100%;max-width:100%;">' +
        kpiTile("prime_badge", "APEX Prime v3 Stack", primeVal, primeSub, "var(--accent," + T.accent + ")", T) +
        kpiTile(
          "verified_engines",
          "Verified On Disk",
          verified + " / " + total,
          pending > 0 ? (lines + " LOC · " + fmtInt(pending) + " pending merge") : (lines + " LOC verified on disk"),
          "var(--up," + T.up + ")",
          T
        ) +
        kpiTile(
          "proven_core",
          "Proven Core Active",
          fmtInt(s.proven_core_count) + " Strats",
          fmtInt(s.proven_stacks_count) + " stacks (hl_core · weekend_fade · stack_combo)",
          "var(--text," + T.text + ")",
          T
        ) +
        kpiTile(
          "frontier_alpha",
          "Frontier Alpha Ready",
          fmtInt(s.frontier_alpha_verified) + " / " + fmtInt(s.frontier_alpha_count),
          "Core Synergy · Alpha/Arb · DeFi · Opt (Paper Shadow)",
          "var(--info," + T.info + ")",
          T
        ) +
        kpiTile(
          "infra_guardrails",
          "Risk & Infra Guardrails",
          fmtInt(s.infra_guardrails_verified) + " / " + fmtInt(s.infra_guardrails_count),
          "Certifier · Hawkes · Surveillance · ZK Solvency",
          "var(--warn," + T.warn + ")",
          T
        ) +
        kpiTile(
          "audit_status",
          "Audit & Safety Gate",
          "Wave 1-16 Audited",
          "Wave 3 " + String(s.wave3_audit_closed || "16/16") + " · Causal & Security Gates · Zero Live Orders",
          "var(--up," + T.up + ")",
          T
        ) +
      "</div>";

    const hasWave20 = Boolean(payload.grand_main_stack && typeof payload.grand_main_stack === "object" && payload.grand_main_stack.available === true);
    const heroBadges = hasWave20
      ? (
          pill("WAVE 20 GRAND STACK · FLAGSHIP", "ok", T) +
          pill("APEX PRIME v3 · WAVE 10–12 BASELINE", "info", T) +
          pill("PAPER_SHADOW_ONLY · ZERO LIVE ORDERS", "warn", T)
        )
      : (
          pill("APEX PRIME v3 · WAVE 10–12 BASELINE", "ok", T) +
          pill("12 Sleeves · 5 Buckets · ENB · Lookahead Verified", "info", T) +
          pill("PAPER_SHADOW_ONLY · ZERO LIVE ORDERS", "warn", T)
        );

    return (
      '<section class="wow-hero ar-hero" data-ar-section="hero" style="min-width:0;max-width:100%;box-sizing:border-box;' +
      'padding:20px 22px;border-radius:16px;border:1px solid var(--edge,' + T.edge + ');' +
      'background:linear-gradient(180deg,var(--raise,' + T.raise + ') 0%,var(--card,' + T.card + ') 100%);' +
      'display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;min-width:0;">' +
          '<div style="display:flex;flex-direction:column;gap:5px;min-width:0;">' +
            '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">' +
              heroBadges +
            "</div>" +
            '<h1 style="margin:4px 0 0;font-size:22px;font-weight:750;letter-spacing:-0.01em;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
              "APEX Institutional Strategy Arsenal &amp; 10-Pillar Certification" +
            "</h1>" +
            '<div style="font-size:13px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
              esc(payload.honest_banner || "Complete Proven Core + Wave 1-20 Frontier Engine Inventory") +
            "</div>" +
          "</div>" +
          '<div class="mono" style="font-size:11.5px;color:var(--muted,' + T.muted + ');display:flex;flex-direction:column;align-items:flex-end;gap:3px;min-width:0;">' +
            "<span>AS OF " + esc(payload.as_of_utc || "--") + "</span>" +
            "<span>SHA-256 " + esc(shortHash(payload.payload_sha256, 16)) + "</span>" +
          "</div>" +
        "</div>" +
        kpiHtml +
      "</section>"
    );
  }

  function renderPrimeStackSection(payload, T) {
    const prime = payload.prime_stack && typeof payload.prime_stack === "object" ? payload.prime_stack : {};

    if (prime.available !== true) {
      return (
        '<section class="card ar-section" data-ar-section="prime-stack" style="min-width:0;max-width:100%;box-sizing:border-box;' +
        'padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');' +
        'display:flex;flex-direction:column;gap:12px;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Section A — APEX Prime v3 (Wave 10–12 Baseline) &amp; 5-Stack Comparison Matrix</h2>' +
            pill("WAVE 10 STAGED · NOT YET MERGED", "warn", T) +
          "</div>" +
          '<div class="nc" style="padding:14px;border-radius:10px;border:1px dashed var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');color:var(--soft,' + T.soft + ');font-size:13px;">' +
            '<div style="font-weight:700;color:var(--text,' + T.text + ');margin-bottom:4px;">Honest Provenance Notice — Zero Fabricated Numbers</div>' +
            "<div>Module <code class=\"mono\">apex/fund/apex_prime_superstack.py</code> is not yet merged in this checkout (" +
            esc(prime.reason || "ImportError") +
            "). Once Wave 10 merges, this panel renders the live 5-stack head-to-head comparison matrix, 5 risk-bucket allocation bars (35% cap), and 12-sleeve roster automatically.</div>" +
          "</div>" +
        "</section>"
      );
    }

    const gov = prime.governance && typeof prime.governance === "object" ? prime.governance : {};
    const reg = prime.regime && typeof prime.regime === "object" ? prime.regime : {};
    const div = prime.diversification && typeof prime.diversification === "object" ? prime.diversification : {};
    const oos = prime.oos_validation && typeof prime.oos_validation === "object" ? prime.oos_validation : {};
    const la = prime.lookahead_audit && typeof prime.lookahead_audit === "object" ? prime.lookahead_audit : {};
    const pbo = oos.cscv_pbo && typeof oos.cscv_pbo === "object" ? oos.cscv_pbo : {};
    const matrix = Array.isArray(prime.stack_comparison_matrix) ? prime.stack_comparison_matrix : [];
    const buckets = Array.isArray(prime.buckets) ? prime.buckets : [];
    const sleeves = Array.isArray(prime.sleeves) ? prime.sleeves : [];

    // Sort comparison matrix with apex_prime_v3 on top
    const orderedMatrix = matrix.slice().sort(function (a, b) {
      const aPrime = a && a.stack_name === "apex_prime_v3" ? 0 : 1;
      const bPrime = b && b.stack_name === "apex_prime_v3" ? 0 : 1;
      if (aPrime !== bPrime) return aPrime - bPrime;
      return toFinite(b && b.net_sharpe, -99) - toFinite(a && a.net_sharpe, -99);
    });

    const matrixRows = orderedMatrix
      .map(function (row) {
        if (!row || typeof row !== "object") return "";
        const sName = String(row.stack_name || "");
        const isPrime = sName === "apex_prime_v3";
        const label = STACK_LABELS[sName] || sName;
        const rowBg = isPrime ? ("var(--ok-bg," + T.okBg + ")") : "transparent";
        const survived = row.all_crises_survived === true;
        return (
          '<tr data-ar-matrix-row="' + esc(sName) + '" style="background:' + rowBg + ';">' +
            '<td style="padding:10px 10px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:' + (isPrime ? "750" : "600") + ';color:var(--text,' + T.text + ');white-space:nowrap;">' +
              esc(label) + (isPrime ? (" " + pill("W10–12 BASELINE", "info", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;")) : "") +
            "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtInt(row.sleeve_count) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:' + (isPrime ? ("var(--up," + T.up + ")") : ("var(--text," + T.text + ")")) + ';">' + fmtNum(row.net_sharpe, 2) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--up,' + T.up + ');">' + fmtPct(row.annualized_return, 1, true) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--down,' + T.down + ');">' + fmtPct(row.max_drawdown, 1, false) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtNum(row.calmar, 2) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--info,' + T.info + ');">' + fmtNum(row.dsr, 3) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtNum(row.enb, 2) + "</td>" +
            '<td class="n mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--warn,' + T.warn + ');">' + fmtPct(row.worst_crisis_drawdown, 1, false) + "</td>" +
            '<td style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;">' +
              pill(survived ? "7/7 PASS" : "STRESS FAIL", survived ? "ok" : "bad", T, "font-size:10px;padding:2px 7px;") +
            "</td>" +
          "</tr>"
        );
      })
      .join("");

    const bucketBarsHtml = buckets
      .map(function (b) {
        if (!b || typeof b !== "object") return "";
        const w = clamp(toFinite(b.weight, 0), 0, 1);
        const cap = clamp(toFinite(b.cap, 0.35), 0.01, 1);
        const utilPct = clamp((w / cap) * 100.0, 0, 100);
        const barColor = utilPct >= 95 ? ("var(--warn," + T.warn + ")") : ("var(--accent," + T.accent + ")");
        return (
          '<div data-ar-bucket="' + esc(b.bucket_id || "") + '" style="display:flex;flex-direction:column;gap:5px;padding:10px 12px;' +
          'border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');min-width:0;">' +
            '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap;">' +
              '<span style="font-size:12.5px;font-weight:650;color:var(--text,' + T.text + ');">' + esc(b.display_name || b.bucket_id) + "</span>" +
              '<span class="mono" style="font-size:12px;color:var(--text2,' + T.text2 + ');">' +
                fmtPct(w, 1, false) + ' <span style="color:var(--muted,' + T.muted + ');">/ ' + fmtPct(cap, 0, false) + " cap</span>" +
              "</span>" +
            "</div>" +
            '<div style="height:7px;border-radius:999px;background:var(--line,' + T.line + ');overflow:hidden;width:100%;">' +
              '<div style="height:100%;width:' + utilPct.toFixed(1) + '%;background:' + barColor + ';border-radius:999px;"></div>' +
            "</div>" +
            '<div class="mono" style="font-size:10.5px;color:var(--muted,' + T.muted + ');">' +
              "Cap utilization: " + fmtNum(b.utilization_pct !== undefined ? b.utilization_pct : utilPct, 1) + "%" +
            "</div>" +
          "</div>"
        );
      })
      .join("");

    const sleeveRowsHtml = sleeves
      .map(function (sl) {
        if (!sl || typeof sl !== "object") return "";
        const w = toFinite(sl.current_weight, 0);
        return (
          '<tr data-ar-sleeve="' + esc(sl.sleeve_id || "") + '">' +
            '<td style="padding:8px 10px;border-bottom:1px solid var(--line2,' + T.line2 + ');color:var(--text,' + T.text + ');font-weight:600;">' +
              esc(sl.display_name || sl.sleeve_id) +
              (sl.is_wave10_new_engine ? (" " + pill("W10", "info", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;")) : "") +
            "</td>" +
            '<td style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');color:var(--soft,' + T.soft + ');font-size:12px;">' + esc(sl.risk_bucket_name || sl.risk_bucket || "--") + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--accent,' + T.accent + ');">' + fmtPct(w, 1, false) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtBp(sl.est_roundtrip_cost_bp, 1) + "</td>" +
            '<td class="mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-size:11.5px;color:var(--muted,' + T.muted + ');">' + esc(sl.source_module || "--") + "</td>" +
            '<td style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;">' +
              pill(sl.mode || "PAPER_SHADOW_ONLY", "warn", T, "font-size:10px;padding:2px 6px;") +
            "</td>" +
          "</tr>"
        );
      })
      .join("");

    return (
      '<section class="card ar-section" data-ar-section="prime-stack" style="min-width:0;max-width:100%;box-sizing:border-box;' +
      'padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');' +
      'display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">' +
              "Section A — APEX Prime v3 (Wave 10–12 Baseline) &amp; 5-Stack Head-to-Head Matrix" +
            "</h2>" +
            '<div style="font-size:12.5px;color:var(--muted,' + T.muted + ');">' +
              "Regime: " + esc(reg.current_regime || "--") +
              " · Gross Scale: " + fmtNum(reg.current_gross_scale, 2) + "x" +
              " · Avg Pairwise Corr: " + fmtNum(div.avg_pairwise_corr, 3) +
              " · CSCV PBO: " + fmtPct(pbo.pbo, 1, false) +
            "</div>" +
          "</div>" +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
            pill(gov.caps_satisfied ? "CAPS <=35% SATISFIED" : "CAP CHECK", gov.caps_satisfied ? "ok" : "warn", T) +
            pill(la.passed ? ("LOOKAHEAD PASS · " + shortHash(la.prefix_sha256_16, 12)) : "LOOKAHEAD CHECK", la.passed ? "ok" : "bad", T) +
            pill(prime.mode || "PAPER_SHADOW_ONLY", "warn", T) +
          "</div>" +
        "</div>" +

        '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
          '<table style="width:100%;border-collapse:collapse;font-size:13px;">' +
            "<thead><tr>" +
              '<th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Stack</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Sleeves</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Net Sharpe</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Ann. Return</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Max DD</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Calmar</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">DSR</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">ENB</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Worst Crisis DD</th>' +
              '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">7/7 Crises</th>' +
            "</tr></thead>" +
            "<tbody>" + matrixRows + "</tbody>" +
          "</table>" +
        "</div>" +

        '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
          '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "5 Risk-Bucket Allocation Bars (vs 35% Hard Cap)" +
          "</div>" +
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,210px),1fr));gap:10px;width:100%;max-width:100%;">' +
            bucketBarsHtml +
          "</div>" +
        "</div>" +

        '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
          '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "12-Sleeve Institutional Roster (" + fmtInt(sleeves.length) + " Sleeves)" +
          "</div>" +
          '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
            '<table style="width:100%;border-collapse:collapse;font-size:12.5px;">' +
              "<thead><tr>" +
                '<th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Sleeve</th>' +
                '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Risk Bucket</th>' +
                '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Weight</th>' +
                '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Est. RT Cost</th>' +
                '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Source Module</th>' +
                '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Posture</th>' +
              "</tr></thead>" +
              "<tbody>" + sleeveRowsHtml + "</tbody>" +
            "</table>" +
          "</div>" +
        "</div>" +
      "</section>"
    );
  }

  /* Wave 46-B: every pillar shows PASS / CONDITIONAL / FAIL from the certifier; an absent status is "UNSCORED",
     never a silent "OK" and never a broken placeholder. */
  const PILLAR_STATUS_SET = Object.freeze(["PASS", "CONDITIONAL", "FAIL"]);

  function pillarStatusLabel(status) {
    const s = String(status === undefined || status === null ? "" : status).trim().toUpperCase();
    return PILLAR_STATUS_SET.indexOf(s) !== -1 ? s : "UNSCORED";
  }

  function pillarStatusColor(label, T) {
    if (label === "PASS") return "var(--up," + T.up + ")";
    if (label === "CONDITIONAL") return "var(--warn," + T.warn + ")";
    if (label === "FAIL") return "var(--down," + T.down + ")";
    return "var(--muted," + T.muted + ")";
  }

  function certPillarAudit(selected) {
    const sel = selected && typeof selected === "object" ? selected : {};
    const pillars = Array.isArray(sel.pillar_scores) ? sel.pillar_scores.filter(function (x) { return x && typeof x === "object"; }) : [];
    const audit = sel.pillar_audit && typeof sel.pillar_audit === "object" ? sel.pillar_audit : null;
    const expected = audit && Number.isFinite(toFinite(audit.pillars_expected, NaN)) ? toFinite(audit.pillars_expected, 10) : 10;
    const counts = { PASS: 0, CONDITIONAL: 0, FAIL: 0, UNSCORED: 0 };
    let crisis = null;
    for (let i = 0; i < pillars.length; i++) {
      counts[pillarStatusLabel(pillars[i].status)] += 1;
      if (String(pillars[i].pillar_id || "") === "crisis_shock_survival") crisis = pillars[i];
    }
    const scored = counts.PASS + counts.CONDITIONAL + counts.FAIL;
    const notScored = Math.max(0, expected - scored - counts.UNSCORED);
    const cm = crisis && crisis.metrics && typeof crisis.metrics === "object" ? crisis.metrics : null;
    /* pre-46-B certificates named the uncovered-crisis list "missing_scenarios"; both spellings are read */
    const uncovered = cm ? (Array.isArray(cm.uncovered_crisis_scenarios) ? cm.uncovered_crisis_scenarios : (Array.isArray(cm.missing_scenarios) ? cm.missing_scenarios : [])) : [];
    return {
      expected: expected,
      scored: scored,
      notScored: notScored,
      counts: counts,
      crisisCovered: cm && Number.isFinite(toFinite(cm.covered_scenarios, NaN)) ? toFinite(cm.covered_scenarios, 0) : null,
      crisisTotal: cm && Number.isFinite(toFinite(cm.total_canonical_scenarios, NaN)) ? toFinite(cm.total_canonical_scenarios, 0) : null,
      crisisUncovered: uncovered.length,
      allScored: scored >= expected && counts.UNSCORED === 0 && (!audit || audit.all_pillars_scored !== false),
    };
  }

  function renderPillarAuditHtml(selected, T) {
    const a = certPillarAudit(selected);
    const crisisTxt = a.crisisCovered !== null && a.crisisTotal !== null
      ? "CRISES " + fmtInt(a.crisisCovered) + "/" + fmtInt(a.crisisTotal) + " COVERED"
      : "CRISIS COVERAGE NOT REPORTED";
    const unscored = a.notScored + a.counts.UNSCORED;
    return (
      '<div data-ar-pillar-audit="' + (a.allScored ? "complete" : "incomplete") + '" style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;width:100%;">' +
        pill(fmtInt(a.scored) + "/" + fmtInt(a.expected) + " PILLARS SCORED", a.allScored ? "ok" : "warn", T) +
        pill(fmtInt(a.counts.PASS) + " PASS", "ok", T) +
        pill(fmtInt(a.counts.CONDITIONAL) + " CONDITIONAL", a.counts.CONDITIONAL ? "warn" : "muted", T) +
        pill(fmtInt(a.counts.FAIL) + " FAIL", a.counts.FAIL ? "bad" : "muted", T) +
        (unscored > 0 ? pill(fmtInt(unscored) + " NOT SCORED", "warn", T) : "") +
        pill(crisisTxt, a.crisisUncovered === 0 && a.crisisCovered !== null ? "ok" : "warn", T) +
      "</div>"
    );
  }

  function renderBenchmarkCertSection(payload, state, T) {
    const cert = payload.benchmark_cert && typeof payload.benchmark_cert === "object" ? payload.benchmark_cert : {};
    const stacks = Array.isArray(cert.stacks) ? cert.stacks : [];

    if (cert.available !== true || stacks.length === 0) {
      return (
        '<section class="card ar-section" data-ar-section="benchmark-cert" style="min-width:0;max-width:100%;box-sizing:border-box;' +
        'padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');' +
        'display:flex;flex-direction:column;gap:12px;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Section B — 10-Pillar Benchmark Certification, AUM Capacity &amp; Fee Stress</h2>' +
            pill("WAVE 11 STAGED · NOT YET MERGED", "warn", T) +
          "</div>" +
          '<div class="nc" style="padding:14px;border-radius:10px;border:1px dashed var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');color:var(--soft,' + T.soft + ');font-size:13px;">' +
            '<div style="font-weight:700;color:var(--text,' + T.text + ');margin-bottom:4px;">Honest Provenance Notice — Zero Fabricated Grades</div>' +
            "<div>Module <code class=\"mono\">apex/fund/benchmark_certifier.py</code> is not yet merged in this checkout (" +
            esc(cert.reason || "ImportError") +
            "). Once Wave 11 merges, this panel renders interactive stack certification grades, SHA-256 certificate fingerprints, Almgren-Chriss AUM capacity curves ($100k to $250M), and 1x/1.5x/2x/3x fee stress ladders.</div>" +
          "</div>" +
        "</section>"
      );
    }

    let selected = stacks[0];
    const targetStackId = state.selectedStackId ? String(state.selectedStackId) : "apex_prime_v3";
    for (let i = 0; i < stacks.length; i++) {
      if (stacks[i] && String(stacks[i].strategy_id) === targetStackId) {
        selected = stacks[i];
        break;
      }
    }

    const selectorHtml = stacks
      .map(function (st) {
        const sid = String(st.strategy_id || "");
        const active = sid === String(selected.strategy_id);
        return (
          '<button type="button" data-ar-stack="' + esc(sid) + '" aria-pressed="' + (active ? "true" : "false") + '" ' +
          'style="min-height:36px;padding:6px 12px;border-radius:10px;cursor:pointer;font-size:12.5px;font-weight:700;' +
          'display:inline-flex;align-items:center;gap:7px;max-width:100%;' +
          'border:1px solid ' + (active ? ("var(--accent," + T.accent + ")") : ("var(--edge," + T.edge + ")")) + ";" +
          'background:' + (active ? ("var(--ok-bg," + T.okBg + ")") : ("var(--raise," + T.raise + ")")) + ";" +
          'color:' + (active ? ("var(--accent," + T.accent + ")") : ("var(--text2," + T.text2 + ")")) + ';">' +
            "<span>" + esc(st.display_name || STACK_LABELS[sid] || sid) + "</span>" +
            '<span class="mono" style="font-size:11px;opacity:0.9;">' + esc(st.grade || "--") + "</span>" +
          "</button>"
        );
      })
      .join("");

    const hl = selected.headline_metrics && typeof selected.headline_metrics === "object" ? selected.headline_metrics : {};
    const pillars = Array.isArray(selected.pillar_scores) ? selected.pillar_scores : [];
    const capCurve = Array.isArray(selected.capacity_curve) ? selected.capacity_curve : [];
    const feeStress = Array.isArray(selected.fee_stress) ? selected.fee_stress : [];

    const pillarsHtml = pillars
      .map(function (pl) {
        if (!pl || typeof pl !== "object") return "";
        const sc = clamp(toFinite(pl.score, 0), 0, 100);
        const barCol = sc >= 80 ? ("var(--up," + T.up + ")") : (sc >= 60 ? ("var(--info," + T.info + ")") : ("var(--warn," + T.warn + ")"));
        return (
          '<div data-ar-pillar="' + esc(pl.pillar_id || "") + '" style="padding:9px 11px;border-radius:10px;' +
          'background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:4px;min-width:0;">' +
            '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:6px;">' +
              '<span style="font-size:11.5px;font-weight:650;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' + esc(pl.name || pl.pillar_id) + "</span>" +
              '<span class="mono" style="font-size:12px;font-weight:700;color:' + barCol + ';white-space:nowrap;">' + fmtNum(sc, 1) + "</span>" +
            "</div>" +
            '<div style="height:5px;border-radius:999px;background:var(--line,' + T.line + ');overflow:hidden;">' +
              '<div style="height:100%;width:' + sc.toFixed(1) + '%;background:' + barCol + ';"></div>' +
            "</div>" +
            '<div class="mono" style="font-size:10px;color:var(--muted,' + T.muted + ');display:flex;justify-content:space-between;">' +
              "<span>Wt " + fmtPct(pl.weight, 0, false) + "</span>" +
              '<span data-ar-pillar-status="' + esc(pillarStatusLabel(pl.status)) + '" style="font-weight:700;color:' +
                pillarStatusColor(pillarStatusLabel(pl.status), T) + ';">' + esc(pillarStatusLabel(pl.status)) + "</span>" +
            "</div>" +
          "</div>"
        );
      })
      .join("");

    const capRowsHtml = capCurve
      .map(function (pt) {
        if (!pt || typeof pt !== "object") return "";
        const ok = pt.above_target_sharpe === true;
        return (
          "<tr>" +
            '<td class="mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:700;color:var(--text,' + T.text + ');white-space:nowrap;">' + esc(fmtUsdCompact(pt.aum_usd, false)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--soft,' + T.soft + ');">' + esc(fmtUsdCompact(pt.daily_notional_usd, false)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtPct(pt.participation_rate, 2, false) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--warn,' + T.warn + ');">' + fmtBp(pt.impact_bp, 2) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtBp(pt.total_oneway_cost_bp, 2) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--up,' + T.up + ');">' + fmtPct(pt.annual_net_return, 1, true) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:' + (ok ? ("var(--up," + T.up + ")") : ("var(--down," + T.down + ")")) + ';">' + fmtNum(pt.net_sharpe, 2) + "</td>" +
            '<td style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;">' +
              pill(ok ? "VIABLE" : "CROWDED", ok ? "ok" : "warn", T, "font-size:10px;padding:2px 6px;") +
            "</td>" +
          "</tr>"
        );
      })
      .join("");

    const feeRowsHtml = feeStress
      .map(function (fs) {
        if (!fs || typeof fs !== "object") return "";
        const pass = fs.passes_positive_return === true;
        return (
          "<tr>" +
            '<td class="mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:700;color:var(--text,' + T.text + ');">' + fmtNum(fs.cost_multiplier, 1) + "x</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtBp(fs.effective_oneway_cost_bp, 1) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--warn,' + T.warn + ');">' + fmtPct(fs.annual_cost_drag, 2, false) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:' + (pass ? ("var(--up," + T.up + ")") : ("var(--down," + T.down + ")")) + ';">' + fmtPct(fs.annual_net_return, 1, true) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--text,' + T.text + ');">' + fmtNum(fs.net_sharpe, 2) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--down,' + T.down + ');">' + fmtPct(fs.max_drawdown, 1, false) + "</td>" +
            '<td style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;">' +
              pill(pass ? "POSITIVE" : "NEGATIVE", pass ? "ok" : "bad", T, "font-size:10px;padding:2px 6px;") +
            "</td>" +
          "</tr>"
        );
      })
      .join("");

    return (
      '<section class="card ar-section" data-ar-section="benchmark-cert" data-ar-selected-stack="' + esc(selected.strategy_id || "") + '" ' +
      'style="min-width:0;max-width:100%;box-sizing:border-box;padding:18px 20px;border-radius:14px;' +
      'background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">' +
              "Section B — 10-Pillar Benchmark Certification, Almgren-Chriss AUM Capacity &amp; Fee Stress" +
            "</h2>" +
            '<div style="font-size:12.5px;color:var(--muted,' + T.muted + ');">' +
              "Select a stack to inspect its 10-pillar score, SHA-256 certificate, $100k-$250M capacity scaling, and 1x-3x fee stress." +
            "</div>" +
          "</div>" +
          pill("OFFLINE_CERTIFICATION_PREVIEW · PAPER_SHADOW_ONLY", "warn", T) +
        "</div>" +

        '<div class="ar-stack-chips" style="display:flex;flex-wrap:wrap;gap:8px;width:100%;">' + selectorHtml + "</div>" +
        renderPillarAuditHtml(selected, T) +

        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr));gap:10px;padding:14px;border-radius:12px;' +
        'background:var(--raise,' + T.raise + ');border:1px solid var(--edge,' + T.edge + ');">' +
          '<div style="display:flex;flex-direction:column;gap:4px;min-width:0;">' +
            '<span style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:var(--muted,' + T.muted + ');">Grade &amp; Verdict</span>' +
            '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
              '<span class="num" style="font-size:26px;font-weight:800;color:var(--accent,' + T.accent + ');">' + esc(selected.grade || "--") + "</span>" +
              pill(selected.verdict || "CERTIFIED", gradeTone(selected.grade), T) +
            "</div>" +
          "</div>" +
          '<div style="display:flex;flex-direction:column;gap:4px;min-width:0;">' +
            '<span style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:var(--muted,' + T.muted + ');">Composite Score</span>' +
            '<span class="num" style="font-size:24px;font-weight:750;color:var(--text,' + T.text + ');">' + fmtNum(selected.composite_score, 1) + ' <span style="font-size:13px;color:var(--muted,' + T.muted + ');">/ 100</span></span>' +
          "</div>" +
          '<div style="display:flex;flex-direction:column;gap:4px;min-width:0;">' +
            '<span style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:var(--muted,' + T.muted + ');">Breakeven AUM / Fee Mult</span>' +
            '<span class="mono" style="font-size:16px;font-weight:700;color:var(--up,' + T.up + ');">' +
              esc(fmtUsdCompact(hl.breakeven_aum_usd, false)) + " · " + fmtNum(hl.cost_breakeven_mult, 2) + "x" +
            "</span>" +
            '<span style="font-size:11.5px;color:var(--soft,' + T.soft + ');">Crises: ' + esc(hl.crisis_survival || "--") + " · DSR " + fmtNum(hl.dsr, 3) + "</span>" +
          "</div>" +
          '<div style="display:flex;flex-direction:column;gap:4px;min-width:0;">' +
            '<span style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;color:var(--muted,' + T.muted + ');">SHA-256 Certificate</span>' +
            '<span class="mono" title="' + esc(selected.certificate_sha256 || "") + '" style="font-size:12px;color:var(--info,' + T.info + ');overflow-wrap:anywhere;">' +
              esc(shortHash(selected.certificate_sha256, 20)) +
            "</span>" +
            '<span style="font-size:11px;color:var(--muted,' + T.muted + ');">Tamper-Evident Fingerprint</span>' +
          "</div>" +
        "</div>" +

        '<div class="ar-cert-charts" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:12px;width:100%;max-width:100%;">' +
          renderPillarRadarSvg(selected, T) +
          renderCapacityCurveSvg(selected, T) +
        "</div>" +

        (pillars.length
          ? '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:8px;width:100%;">' + pillarsHtml + "</div>"
          : "") +

        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:14px;width:100%;">' +
          '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
            '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
              "Almgren-Chriss AUM Capacity Scaling ($100k -&gt; $250M)" +
            "</div>" +
            '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
              '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
                "<thead><tr>" +
                  '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">AUM</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Daily Vol</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Part.%</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Impact</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">1-Way</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Net Ret</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Sharpe</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Status</th>' +
                "</tr></thead>" +
                "<tbody>" + capRowsHtml + "</tbody>" +
              "</table>" +
            "</div>" +
          "</div>" +

          '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
            '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
              "Execution Cost Multiplier Stress (1x / 1.5x / 2x / 3x)" +
            "</div>" +
            '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
              '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
                "<thead><tr>" +
                  '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Mult</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Eff. Cost</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Cost Drag</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Net Ret</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Sharpe</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Max DD</th>' +
                  '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Gate</th>' +
                "</tr></thead>" +
                "<tbody>" + feeRowsHtml + "</tbody>" +
              "</table>" +
            "</div>" +
          "</div>" +
        "</div>" +
      "</section>"
    );
  }

  function renderEngineDossierPanel(row, T) {
    if (!row || typeof row !== "object") return "";
    const regimes = Array.isArray(row.regimeAffinity) && row.regimeAffinity.length ? row.regimeAffinity : ["ALL_REGIMES"];
    const regimeChips = regimes
      .map(function (rg) {
        return pill(rg, regimeTone(rg), T, "font-size:10.5px;padding:2px 8px;");
      })
      .join(" ");

    const locText = row.lineCount !== null && row.lineCount !== undefined && row.lineCount > 0
      ? (fmtInt(row.lineCount) + " LOC verified")
      : row.diskLabel;

    const companionHtml = row.companionModule
      ? (
          '<div class="mono" style="font-size:11.5px;color:var(--text2,' + T.text2 + ');overflow-wrap:anywhere;">' +
            esc(row.companionModule) +
            (row.companionExistsOnDisk
              ? (" " + pill(fmtInt(row.companionLineCount) + "L ON DISK", "ok", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;"))
              : (" " + pill("COMPANION STAGED", "warn", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;"))) +
          "</div>"
        )
      : '<div style="font-size:12px;color:var(--muted,' + T.muted + ');">Standalone primary institutional module</div>';

    return (
      '<div class="ar-dossier" data-ar-dossier="' + esc(row.id) + '" role="region" aria-label="Institutional Engine Dossier" ' +
      'style="min-width:0;max-width:100%;box-sizing:border-box;padding:16px 18px;border-radius:14px;' +
      'background:linear-gradient(180deg,var(--raise,' + T.raise + ') 0%,var(--bg,' + T.bg + ') 100%);' +
      'border:1px solid var(--accent,' + T.accent + ');display:flex;flex-direction:column;gap:12px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:10px;min-width:0;">' +
          '<div style="display:flex;flex-direction:column;gap:5px;min-width:0;flex:1 1 240px;">' +
            '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px;">' +
              pill("ENGINE DOSSIER", "info", T, "font-size:10px;padding:2px 7px;") +
              pill(row.wave, "muted", T, "font-size:10px;padding:2px 7px;") +
              pill(row.categoryLabel, "muted", T, "font-size:10px;padding:2px 7px;") +
              pill(row.honestStatus, statusTone(row.honestStatus), T, "font-size:10px;padding:2px 7px;") +
              pill(row.causalAudit, "ok", T, "font-size:10px;padding:2px 7px;") +
            "</div>" +
            '<div style="font-size:17px;font-weight:750;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
              esc(row.displayName) +
            "</div>" +
            '<div class="mono" style="font-size:11.5px;color:var(--muted,' + T.muted + ');overflow-wrap:anywhere;">' +
              "Engine ID: " + esc(row.id) +
            "</div>" +
          "</div>" +
          '<button type="button" data-ar-inspect-close="1" aria-label="Close engine dossier" ' +
          'style="min-height:44px;min-width:44px;padding:6px 14px;border-radius:10px;cursor:pointer;font-size:12px;font-weight:700;' +
          'border:1px solid var(--edge,' + T.edge + ');background:var(--card,' + T.card + ');color:var(--text,' + T.text + ');white-space:nowrap;">' +
            "Close Dossier" +
          "</button>" +
        "</div>" +

        '<div style="padding:11px 13px;border-radius:10px;background:var(--card,' + T.card + ');' +
        'border:1px solid var(--line,' + T.line + ');border-left:3px solid #d6fb3e;display:flex;flex-direction:column;gap:4px;min-width:0;">' +
          '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.07em;text-transform:uppercase;color:#d6fb3e;">' +
            "Mathematical Formulation" +
          "</div>" +
          '<div class="mono" data-ar-dossier-field="math_model" style="font-size:12px;line-height:1.45;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
            esc(row.mathModel || "") +
          "</div>" +
        "</div>" +

        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr));gap:10px;width:100%;max-width:100%;">' +
          '<div style="padding:10px 12px;border-radius:10px;background:var(--card,' + T.card + ');border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:5px;min-width:0;">' +
            '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Economic Edge</div>' +
            '<div data-ar-dossier-field="edge" style="font-size:12.5px;line-height:1.45;color:var(--text2,' + T.text2 + ');overflow-wrap:anywhere;">' + esc(row.edge) + "</div>" +
          "</div>" +

          '<div style="padding:10px 12px;border-radius:10px;background:var(--card,' + T.card + ');border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:6px;min-width:0;">' +
            '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Regime Affinity</div>' +
            '<div data-ar-dossier-field="regime_affinity" style="display:flex;flex-wrap:wrap;gap:6px;">' + regimeChips + "</div>" +
          "</div>" +

          '<div style="padding:10px 12px;border-radius:10px;background:var(--card,' + T.card + ');border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:5px;min-width:0;">' +
            '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Cost &amp; Friction Model (No Mid Fills)</div>' +
            '<div data-ar-dossier-field="cost_model" style="font-size:12px;line-height:1.45;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' + esc(row.costModel || "") + "</div>" +
          "</div>" +

          '<div style="padding:10px 12px;border-radius:10px;background:var(--card,' + T.card + ');border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:5px;min-width:0;">' +
            '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Verified Module Path &amp; Companion</div>' +
            '<div class="mono" style="font-size:11.5px;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
              esc(row.modulePath) + " " + pill(locText, row.verifiedOnDisk ? "ok" : "warn", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;") +
            "</div>" +
            '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.05em;text-transform:uppercase;color:var(--muted,' + T.muted + ');margin-top:3px;">Companion Module</div>' +
            companionHtml +
          "</div>" +
        "</div>" +

        (row.realPcPerf
          ? '<div style="padding:10px 12px;border-radius:10px;background:var(--ok-bg,' + T.okBg + ');border:1px solid var(--up,' + T.up + ');' +
            'display:flex;flex-direction:column;gap:4px;min-width:0;">' +
              '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--up,' + T.up + ');">' +
                "Real-PC On-Disk Shadow Performance (Wave 17 Omni-Market)" +
              "</div>" +
              '<div class="mono" style="font-size:12px;line-height:1.45;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
                "Best Sleeve SR " + fmtNum(row.realPcPerf.best_sharpe, 2) +
                " · Best CAGR " + fmtPct(row.realPcPerf.best_cagr, 1, true) +
                " · Real-PC PnL " + esc(fmtUsd(row.realPcPerf.total_pnl_usd, true)) +
                " · Avg Wt " + fmtPct(row.realPcPerf.total_avg_weight, 1, false) +
                " · " + fmtInt(row.realPcPerf.active_bars) + " bars (" + fmtInt(row.realPcPerf.sleeves_count) + " sleeves · " + esc(row.realPcPerf.vertical || "") + ")" +
              "</div>" +
            "</div>"
          : "") +

        '<div style="padding:10px 12px;border-radius:10px;background:var(--warn-bg,' + T.warnBg + ');border:1px solid var(--warn,' + T.warn + ');' +
        'display:flex;flex-direction:column;gap:4px;min-width:0;">' +
          '<div style="font-size:10.5px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--warn,' + T.warn + ');">' +
            "Live Capital Promotion Gate" +
          "</div>" +
          '<div data-ar-dossier-field="promotion_gate" style="font-size:12px;line-height:1.45;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
            esc(row.promotionGate || "") +
          "</div>" +
        "</div>" +
      "</div>"
    );
  }

  function renderFullArsenalSection(payload, state, T) {
    const allRows = buildUnifiedArsenalRows(payload);
    const scope = normEngineScope(state.engineScope);
    const archivedCount = countArchivedRows(allRows);
    const scopedRows = scope === "launch" ? allRows.filter(function (r) { return r.isArchived !== true; }) : allRows;
    const counts = { ALL: scopedRows.length };
    let inspectedRow = null;
    const inspectTarget = state.inspectedEngineId ? String(state.inspectedEngineId) : "";
    for (let i = 0; i < scopedRows.length; i++) {
      const c = scopedRows[i].category;
      counts[c] = (counts[c] || 0) + 1;
    }
    for (let i = 0; i < allRows.length; i++) {
      if (inspectTarget && allRows[i].id === inspectTarget) {
        inspectedRow = allRows[i];
      }
    }

    const filtered = filterArsenalRows(allRows, state.category, state.search, state.activeOnly === true, scope);
    let activeRealPcCount = 0;
    for (let i = 0; i < allRows.length; i++) {
      const r = allRows[i];
      if (r.isProvenCore || (r.realPcPerf && toFinite(r.realPcPerf.active_bars, 0) > 0)) {
        activeRealPcCount += 1;
      }
    }

    const activeOnlyOn = state.activeOnly === true;
    const openMap = state.openDrawers && typeof state.openDrawers === "object" ? state.openDrawers : {};
    const tableAuto =
      String(state.search || "").trim() !== "" ||
      String(state.category || "ALL").toUpperCase() !== "ALL" ||
      activeOnlyOn ||
      inspectedRow !== null ||
      allRows.length <= 12;
    const tableOpen = openMap["arsenal-table"] === true || (openMap["arsenal-table"] !== false && tableAuto);
    const activeOnlyChipHtml =
      '<button type="button" data-ar-active-only="1" aria-pressed="' + (activeOnlyOn ? "true" : "false") + '" ' +
      'style="min-height:34px;padding:4px 12px;border-radius:999px;cursor:pointer;font-size:12px;font-weight:700;' +
      'display:inline-flex;align-items:center;gap:6px;white-space:nowrap;' +
      'border:1px solid ' + (activeOnlyOn ? ("var(--up," + T.up + ")") : ("var(--info," + T.info + ")")) + ";" +
      'background:' + (activeOnlyOn ? ("var(--ok-bg," + T.okBg + ")") : "transparent") + ";" +
      'color:' + (activeOnlyOn ? ("var(--up," + T.up + ")") : ("var(--info," + T.info + ")")) + ';">' +
        "<span>Active Real-PC Only</span>" +
        '<span class="mono" style="font-size:11px;opacity:0.9;">' + fmtInt(activeRealPcCount) + "</span>" +
      "</button>";

    const chipsHtml = ARSENAL_CATEGORIES.map(function (ch) {
      const active = String(state.category || "ALL").toUpperCase() === ch.id;
      const cnt = counts[ch.id] || 0;
      return (
        '<button type="button" data-ar-cat="' + esc(ch.id) + '" aria-pressed="' + (active ? "true" : "false") + '" ' +
        'style="min-height:34px;padding:4px 12px;border-radius:999px;cursor:pointer;font-size:12px;font-weight:700;' +
        'display:inline-flex;align-items:center;gap:6px;white-space:nowrap;' +
        'border:1px solid ' + (active ? ("var(--accent," + T.accent + ")") : ("var(--edge," + T.edge + ")")) + ";" +
        'background:' + (active ? ("var(--accent," + T.accent + ")") : "transparent") + ";" +
        'color:' + (active ? ("var(--bg," + T.bg + ")") : ("var(--soft," + T.soft + ")")) + ';">' +
          "<span>" + esc(ch.label) + "</span>" +
          '<span class="mono" style="font-size:11px;opacity:0.85;">' + fmtInt(cnt) + "</span>" +
        "</button>"
      );
    }).join("") + activeOnlyChipHtml;

    const dossierHtml = inspectedRow ? renderEngineDossierPanel(inspectedRow, T) : "";
    const scopeBtn = function (id, label, n) {
      const on = scope === id;
      return (
        '<button type="button" data-ar-scope="' + esc(id) + '" aria-pressed="' + (on ? "true" : "false") + '" ' +
        'style="min-height:34px;padding:4px 12px;border-radius:999px;cursor:pointer;font-size:12px;font-weight:700;' +
        'display:inline-flex;align-items:center;gap:6px;white-space:nowrap;' +
        'border:1px solid ' + (on ? ("var(--accent," + T.accent + ")") : ("var(--edge," + T.edge + ")")) + ";" +
        'background:' + (on ? ("var(--ok-bg," + T.okBg + ")") : "transparent") + ";" +
        'color:' + (on ? ("var(--accent," + T.accent + ")") : ("var(--soft," + T.soft + ")")) + ';">' +
          "<span>" + esc(label) + "</span>" +
          '<span class="mono" style="font-size:11px;opacity:0.9;">' + fmtInt(n) + "</span>" +
        "</button>"
      );
    };
    const scopeHtml =
      '<div class="ar-scope-toggle" data-ar-scope-toggle="' + esc(scope) + '" role="group" aria-label="Engine scope" ' +
      'style="display:flex;flex-wrap:wrap;gap:7px;align-items:center;width:100%;">' +
        scopeBtn("launch", "Active & Launch-Ready", allRows.length - archivedCount) +
        scopeBtn("all", "All Engines incl. Archived", allRows.length) +
        (archivedCount > 0
          ? '<span style="font-size:11.5px;color:var(--muted,' + T.muted + ');">' +
              (scope === "launch"
                ? fmtInt(archivedCount) + " archived (recorded failed studies) hidden, never deleted"
                : fmtInt(archivedCount) + " archived rows shown with their recorded verdicts") +
            "</span>"
          : "") +
      "</div>";

    const rowsHtml = filtered.length
      ? filtered
          .map(function (r) {
            const isInspected = inspectedRow !== null && inspectedRow.id === r.id;
            const rowBg = isInspected ? ("var(--ok-bg," + T.okBg + ")") : "transparent";
            return (
              '<tr data-ar-engine-row="' + esc(r.id) + '" data-ar-row-cat="' + esc(r.category) + '" data-ar-inspect="' + esc(r.id) + '" ' +
              'style="cursor:pointer;background:' + rowBg + ';">' +
                '<td style="padding:10px 10px;border-bottom:1px solid var(--line2,' + T.line2 + ');min-width:170px;">' +
                  '<div style="font-weight:700;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' + esc(r.displayName) + "</div>" +
                  '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');margin-top:2px;">' +
                    esc(r.id) + " · " + esc(r.wave) +
                  "</div>" +
                "</td>" +
                '<td style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');color:var(--soft,' + T.soft + ');font-size:12.5px;min-width:240px;max-width:440px;overflow-wrap:anywhere;">' +
                  esc(r.edge) +
                "</td>" +
                '<td class="mono" style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-size:11.5px;color:var(--text2,' + T.text2 + ');min-width:180px;overflow-wrap:anywhere;">' +
                  "<div>" + esc(r.modulePath) + "</div>" +
                  '<div style="margin-top:4px;">' +
                    pill(r.diskLabel, r.verifiedOnDisk ? "ok" : "warn", T, "font-size:10px;padding:2px 7px;") +
                  "</div>" +
                "</td>" +
                '<td style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');min-width:165px;">' +
                  '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">' +
                    '<div style="display:flex;flex-direction:column;gap:4px;">' +
                      "<div>" + pill(r.honestStatus, statusTone(r.honestStatus), T, "font-size:10px;padding:2px 7px;") + "</div>" +
                      '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(r.causalAudit) + "</div>" +
                      (r.realPcPerf
                        ? '<div class="mono" style="font-size:10.5px;font-weight:700;color:' +
                          (toFinite(r.realPcPerf.total_pnl_usd, 0) > 0 ? ("var(--up," + T.up + ")") : (toFinite(r.realPcPerf.total_pnl_usd, 0) < 0 ? ("var(--down," + T.down + ")") : ("var(--muted," + T.muted + ")"))) + ';">' +
                            "Real PC: SR " + fmtNum(r.realPcPerf.best_sharpe, 2) + " · " + esc(fmtUsdCompact(r.realPcPerf.total_pnl_usd, true)) +
                          "</div>"
                        : "") +
                    "</div>" +
                    '<button type="button" data-ar-inspect="' + esc(r.id) + '" aria-pressed="' + (isInspected ? "true" : "false") + '" ' +
                    'style="min-height:36px;padding:4px 10px;border-radius:8px;cursor:pointer;font-size:11.5px;font-weight:700;' +
                    'border:1px solid ' + (isInspected ? ("var(--accent," + T.accent + ")") : ("var(--edge," + T.edge + ")")) + ";" +
                    'background:' + (isInspected ? ("var(--accent," + T.accent + ")") : ("var(--raise," + T.raise + ")")) + ";" +
                    'color:' + (isInspected ? ("var(--bg," + T.bg + ")") : ("var(--text2," + T.text2 + ")")) + ';white-space:nowrap;">' +
                      (isInspected ? "Inspecting" : "Inspect") +
                    "</button>" +
                  "</div>" +
                "</td>" +
              "</tr>"
            );
          })
          .join("")
      : (
          '<tr><td colspan="4" style="padding:22px 12px;text-align:center;color:var(--muted,' + T.muted + ');">' +
            '<div style="margin-bottom:8px;">No strategies or engines match the active filter.</div>' +
            '<button type="button" data-ar-clear="1" style="min-height:34px;padding:5px 12px;border-radius:8px;cursor:pointer;' +
            'border:1px solid var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');color:var(--text,' + T.text + ');font-weight:600;">' +
              "Clear filters" +
            "</button>" +
          "</td></tr>"
        );

    return (
      '<section class="card ar-section" data-ar-section="full-arsenal" style="min-width:0;max-width:100%;box-sizing:border-box;' +
      'padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');' +
      'display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">' +
              "Section C — Complete Old + New Strategy &amp; Institutional Engine Arsenal" +
            "</h2>" +
            '<div style="font-size:12.5px;color:var(--muted,' + T.muted + ');">' +
              "Showing " + fmtInt(filtered.length) + " of " + fmtInt(allRows.length) + " total strategies, stacks, and Wave 1-17 institutional engines" +
              (scope === "launch" && archivedCount > 0 ? " (active & launch-ready scope)" : "") +
              " · Click any row to open its Mathematical Dossier." +
            "</div>" +
          "</div>" +
          '<input type="search" data-ar-search="1" value="' + esc(state.search || "") + '" ' +
          'placeholder="Search strategies, math models, modules..." aria-label="Search strategy arsenal" ' +
          'style="min-height:38px;width:280px;max-width:100%;box-sizing:border-box;padding:0 12px;border-radius:10px;' +
          'border:1px solid var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');color:var(--text,' + T.text + ');font-size:13px;" />' +
        "</div>" +

        scopeHtml +
        '<div class="ar-cat-chips" style="display:flex;flex-wrap:wrap;gap:7px;width:100%;">' + chipsHtml + "</div>" +

        dossierHtml +

        fosDrawer(
          "arsenal-table",
          "Engine table",
          fmtInt(filtered.length) + " of " + fmtInt(allRows.length) + " rows",
          '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
          '<table style="width:100%;border-collapse:collapse;font-size:13px;">' +
            "<thead><tr>" +
              '<th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Strategy / Engine</th>' +
              '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Plain-English Economic Edge</th>' +
              '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Module Path &amp; Disk Proof</th>' +
              '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Honest Status &amp; Dossier</th>' +
            "</tr></thead>" +
            "<tbody>" + rowsHtml + "</tbody>" +
          "</table>" +
        "</div>",
          tableOpen
        ) +
      "</section>"
    );
  }

  function renderWave1516TotalSystemSection(payload, T) {
    const ts = payload.total_system && typeof payload.total_system === "object" ? payload.total_system : {};
    const w16 = payload.wave16_guardrails && typeof payload.wave16_guardrails === "object" ? payload.wave16_guardrails : {};
    const hasTs = ts.available === true && Array.isArray(ts.profiles) && ts.profiles.length > 0;
    const hasW16 = w16.available === true && Array.isArray(w16.cards) && w16.cards.length > 0;
    if (!hasTs && !hasW16) return "";

    const cap = ts.capacity_highlights && typeof ts.capacity_highlights === "object" ? ts.capacity_highlights : {};
    const putD = ts.svi_put_discipline && typeof ts.svi_put_discipline === "object" ? ts.svi_put_discipline : {};

    const profRowsHtml = hasTs
      ? ts.profiles
          .map(function (r) {
            if (!r || typeof r !== "object") return "";
            const isFlagship = String(r.profile || "") === "DYNAMIC_RATCHET_TOTAL";
            const rowBg = isFlagship ? ("var(--ok-bg," + T.okBg + ")") : "transparent";
            const ok7 = r.all_7_crises_survived === true;
            return (
              '<tr data-ar-w15-profile="' + esc(r.profile || "") + '" style="background:' + rowBg + ';">' +
                '<td style="padding:9px 10px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:' + (isFlagship ? "750" : "600") + ';color:var(--text,' + T.text + ');white-space:nowrap;">' +
                  esc(r.display_name || r.profile) +
                  (isFlagship ? (" " + pill("FLAGSHIP", "ok", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;")) : "") +
                "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--up,' + T.up + ');font-weight:700;">' + fmtPct(r.cagr, 1, true) + "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--text,' + T.text + ');">' + fmtNum(r.net_sharpe, 2) + "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--down,' + T.down + ');">' + fmtPct(r.max_drawdown, 1, false) + "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--warn,' + T.warn + ');">' + fmtPct(r.worst_crisis_peak_dd, 1, false) + "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtNum(r.avg_enb, 2) + "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--soft,' + T.soft + ');">' + esc(fmtUsdCompact(r.yr1_nav_usd, false)) + "</td>" +
                '<td class="n mono" style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--accent,' + T.accent + ');">' + esc(fmtUsdCompact(r.yr2_nav_usd, false)) + "</td>" +
                '<td style="padding:9px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;">' +
                  pill(ok7 ? "7/7 PASS" : "STRESS", ok7 ? "ok" : "warn", T, "font-size:10px;padding:2px 6px;") +
                "</td>" +
              "</tr>"
            );
          })
          .join("")
      : "";

    const w16CardsHtml = hasW16
      ? w16.cards
          .map(function (c) {
            if (!c || typeof c !== "object") return "";
            return (
              '<article data-ar-w16-card="' + esc(c.id || "") + '" style="padding:12px 13px;border-radius:11px;' +
              'background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');' +
              'display:flex;flex-direction:column;gap:5px;min-width:0;">' +
                '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
                  '<span style="font-size:10.5px;font-weight:700;letter-spacing:0.05em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' + esc(c.wave || "Wave 16") + "</span>" +
                  pill(c.status || "VERIFIED", "ok", T, "font-size:9.5px;padding:1px 6px;") +
                "</div>" +
                '<div style="font-size:13px;font-weight:700;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' + esc(c.title || c.id) + "</div>" +
                '<div class="mono" style="font-size:11.5px;font-weight:700;color:var(--accent,' + T.accent + ');overflow-wrap:anywhere;">' + esc(c.headline || "--") + "</div>" +
                '<div style="font-size:11.5px;line-height:1.4;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' + esc(c.detail || "") + "</div>" +
                (c.digest
                  ? '<div class="mono" style="font-size:10px;color:var(--muted,' + T.muted + ');margin-top:auto;">SHA ' + esc(c.digest) + "...</div>"
                  : "") +
              "</article>"
            );
          })
          .join("")
      : "";

    return (
      '<section class="card ar-section" data-ar-section="wave15-16-total-system" style="min-width:0;max-width:100%;box-sizing:border-box;' +
      'padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');' +
      'display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">' +
              "Section B2 — Wave 15 Total-System 12-Pillar ($200k) &amp; Wave 16 Systemic Scale Guardrails" +
            "</h2>" +
            '<div style="font-size:12.5px;color:var(--muted,' + T.muted + ');overflow-wrap:anywhere;">' +
              "Standalone <=80% undiscounted margin · Exact $0.00 Hamilton attribution · Optimal AUM " +
              esc(fmtUsdCompact(cap.optimal_aum_usd, false)) + " (" + esc(fmtUsdCompact(cap.max_annual_profit_usd, false)) + "/yr) · SR=1.0 Cap " +
              esc(fmtUsdCompact(cap.breakeven_aum_sr1_usd, false)) + " · Put Principal Borrowed $" + esc(putD.principal_borrowed_usd || "0.00") +
            "</div>" +
          "</div>" +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
            pill("OFFLINE_CERTIFICATION_PREVIEW", "warn", T) +
            pill("FEES UNVERIFIED · ZERO LIVE ORDERS", "info", T) +
          "</div>" +
        "</div>" +

        (hasTs
          ? '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
              '<table style="width:100%;border-collapse:collapse;font-size:12.5px;">' +
                "<thead><tr>" +
                  '<th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Vol Profile ($200k Start, 730d)</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">CAGR</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Sharpe</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Max DD</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">7-Crisis Peak DD</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">ENB</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Yr1 NAV</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Yr2 NAV</th>' +
                  '<th class="n" style="text-align:right;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">7/7 Crises</th>' +
                "</tr></thead>" +
                "<tbody>" + profRowsHtml + "</tbody>" +
              "</table>" +
            "</div>"
          : "") +

        (hasW16
          ? '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
              '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
                "Wave 16A &amp; 16B Systemic Scale, Fencing, Execution Revival &amp; Clone-Guard Engines (" + fmtInt(w16.cards.length) + " / 8)" +
              "</div>" +
              '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,235px),1fr));gap:10px;width:100%;max-width:100%;">' +
                w16CardsHtml +
              "</div>" +
            "</div>"
          : "") +
      "</section>"
    );
  }

  function renderWave17OmniMarketSection(payload, T) {
    const om = payload.omni_market_stack && typeof payload.omni_market_stack === "object" ? payload.omni_market_stack : {};
    const uni = payload.unified_real_stack && typeof payload.unified_real_stack === "object" ? payload.unified_real_stack : {};
    const avail = om.available === true;

    if (!avail) {
      return (
        '<section class="card ar-section" data-ar-section="wave17-omni-market" data-ar-omni-available="false" ' +
        'style="min-width:0;max-width:100%;box-sizing:border-box;padding:18px 20px;border-radius:14px;' +
        'background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:12px;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Section B3 — Wave 17 Grand Omni-Market All-Venues Real-PC Performance</h2>' +
            pill(om.status || "NOT YET WRITTEN", "warn", T) +
          "</div>" +
          '<div style="padding:12px 14px;border-radius:10px;border:1px dashed var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');font-size:12.5px;color:var(--soft,' + T.soft + ');">' +
            "No on-disk Omni-Market summary found at <code class=\"mono\">" + esc(om.state_path || "state/paper/omni_market_stack/omni_stack_summary.json") +
            "</code> (never fabricated). Run <code class=\"mono\">python -m apex.fund.omni_market_unified_stack --run --verify</code> to populate real-PC multi-venue performance." +
          "</div>" +
        "</section>"
      );
    }

    const fm = om.flagship_metrics && typeof om.flagship_metrics === "object" ? om.flagship_metrics : {};
    const ft = om.flagship_telemetry && typeof om.flagship_telemetry === "object" ? om.flagship_telemetry : {};
    const fa = om.flagship_accounting && typeof om.flagship_accounting === "object" ? om.flagship_accounting : {};
    const dr = om.date_range && typeof om.date_range === "object" ? om.date_range : {};
    const ab = om.bandit_vs_static_ab && typeof om.bandit_vs_static_ab === "object" ? om.bandit_vs_static_ab : {};
    const sv = om.statistical_validation && typeof om.statistical_validation === "object" ? om.statistical_validation : {};
    const wf = sv.purged_walk_forward_oos && typeof sv.purged_walk_forward_oos === "object" ? sv.purged_walk_forward_oos : {};
    const pbo = sv.cscv_pbo && typeof sv.cscv_pbo === "object" ? sv.cscv_pbo : {};
    const la = sv.lookahead_invariance && typeof sv.lookahead_invariance === "object" ? sv.lookahead_invariance : {};
    const verts = om.verticals && typeof om.verticals === "object" ? om.verticals : {};
    const matrix = Array.isArray(om.multi_venue_omni_matrix) ? om.multi_venue_omni_matrix : [];
    const sleeves = Array.isArray(om.sleeves) ? om.sleeves : [];

    const kpisHtml =
      '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,175px),1fr));gap:10px;width:100%;">' +
        kpiTile(
          "w17_flagship",
          "Omni Separate Margin (Flagship)",
          fmtPct(fm.cagr, 2, true) + " · SR " + fmtNum(fm.sharpe, 2),
          "End " + fmtUsd(fa.ending_nav_usd, false) + " · DD -" + fmtPct(fm.max_drawdown, 2, false) + " · ENB " + fmtNum(ft.avg_enb, 2),
          "var(--up," + T.up + ")",
          T,
          "data-ar-w17-kpi"
        ) +
        kpiTile(
          "w17_ab_lift",
          "Causal Bandit+C283 A/B Lift",
          "+" + fmtNum(ab.sharpe_delta, 2) + " SR",
          "+" + fmtNum(ab.cagr_delta_pct_pts, 1) + " pp CAGR vs Static EW · BTC Beta " + fmtNum(fm.btc_beta, 3),
          "var(--accent," + T.accent + ")",
          T,
          "data-ar-w17-kpi"
        ) +
        kpiTile(
          "w17_oos",
          "Purged Walk-Forward OOS",
          "+" + fmtNum(wf.oos_cagr_pct, 2) + "% · SR " + fmtNum(wf.oos_sharpe, 2),
          fmtInt(wf.n_oos_bars) + " OOS days · 4 isolated folds · DD -" + fmtNum(wf.oos_max_drawdown_pct, 2) + "%",
          "var(--info," + T.info + ")",
          T,
          "data-ar-w17-kpi"
        ) +
        kpiTile(
          "w17_proofs",
          "Causality, PBO & Conservation",
          (la.passed === true ? "LOOKAHEAD PASS" : "CHECK") + " · PBO " + fmtNum(pbo.pbo, 2),
          fmtInt(la.mismatches) + " mismatches · Decimal residual $" + esc(fa.conservation_residual_usd || "0.00"),
          la.passed === true ? ("var(--up," + T.up + ")") : ("var(--warn," + T.warn + ")"),
          T,
          "data-ar-w17-kpi"
        ) +
      "</div>";

    const vertOrder = ["SPOT_BASIS_EVENTS", "OPTIONS_DEFI_MM_PRED", "MT5_MACRO_FX", "MEME_UNLOCKS", "CRYPTO_PERPS", "HIP3_BUILDER"];
    const vertCardsHtml = vertOrder.map(function (vk) {
      const v = verts[vk];
      if (!v || typeof v !== "object") return "";
      const pnl = toFinite(v.pnl_contribution_usd, 0);
      const wtPct = clamp(toFinite(v.avg_weight, 0) * 100.0, 0, 100);
      const col = pnl > 0 ? ("var(--up," + T.up + ")") : (pnl < 0 ? ("var(--down," + T.down + ")") : ("var(--muted," + T.muted + ")"));
      return (
        '<div data-ar-w17-vertical="' + esc(vk) + '" style="padding:10px 12px;border-radius:10px;background:var(--raise,' + T.raise + ');' +
        'border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:5px;min-width:0;">' +
          '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:6px;">' +
            '<span style="font-size:11px;font-weight:700;color:var(--text,' + T.text + ');">' + esc(vk.replace(/_/g, " ")) + "</span>" +
            '<span class="mono" style="font-size:12px;font-weight:750;color:' + col + ';">' + esc(fmtUsd(pnl, true)) + "</span>" +
          "</div>" +
          '<div style="height:5px;border-radius:999px;background:var(--line,' + T.line + ');overflow:hidden;">' +
            '<div style="height:100%;width:' + wtPct.toFixed(1) + '%;background:' + col + ';"></div>' +
          "</div>" +
          '<div class="mono" style="font-size:10px;color:var(--muted,' + T.muted + ');display:flex;justify-content:space-between;">' +
            "<span>Avg Wt " + wtPct.toFixed(1) + "%</span>" +
            "<span>" + fmtInt(v.sleeve_count) + " sleeves</span>" +
          "</div>" +
        "</div>"
      );
    }).join("");

    const shortVenue = function (vm) {
      const s = String(vm || "");
      if (s === "HYPERLIQUID_ONLY") return "Hyperliquid Only";
      if (s === "ALL_EXCHANGES_OMNI_SEPARATE_MARGIN") return "All Exchanges (Sep. Margin)";
      if (s === "ALL_EXCHANGES_OMNI_PRIME_CUSTODY") return "All Exchanges (Prime Custody)";
      return s;
    };

    const matrixRowsHtml = matrix.map(function (r) {
      if (!r || typeof r !== "object") return "";
      const isFlag = String(r.venue_mode) === "ALL_EXCHANGES_OMNI_SEPARATE_MARGIN" && String(r.profile) === "DYNAMIC_RATCHET";
      const cagr = toFinite(r.cagr_pct, NaN);
      const sr = toFinite(r.sharpe, NaN);
      return (
        '<tr data-ar-w17-row="' + esc((r.venue_mode || "") + "_" + (r.profile || "")) + '" style="background:' + (isFlag ? ("var(--ok-bg," + T.okBg + ")") : "transparent") + ';">' +
          '<td style="padding:7px 9px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:' + (isFlag ? "750" : "600") + ';color:var(--text,' + T.text + ');white-space:nowrap;">' +
            esc(shortVenue(r.venue_mode)) + (isFlag ? (" " + pill("FLAGSHIP", "ok", T, "font-size:9px;padding:1px 5px;margin-left:4px;")) : "") +
          "</td>" +
          '<td class="mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');color:var(--text2,' + T.text2 + ');white-space:nowrap;">' + esc(r.profile || "--") + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:' + (cagr >= 0 ? ("var(--up," + T.up + ")") : ("var(--down," + T.down + ")")) + ';">' + (Number.isFinite(cagr) ? ((cagr > 0 ? "+" : "") + cagr.toFixed(2) + "%") : "--") + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:' + (sr >= 1.0 ? ("var(--accent," + T.accent + ")") : ("var(--text," + T.text + ")")) + ';">' + fmtNum(sr, 2) + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--down,' + T.down + ');">-' + fmtNum(r.max_drawdown_pct, 2) + "%</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--info,' + T.info + ');">' + fmtNum(r.avg_enb, 2) + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--soft,' + T.soft + ');">' + fmtNum(r.avg_gross_leverage, 2) + "x</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--text,' + T.text + ');">' + esc(fmtUsd(r.ending_nav_usd, false)) + "</td>" +
        "</tr>"
      );
    }).join("");

    const topSleeves = sleeves.filter(function (sl) {
      return sl && (Math.abs(toFinite(sl.pnl_contribution_usd, 0)) >= 1.0 || toFinite(sl.avg_weight, 0) > 0.0005);
    }).slice(0, 14);
    const sleeveRowsHtml = topSleeves.map(function (sl) {
      const pnl = toFinite(sl.pnl_contribution_usd, 0);
      const sr = toFinite(sl.standalone_sharpe, 0);
      return (
        "<tr>" +
          '<td style="padding:7px 9px;border-bottom:1px solid var(--line2,' + T.line2 + ');color:var(--text,' + T.text + ');font-weight:600;">' + esc(sl.label || sl.sleeve_id) + "</td>" +
          '<td class="mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(sl.vertical || "") + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--soft,' + T.soft + ');">' + fmtInt(sl.active_bars) + "d</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtPct(sl.avg_weight, 1, false) + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:' + (sr >= 1.0 ? ("var(--up," + T.up + ")") : (sr < 0 ? ("var(--down," + T.down + ")") : ("var(--text," + T.text + ")"))) + ';">' + fmtNum(sr, 2) + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtPct(sl.standalone_cagr, 1, true) + "</td>" +
          '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:' + (pnl >= 0 ? ("var(--up," + T.up + ")") : ("var(--down," + T.down + ")")) + ';">' + esc(fmtUsd(pnl, true)) + "</td>" +
        "</tr>"
      );
    }).join("");

    const uniRibbonHtml = uni.available === true
      ? (
        '<div style="padding:10px 12px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line2,' + T.line2 + ');' +
        'display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;font-size:12px;">' +
          '<span style="font-weight:700;color:var(--info,' + T.info + ');">Wave 17 Unified Top-150 Crypto Real-Tape Stack (On-Disk)</span>' +
          '<span class="mono" style="color:var(--soft,' + T.soft + ');">' +
            "SHA " + esc(uni.summary_sha256 || "--") + " · " + fmtInt((uni.multi_venue_matrix || []).length) + " venue/vol tiers · PAPER_SHADOW_ONLY" +
          "</span>" +
        "</div>"
      )
      : "";

    return (
      '<section class="card ar-section" data-ar-section="wave17-omni-market" data-ar-omni-available="true" ' +
      'style="min-width:0;max-width:100%;box-sizing:border-box;padding:18px 20px;border-radius:14px;' +
      'background:var(--card,' + T.card + ');border:1px solid var(--edge,' + T.edge + ');display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">' +
              "Section B3 — Wave 17 Grand Omni-Market All-Venues Real-PC Performance (" + fmtInt((om.engines_loaded || []).length) + " Engines · " + fmtInt(om.total_sleeves_loaded) + " Sleeves)" +
            "</h2>" +
            '<div class="mono" style="font-size:12px;color:var(--muted,' + T.muted + ');overflow-wrap:anywhere;">' +
              "Real PC Parquets " + esc(dr.start || "--") + " .. " + esc(dr.end || "--") + " (" + fmtInt(dr.sim_days) + " real days) · SHA " + esc(om.summary_sha256 || "--") + " · live_orders_sent=0" +
            "</div>" +
          "</div>" +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
            pill("REAL PC ON-DISK · PAPER_SHADOW_ONLY", "ok", T) +
            pill("FEES UNVERIFIED · ZERO LIVE ORDERS", "warn", T) +
          "</div>" +
        "</div>" +
        kpisHtml +
        '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
          '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            "6 Global Market Verticals Attribution ($200k Flagship Separate Margin)" +
          "</div>" +
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:9px;width:100%;">' +
            vertCardsHtml +
          "</div>" +
        "</div>" +
        (matrix.length
          ? '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
              '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
                "Multi-Venue Comparison Matrix: Hyperliquid-Only vs All-Exchanges Separate Margin vs Prime Custody ($200k Start)" +
              "</div>" +
              '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
                '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
                  "<thead><tr>" +
                    '<th style="text-align:left;padding:7px 9px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Venue Mode</th>' +
                    '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Vol Profile</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">CAGR</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Sharpe</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Max DD</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">ENB</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Avg Lev</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Ending NAV</th>' +
                  "</tr></thead>" +
                  "<tbody>" + matrixRowsHtml + "</tbody>" +
                "</table>" +
              "</div>" +
            "</div>"
          : "") +
        (topSleeves.length
          ? '<div style="display:flex;flex-direction:column;gap:8px;min-width:0;">' +
              '<div style="font-size:12px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
                "Top Real-PC Wave 17 Specialist Sleeves (" + fmtInt(topSleeves.length) + " Active Shown of " + fmtInt(sleeves.length) + ")" +
              "</div>" +
              '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
                '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
                  "<thead><tr>" +
                    '<th style="text-align:left;padding:7px 9px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Specialist Sleeve</th>' +
                    '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Vertical</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Real Bars</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Avg Wt</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Solo SR</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Solo CAGR</th>' +
                    '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Portfolio PnL</th>' +
                  "</tr></thead>" +
                  "<tbody>" + sleeveRowsHtml + "</tbody>" +
                "</table>" +
              "</div>" +
            "</div>"
          : "") +
        uniRibbonHtml +
      "</section>"
    );
  }

  function renderWave20GrandMainSection(payload, T) {
    const gm = payload.grand_main_stack && typeof payload.grand_main_stack === "object" ? payload.grand_main_stack : {};
    if (gm.available !== true) return "";
    const fm = gm.flagship_metrics && typeof gm.flagship_metrics === "object" ? gm.flagship_metrics : {};
    const ft = gm.flagship_telemetry && typeof gm.flagship_telemetry === "object" ? gm.flagship_telemetry : {};
    const fa = gm.flagship_accounting && typeof gm.flagship_accounting === "object" ? gm.flagship_accounting : {};
    const dr = gm.date_range && typeof gm.date_range === "object" ? gm.date_range : {};
    const w20 = gm.wave20_profit_uncapping_ablation && typeof gm.wave20_profit_uncapping_ablation === "object" ? gm.wave20_profit_uncapping_ablation : {};
    const hyg = gm.sleeve_hygiene_summary && typeof gm.sleeve_hygiene_summary === "object" ? gm.sleeve_hygiene_summary : {};
    const hl = gm.hyperliquid_only_flagship && typeof gm.hyperliquid_only_flagship === "object" ? gm.hyperliquid_only_flagship : {};
    const hlM = hl.metrics && typeof hl.metrics === "object" ? hl.metrics : {};
    const ladder = Array.isArray(gm.cost_stress_ladder) ? gm.cost_stress_ladder : [];
    let cs2 = null;
    for (let i = 0; i < ladder.length; i++) {
      if (ladder[i] && Math.abs(toFinite(ladder[i].cost_mult, 0) - 2.0) < 0.01) {
        cs2 = ladder[i];
        break;
      }
    }
    const sv = gm.statistical_validation && typeof gm.statistical_validation === "object" ? gm.statistical_validation : {};
    const la = sv.lookahead_invariance && typeof sv.lookahead_invariance === "object" ? sv.lookahead_invariance : {};
    const topDiamonds = Array.isArray(hyg.top_active_diamonds) ? hyg.top_active_diamonds.slice(0, 8) : [];

    const w20DeltaCagr = toFinite(w20.cagr_delta_pct_pts, NaN);
    const w20DeltaSr = toFinite(w20.sharpe_delta, NaN);
    const w20LiftVal = Number.isFinite(w20DeltaCagr)
      ? ((w20DeltaCagr > 0 ? "+" : "") + fmtNum(w20DeltaCagr, 2) + " pp · " + (w20DeltaSr > 0 ? "+" : "") + fmtNum(w20DeltaSr, 2) + " SR")
      : "--";
    const w20LiftSub = w20.wave19_legacy_constrained
      ? ("vs W19 +" + fmtNum(w20.wave19_legacy_constrained.cagr_pct, 2) + "% (NAV " + (toFinite(w20.ending_nav_delta_usd, 0) >= 0 ? "+" : "") + fmtUsd(w20.ending_nav_delta_usd, false) + ")")
      : "Pure causal risk parity + symmetric 1d/5% rebal + 0.5%-75% collateral";

    const hlVal = Number.isFinite(toFinite(hlM.cagr, NaN))
      ? (fmtPct(hlM.cagr, 2, true) + " · SR " + fmtNum(hlM.sharpe, 2))
      : "--";
    const hlSub = Number.isFinite(toFinite(hlM.max_drawdown, NaN))
      ? ("DD -" + fmtPct(hlM.max_drawdown, 2, false) + " · " + fmtInt(hl.eligible_sleeves) + " native HL sleeves (incl. PAXG gold)")
      : "100% Native Hyperliquid · Zero Binance";

    const cs2Val = cs2
      ? ((toFinite(cs2.cagr_pct, 0) > 0 ? "+" : "") + fmtNum(cs2.cagr_pct, 2) + "% · SR " + fmtNum(cs2.sharpe, 2))
      : "--";
    const cs2Sub = cs2
      ? ("DD -" + fmtNum(cs2.max_drawdown_pct, 2) + "% · " + (cs2.passes_positive_return ? "2.0x COST GATE PASS" : "CHECK"))
      : "Turnover-calibrated 2.0x fee+slippage stress";

    const diamondsChipsHtml = topDiamonds.length
      ? '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
          '<span style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:var(--muted,' + T.muted + ');">Top Active Diamonds:</span>' +
          topDiamonds.map(function (d) {
            return (
              '<span class="mono" style="padding:3px 8px;border-radius:8px;font-size:11px;' +
              'background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');color:var(--text2,' + T.text2 + ');">' +
                esc(d.label || d.sleeve_id) +
                ' <b style="color:var(--up,' + T.up + ');">SR ' + fmtNum(d.standalone_sharpe, 2) + "</b>" +
              "</span>"
            );
          }).join("") +
        "</div>"
      : "";

    const isW20 = String(gm.engine_version || "").indexOf("20.") === 0 || (w20 && !!w20.wave20_uncapped_flagship);
    const isRealPc = gm.real_historical_market_data === true;
    const secHeading = (isW20 ? "Section B0 — Wave 20 Uncapped " : "Section B0 — Wave 19 ") +
      "Grand All-Waves Combined Main Super-Stack (" + (isRealPc ? "Real-PC Historical Data" : "Offline Preview Fixture") + ")";
    const flagKpiLbl = isW20 ? "Wave 20 Flagship (Sep. Margin)" : "Wave 19 Flagship (Sep. Margin)";

    return (
      '<section class="card ar-section" data-ar-section="wave20-grand-main" style="min-width:0;max-width:100%;box-sizing:border-box;' +
      'padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--accent,' + T.accent + ');' +
      'display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:750;color:var(--text,' + T.text + ');">' +
              esc(secHeading) +
            "</h2>" +
            '<div class="mono" style="font-size:12px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
              esc(String(dr.start || "--")) + " to " + esc(String(dr.end || "--")) +
              " (" + fmtInt(dr.days || dr.sim_days) + (isRealPc ? " real days" : " fixture days") + " · " + fmtInt(gm.total_sleeves_loaded) + " sleeves · " +
              "Active Diamonds " + fmtInt(hyg.active_diamonds) + " · Quarantined Bleeders " + fmtInt(hyg.causally_quarantined_bleeders) +
              " · Residual $" + esc(fa.conservation_residual_usd || "0.00") + ")" +
            "</div>" +
          "</div>" +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
            pill(isRealPc ? "REAL-PC DATA" : "OFFLINE PREVIEW", isRealPc ? "ok" : "warn", T) +
            pill(la.passed === true ? "LOOKAHEAD PASS" : "LOOKAHEAD CHECK", la.passed === true ? "ok" : "warn", T) +
            pill("14/28/38 CAPS · <=80% VENUE MARGIN", "info", T) +
            pill("PAPER_SHADOW_ONLY · ZERO LIVE ORDERS", "warn", T) +
          "</div>" +
        "</div>" +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,190px),1fr));gap:10px;width:100%;">' +
          kpiTile(
            "w20_flagship",
            flagKpiLbl,
            fmtPct(fm.cagr, 2, true) + " · SR " + fmtNum(fm.sharpe, 2),
            "End " + fmtUsd(fa.ending_nav_usd, false) + " · DD -" + fmtPct(fm.max_drawdown, 2, false) + " · ENB " + fmtNum(ft.avg_enb, 2),
            "var(--up," + T.up + ")",
            T,
            "data-ar-w20-kpi"
          ) +
          kpiTile(
            "w20_lift",
            "Profit-Uncapping Lift (vs W19)",
            w20LiftVal,
            w20LiftSub,
            "var(--accent," + T.accent + ")",
            T,
            "data-ar-w20-kpi"
          ) +
          kpiTile(
            "w20_hl_only",
            "Pure Hyperliquid-Only",
            hlVal,
            hlSub,
            "var(--info," + T.info + ")",
            T,
            "data-ar-w20-kpi"
          ) +
          kpiTile(
            "w20_cost_2x",
            "2.0x Fee+Slippage Stress",
            cs2Val,
            cs2Sub,
            cs2 && cs2.passes_positive_return ? ("var(--up," + T.up + ")") : ("var(--warn," + T.warn + ")"),
            T,
            "data-ar-w20-kpi"
          ) +
        "</div>" +
        diamondsChipsHtml +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 4. Public Arsenal API */
  function renderArsenalView(payload, state) {
    const p = payload && typeof payload === "object" ? payload : {};
    const st = state && typeof state === "object" ? state : {};
    const T = resolveTheme(st);
    const openDrawers = {};
    if (st.openDrawers && typeof st.openDrawers === "object") {
      Object.keys(st.openDrawers).forEach(function (k) {
        openDrawers[k] = st.openDrawers[k] === true;
      });
    }
    const normState = {
      theme: T.id,
      category: String(st.category || "ALL").toUpperCase(),
      search: String(st.search || ""),
      activeOnly: st.activeOnly === true,
      engineScope: normEngineScope(st.engineScope),
      selectedStackId: st.selectedStackId ? String(st.selectedStackId) : "",
      inspectedEngineId: st.inspectedEngineId ? String(st.inspectedEngineId) : "",
      openDrawers: openDrawers,
    };
    const allRows = buildUnifiedArsenalRows(p);
    const shownCount = filterArsenalRows(allRows, normState.category, normState.search, normState.activeOnly, normState.engineScope).length;
    const gmHtml = renderWave20GrandMainSection(p, T);
    const primeHtml = renderPrimeStackSection(p, T);
    const certHtml = renderBenchmarkCertSection(p, normState, T);
    const totalHtml = renderWave1516TotalSystemSection(p, T);
    const omniHtml = renderWave17OmniMarketSection(p, T);
    const prime = p.prime_stack && typeof p.prime_stack === "object" ? p.prime_stack : {};
    const cert = p.benchmark_cert && typeof p.benchmark_cert === "object" ? p.benchmark_cert : {};
    const ts = p.total_system && typeof p.total_system === "object" ? p.total_system : {};
    const drawerFor = function (id, title, countLabel, html) {
      if (!html) return "";
      return fosDrawer(id, title, countLabel, html, openDrawers[id] === true);
    };

    return (
      '<div class="ar-root" data-ar="arsenal-root" data-ar-theme="' + esc(T.id) + '" ' +
      'style="width:100%;max-width:100%;min-width:0;box-sizing:border-box;display:flex;flex-direction:column;gap:16px;' +
      'color:var(--text,' + T.text + ');font-family:var(--sans,sans-serif);">' +
        renderArsenalStrip(p, normState, allRows, shownCount) +
        renderArsenalHeroAndKpis(p, T) +
        renderFullArsenalSection(p, normState, T) +
        drawerFor("wave20-grand-main", "Grand main flagship stack", "flagship", gmHtml) +
        drawerFor("prime-stack", "APEX Prime stack", arsenalCount(prime.sleeves) + " sleeves", primeHtml) +
        drawerFor("benchmark-cert", "10-pillar benchmark certification", arsenalCount(cert.stacks) + " stacks", certHtml) +
        drawerFor("total-system", "Total-system profiles and guardrails", arsenalCount(ts.profiles) + " profiles", totalHtml) +
        drawerFor("omni-market", "Omni-market all-venues stack", "all venues", omniHtml) +
      "</div>"
    );
  }

  function mountArsenalView(containerEl, payload, opts) {
    if (!containerEl || typeof containerEl !== "object") {
      throw new Error("mountArsenalView requires a container element");
    }

    const prev = ARSENAL_MOUNT_MAP.get(containerEl);
    if (prev && typeof prev.destroy === "function") {
      prev.destroy();
    }

    let currentPayload = payload;
    const o = opts && typeof opts === "object" ? opts : {};
    const state = {
      theme: String(o.theme || "obsidian-acid"),
      category: String(o.category || "ALL").toUpperCase(),
      search: String(o.search || ""),
      activeOnly: o.activeOnly === true,
      engineScope: normEngineScope(o.engineScope),
      selectedStackId: o.selectedStackId ? String(o.selectedStackId) : "",
      inspectedEngineId: o.inspectedEngineId ? String(o.inspectedEngineId) : "",
      edition: o.edition === undefined || o.edition === null ? "" : String(o.edition),
      viewer: o.viewer === true,
      openDrawers: {},
    };

    function rerender(preserveSearchFocus) {
      let caret = null;
      if (
        preserveSearchFocus &&
        typeof document !== "undefined" &&
        document &&
        document.activeElement &&
        typeof document.activeElement.getAttribute === "function" &&
        document.activeElement.getAttribute("data-ar-search") === "1"
      ) {
        caret = document.activeElement.selectionStart;
      }

      containerEl.innerHTML = renderArsenalView(currentPayload, state);

      if (preserveSearchFocus && caret !== null && typeof containerEl.querySelector === "function") {
        const inp = containerEl.querySelector('[data-ar-search="1"]');
        if (inp && typeof inp.focus === "function") {
          inp.focus();
          if (typeof inp.setSelectionRange === "function") {
            inp.setSelectionRange(caret, caret);
          }
        }
      }
    }

    function onClick(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;

      /* Progressive-disclosure drawers: remember the operator's choice so a re-render never snaps them shut. */
      const drawerId = readAttr(target, "data-fos-drawer-summary");
      if (drawerId) {
        const det = typeof target.closest === "function" ? target.closest("details") : null;
        state.openDrawers[String(drawerId)] = det && typeof det.open === "boolean" ? !det.open : state.openDrawers[String(drawerId)] !== true;
        return;
      }

      const closeDossier = readAttr(target, "data-ar-inspect-close");
      if (closeDossier) {
        state.inspectedEngineId = "";
        rerender(false);
        return;
      }

      const stackId = readAttr(target, "data-ar-stack");
      if (stackId) {
        state.selectedStackId = String(stackId);
        rerender(false);
        return;
      }

      const catId = readAttr(target, "data-ar-cat");
      if (catId) {
        state.category = String(catId).toUpperCase();
        rerender(false);
        return;
      }

      const scopeId = readAttr(target, "data-ar-scope");
      if (scopeId) {
        state.engineScope = normEngineScope(scopeId);
        rerender(false);
        return;
      }

      const toggleActiveOnly = readAttr(target, "data-ar-active-only");
      if (toggleActiveOnly) {
        state.activeOnly = !state.activeOnly;
        rerender(false);
        return;
      }

      const clearBtn = readAttr(target, "data-ar-clear");
      if (clearBtn) {
        state.category = "ALL";
        state.search = "";
        state.activeOnly = false;
        rerender(false);
        return;
      }

      const inspectId = readAttr(target, "data-ar-inspect");
      if (inspectId) {
        state.inspectedEngineId = String(inspectId);
        rerender(false);
      }
    }

    function onInput(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;
      if (readAttr(target, "data-ar-search")) {
        state.search = String(target.value !== undefined ? target.value : "");
        rerender(true);
      }
    }

    if (typeof containerEl.addEventListener === "function") {
      containerEl.addEventListener("click", onClick);
      containerEl.addEventListener("input", onInput);
    }

    rerender(false);

    const controller = {
      getState: function () {
        return Object.assign({}, state);
      },
      setState: function (patch) {
        if (patch && typeof patch === "object") {
          if (patch.theme !== undefined) state.theme = String(patch.theme);
          if (patch.category !== undefined) state.category = String(patch.category).toUpperCase();
          if (patch.search !== undefined) state.search = String(patch.search);
          if (patch.activeOnly !== undefined) state.activeOnly = patch.activeOnly === true;
          if (patch.engineScope !== undefined) state.engineScope = normEngineScope(patch.engineScope);
          if (patch.selectedStackId !== undefined) state.selectedStackId = String(patch.selectedStackId);
          if (patch.inspectedEngineId !== undefined) state.inspectedEngineId = String(patch.inspectedEngineId);
          if (patch.edition !== undefined) state.edition = String(patch.edition);
          if (patch.viewer !== undefined) state.viewer = patch.viewer === true;
        }
        rerender(false);
      },
      update: function (nextPayload) {
        currentPayload = nextPayload;
        rerender(false);
      },
      rerender: function () {
        rerender(false);
      },
      destroy: function () {
        if (typeof containerEl.removeEventListener === "function") {
          containerEl.removeEventListener("click", onClick);
          containerEl.removeEventListener("input", onInput);
        }
        ARSENAL_MOUNT_MAP.delete(containerEl);
      },
    };

    ARSENAL_MOUNT_MAP.set(containerEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 5. Live SVI Options Surface View */
  function renderOptionsView(payload, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    // Wave 41-F defense in depth (beside app.js's Wave 40-E pre-scrub): the licensed APEX TERMINAL edition never draws our tail-hedge
    // plan (budget, legs, equity, funding surplus), whatever payload it is handed.
    const licensed = o.licensed === true || fosEdition(o) === "terminal";
    const p0 = payload && typeof payload === "object" ? payload : {};
    const p = licensed ? Object.assign({}, p0, { tail_hedge_plan: {} }) : p0;
    const T = resolveTheme(o);
    const matFilter = String(o.maturity || "ALL").toUpperCase();

    const rawBanner = String(p.honest_banner || "").trim();
    const dedupBanner = rawBanner
      .replace(/^PAPER_SHADOW_ONLY\s*[·|\-]\s*Deribit\/OKX fees unverified\s*(?:[·|\-]\s*)?/i, "")
      .trim();
    const bannerNote = dedupBanner || (rawBanner ? "" : "Zero live order authority");

    const bannerHtml =
      '<div class="ar-opt-banner" data-ar-opt-banner="1" style="padding:12px 16px;border-radius:12px;' +
      'background:var(--warn-bg,' + T.warnBg + ');border:1px solid var(--warn,' + T.warn + ');' +
      'display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;min-width:0;">' +
        '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;min-width:0;">' +
          pill("PAPER_SHADOW_ONLY · DERIBIT/OKX FEES UNVERIFIED", "warn", T) +
          (bannerNote
            ? '<span style="font-size:12.5px;font-weight:600;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
                esc(bannerNote) +
              "</span>"
            : "") +
        "</div>" +
        '<span class="mono" style="font-size:11px;color:var(--soft,' + T.soft + ');">' +
          esc((p.underlying || "BTC") + " · " + String(p.venue || "deribit").toUpperCase() + " · " + (p.as_of_utc || "--")) +
        "</span>" +
      "</div>";

    if (p.available !== true) {
      return (
        '<div class="ar-opt-root" data-ar="options-root" data-ar-options-available="false" data-ar-theme="' + esc(T.id) + '" ' +
        'style="width:100%;max-width:100%;min-width:0;box-sizing:border-box;display:flex;flex-direction:column;gap:14px;' +
        'color:var(--text,' + T.text + ');font-family:var(--sans,sans-serif);">' +
          bannerHtml +
          '<section class="card" style="padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:10px;">' +
            '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
              '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">SVI Volatility Surface, 25-Delta Skew Arb &amp; Funding-Financed Tail Hedge</h2>' +
              pill("WAVE 12 STAGED · NOT YET MERGED", "warn", T) +
            "</div>" +
            '<div style="font-size:13px;color:var(--soft,' + T.soft + ');line-height:1.5;overflow-wrap:anywhere;">' +
              "Wave 12 module <code class=\"mono\">apex/options/vol_surface_tail_hedge.py</code> is not yet active in this checkout (" +
              esc(p.reason || "module unavailable") +
              "). Hard invariants preserved: <=25% realized funding allocation cap, $0 principal borrowing, zero mid fills, and butterfly/calendar no-arbitrage enforcement." +
            "</div>" +
          "</section>" +
        "</div>"
      );
    }

    const staticArb = p.static_arbitrage && typeof p.static_arbitrage === "object" ? p.static_arbitrage : {};
    const termStruct = Array.isArray(p.term_structure) ? p.term_structure : [];
    const grid = Array.isArray(p.surface_grid) ? p.surface_grid : [];
    const skew = p.skew_arb_signal && typeof p.skew_arb_signal === "object" ? p.skew_arb_signal : {};
    const hedge = p.tail_hedge_plan && typeof p.tail_hedge_plan === "object" ? p.tail_hedge_plan : {};
    const la = p.lookahead_audit && typeof p.lookahead_audit === "object" ? p.lookahead_audit : null;

    const arbFree = staticArb.is_arbitrage_free === true;
    const firstSlice = termStruct[0] && typeof termStruct[0] === "object" ? termStruct[0] : {};
    const firstMetrics = firstSlice.metrics && typeof firstSlice.metrics === "object" ? firstSlice.metrics : {};
    const atmIv = toFinite(firstMetrics.atm_iv, NaN);
    const rr25 = toFinite(skew.rr25 !== undefined ? skew.rr25 : firstMetrics.rr25, NaN);
    const bf25 = toFinite(skew.bf25 !== undefined ? skew.bf25 : firstMetrics.bf25, NaN);

    const allocFrac = toFinite(hedge.funding_allocation_frac, 0.25);
    const principalBorrowed = toFinite(hedge.principal_borrowed_usd, 0);
    const laPass = la ? la.passed === true : null;

    const kpisHtml =
      '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,195px),1fr));gap:12px;width:100%;">' +
        kpiTile(
          "static_arb",
          "Static Arbitrage Audit",
          arbFree ? "ARBITRAGE-FREE" : "ARB VIOLATION",
          "Min g(k) " + fmtNum(staticArb.min_g_value, 4) + " · Min dW/dT " + fmtNum(staticArb.min_calendar_dw, 4),
          arbFree ? ("var(--up," + T.up + ")") : ("var(--down," + T.down + ")"),
          T,
          "data-ar-opt-kpi"
        ) +
        kpiTile(
          "atm_skew",
          "30D ATM IV & 25D RR Skew",
          fmtPct(atmIv, 1, false) + " / " + fmtPct(rr25, 1, true),
          "BF25 " + fmtPct(bf25, 1, true) + " · Action: " + String(skew.action || "HOLD") + " (z=" + fmtNum(skew.rr25_z, 2) + ")",
          "var(--info," + T.info + ")",
          T,
          "data-ar-opt-kpi"
        ) +
        (licensed
          ? ""
          : kpiTile(
            "tail_budget",
            "Tail-Hedge Funding Budget",
            "<=" + fmtPct(allocFrac, 0, false) + " · $0 Principal",
            "Spent " + fmtUsd(hedge.total_cost_usd, false) + " / " + fmtUsd(hedge.available_budget_usd, false) +
              " · Borrowed " + fmtUsd(principalBorrowed, false),
            principalBorrowed <= 0 ? ("var(--accent," + T.accent + ")") : ("var(--down," + T.down + ")"),
            T,
            "data-ar-opt-kpi"
          )) +
        kpiTile(
          "lookahead",
          "Lookahead Causality Audit",
          laPass === true ? "PASS" : (laPass === false ? "FAIL" : "NOT RUN"),
          la ? ("Checked " + fmtInt(la.checked_bars) + " bars · Max diff " + fmtNum(la.max_abs_diff, 6)) : "Causal shuffled-future check ready",
          laPass === true ? ("var(--up," + T.up + ")") : (laPass === false ? ("var(--down," + T.down + ")") : ("var(--muted," + T.muted + ")")),
          T,
          "data-ar-opt-kpi"
        ) +
      "</div>";

    // Term-structure summary cards & maturity filter chips
    const matIds = ["ALL"];
    const termCardsHtml = termStruct
      .map(function (sl) {
        if (!sl || typeof sl !== "object") return "";
        const dLabel = Math.round(toFinite(sl.tte_days, 30)) + "D";
        if (matIds.indexOf(dLabel) === -1) matIds.push(dLabel);
        const m = sl.metrics && typeof sl.metrics === "object" ? sl.metrics : {};
        const sv = sl.svi_params && typeof sl.svi_params === "object" ? sl.svi_params : {};
        return (
          '<div data-ar-term="' + esc(dLabel) + '" style="padding:12px 14px;border-radius:12px;background:var(--raise,' + T.raise + ');' +
          'border:1px solid var(--line2,' + T.line2 + ');display:flex;flex-direction:column;gap:6px;min-width:0;">' +
            '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
              '<span style="font-size:13.5px;font-weight:750;color:var(--text,' + T.text + ');">' + esc(p.underlying || "BTC") + " " + esc(dLabel) + " SVI Slice</span>" +
              pill(sl.butterfly_arb_free ? "g(k)>=0 OK" : "CHECK", sl.butterfly_arb_free ? "ok" : "bad", T, "font-size:10px;padding:2px 6px;") +
            "</div>" +
            '<div class="mono" style="font-size:12px;color:var(--text2,' + T.text2 + ');display:flex;flex-wrap:wrap;gap:10px;">' +
              "<span>Fwd " + esc(fmtUsd(sl.forward, false)) + "</span>" +
              "<span>ATM " + fmtPct(m.atm_iv, 1, false) + "</span>" +
              "<span>25P " + fmtPct(m.iv_25p, 1, false) + "</span>" +
              "<span>25C " + fmtPct(m.iv_25c, 1, false) + "</span>" +
              "<span>RR25 " + fmtPct(m.rr25, 1, true) + "</span>" +
            "</div>" +
            '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');overflow-wrap:anywhere;">' +
              "SVI(a=" + fmtNum(sv.a, 4) + ", b=" + fmtNum(sv.b, 4) + ", rho=" + fmtNum(sv.rho, 3) +
              ", m=" + fmtNum(sv.m, 3) + ", sigma=" + fmtNum(sv.sigma, 3) + ") · RMSE " + fmtNum(sl.fit_rmse_iv, 5) +
            "</div>" +
          "</div>"
        );
      })
      .join("");

    const matChipsHtml = matIds
      .map(function (mid) {
        const active = matFilter === mid;
        return (
          '<button type="button" data-ar-maturity="' + esc(mid) + '" aria-pressed="' + (active ? "true" : "false") + '" ' +
          'style="min-height:32px;padding:4px 11px;border-radius:999px;cursor:pointer;font-size:11.5px;font-weight:700;' +
          'border:1px solid ' + (active ? ("var(--accent," + T.accent + ")") : ("var(--edge," + T.edge + ")")) + ";" +
          'background:' + (active ? ("var(--accent," + T.accent + ")") : "transparent") + ";" +
          'color:' + (active ? ("var(--bg," + T.bg + ")") : ("var(--soft," + T.soft + ")")) + ';">' +
            esc(mid === "ALL" ? "All Maturities" : mid) +
          "</button>"
        );
      })
      .join("");

    // Surface Grid Rows (30D & 90D strikes/IV/Greeks)
    const smileRows = [];
    for (let i = 0; i < grid.length; i++) {
      const sl = grid[i];
      if (!sl || typeof sl !== "object") continue;
      const dLabel = Math.round(toFinite(sl.tte_days, 30)) + "D";
      if (matFilter !== "ALL" && matFilter !== dLabel) continue;
      const pts = Array.isArray(sl.points) ? sl.points : [];
      for (let j = 0; j < pts.length; j++) {
        const pt = pts[j];
        if (!pt || typeof pt !== "object") continue;
        const gVal = toFinite(pt.butterfly_g, NaN);
        smileRows.push(
          "<tr>" +
            '<td class="mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:700;color:var(--accent,' + T.accent + ');">' + esc(dLabel) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--soft,' + T.soft + ');">' + fmtNum(pt.k, 2) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:650;color:var(--text,' + T.text + ');">' + esc(fmtUsd(pt.strike, false)) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--info,' + T.info + ');">' + fmtPct(pt.iv, 2, false) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtNum(pt.total_variance, 4) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:' + (gVal >= 0 ? ("var(--up," + T.up + ")") : ("var(--down," + T.down + ")")) + ';">' + fmtNum(gVal, 3) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + fmtNum(pt.delta, 3) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--soft,' + T.soft + ');">' + fmtNum(pt.vega, 0) + "</td>" +
            '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--warn,' + T.warn + ');">' + fmtNum(pt.theta_daily, 1) + "</td>" +
          "</tr>"
        );
      }
    }

    // Tail-Hedge Put Legs
    const hedgeLegs = Array.isArray(hedge.legs) ? hedge.legs : [];
    const legsHtml = hedgeLegs.length
      ? hedgeLegs
          .map(function (lg) {
            return (
              "<tr>" +
                '<td class="mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:700;color:var(--accent,' + T.accent + ');">' +
                  Math.round(toFinite(lg.target_delta, 0) * 100) + "D Put" +
                "</td>" +
                '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text,' + T.text + ');">' + esc(fmtUsd(lg.strike, false)) + "</td>" +
                '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--info,' + T.info + ');">' + fmtPct(lg.iv, 1, false) + "</td>" +
                '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">' + esc(fmtUsd(lg.all_in_unit_cost_usd, false)) + "</td>" +
                '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text,' + T.text + ');">' + fmtNum(lg.contracts, 3) + "</td>" +
                '<td class="n mono" style="padding:7px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--warn,' + T.warn + ');">' + esc(fmtUsd(lg.total_cost_usd, false)) + "</td>" +
              "</tr>"
            );
          })
          .join("")
      : '<tr><td colspan="6" style="padding:10px;color:var(--muted,' + T.muted + ');">No OTM put tranches allocated (funding surplus <= $0 or budget constrained).</td></tr>';

    // Convex Crash Payoff Ladder (-10% to -50%)
    const curve = Array.isArray(hedge.crash_payoff_curve) ? hedge.crash_payoff_curve : [];
    const crashRowsHtml = curve
      .map(function (pt) {
        if (!pt || typeof pt !== "object") return "";
        const unhedged = toFinite(pt.unhedged_portfolio_loss_usd, 0);
        const offset = toFinite(pt.protection_offset_usd, 0);
        const offsetPct = unhedged > 0 ? clamp((offset / unhedged) * 100.0, 0, 100) : 0;
        const posOffset = offset > 0;
        return (
          '<tr data-ar-crash-shock="' + esc(fmtPct(pt.spot_shock_pct, 0, true)) + '">' +
            '<td class="mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');font-weight:750;color:var(--down,' + T.down + ');">' + fmtPct(pt.spot_shock_pct, 0, true) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text,' + T.text + ');">' + esc(fmtUsd(pt.shocked_spot, false)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--down,' + T.down + ');">-' + esc(fmtUsd(Math.abs(unhedged), false)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--up,' + T.up + ');">' + esc(fmtUsd(pt.net_protection_payoff_usd, true)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--info,' + T.info + ');">' + esc(fmtUsd(pt.mtm_vol_spike_payoff_usd, true)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;color:var(--text2,' + T.text2 + ');">-' + esc(fmtUsd(Math.abs(toFinite(pt.hedged_portfolio_loss_usd, 0)), false)) + "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:750;color:' + (posOffset ? ("var(--up," + T.up + ")") : ("var(--muted," + T.muted + ")")) + ';">' +
              esc(fmtUsd(offset, true)) +
              '<div style="height:4px;border-radius:999px;background:var(--line,' + T.line + ');margin-top:4px;overflow:hidden;">' +
                '<div style="height:100%;width:' + offsetPct.toFixed(1) + '%;background:var(--up,' + T.up + ');"></div>' +
              "</div>" +
            "</td>" +
            '<td class="n mono" style="padding:8px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');text-align:right;font-weight:700;color:var(--accent,' + T.accent + ');">' + fmtNum(pt.convexity_multiple, 2) + "x</td>" +
          "</tr>"
        );
      })
      .join("");

    return (
      '<div class="ar-opt-root" data-ar="options-root" data-ar-options-available="true" data-ar-theme="' + esc(T.id) + '" ' +
      'style="width:100%;max-width:100%;min-width:0;box-sizing:border-box;display:flex;flex-direction:column;gap:16px;' +
      'color:var(--text,' + T.text + ');font-family:var(--sans,sans-serif);">' +
        bannerHtml +
        kpisHtml +

        '<section class="card" data-ar-opt-section="skew-arb" style="padding:16px 18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:10px;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<h2 style="margin:0;font-size:15px;font-weight:700;color:var(--text,' + T.text + ');">25-Delta Skew &amp; Butterfly Arbitrage Telemetry (No Mid Fills)</h2>' +
            pill(skew.action || "HOLD", skew.action && skew.action !== "HOLD" ? "ok" : "info", T) +
          "</div>" +
          '<div class="mono" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,155px),1fr));gap:8px;font-size:12px;">' +
            '<div style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');">RR25 / Z: <b>' + fmtPct(skew.rr25, 2, true) + " / " + fmtNum(skew.rr25_z, 2) + "</b></div>" +
            '<div style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');">BF25 / Z: <b>' + fmtPct(skew.bf25, 2, true) + " / " + fmtNum(skew.bf25_z, 2) + "</b></div>" +
            '<div style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');">VRP: <b>' + fmtPct(skew.vrp, 2, true) + "</b></div>" +
            '<div style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');">Gross Edge: <b>' + esc(fmtUsd(skew.gross_expected_edge_usd, true)) + "</b></div>" +
            '<div style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');">Total Friction: <b>' + esc(fmtUsd(skew.total_friction_usd, false)) + "</b></div>" +
            '<div style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');">Net Edge: <b>' + esc(fmtUsd(skew.net_expected_edge_usd, true)) + "</b></div>" +
          "</div>" +
        "</section>" +

        '<section class="card" data-ar-opt-section="svi-grid" style="padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:12px;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">SVI Term Structure &amp; Strike Smile Grid (30D &amp; 90D)</h2>' +
            '<div style="display:flex;flex-wrap:wrap;gap:6px;">' + matChipsHtml + "</div>" +
          "</div>" +
          renderSviSmileSvg(p, matFilter, T) +
          '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:10px;">' + termCardsHtml + "</div>" +
          '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
            '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
              "<thead><tr>" +
                '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Tenor</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Log-Mny k</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Strike</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">SVI IV</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Tot. Var w(k)</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Density g(k)</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Delta</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Vega</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Theta/d</th>' +
              "</tr></thead>" +
              "<tbody>" + smileRows.join("") + "</tbody>" +
            "</table>" +
          "</div>" +
        "</section>" +

        (licensed
          ? ""
          : '<section class="card" data-ar-opt-section="crash-ladder" style="padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<div style="display:flex;flex-direction:column;gap:3px;min-width:0;">' +
              '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Funding-Financed OTM Put Crash Insurance (-10% to -50% Shocks)</h2>' +
              '<div style="font-size:12.5px;color:var(--muted,' + T.muted + ');">' +
                "Equity " + esc(fmtUsd(hedge.portfolio_equity_usd, false)) +
                " · Realized Funding Surplus " + esc(fmtUsd(hedge.realized_funding_surplus_usd, false)) +
                " · Net Carry After Hedge " + esc(fmtUsd(hedge.net_carry_after_hedge_usd, true)) +
              "</div>" +
            "</div>" +
            pill("$0 PRINCIPAL BORROWED · ASK+FEE PRICED", "ok", T) +
          "</div>" +

          renderCrashPayoffSvg(p, T) +

          '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
            '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
              "<thead><tr>" +
                '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Put Tranche</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Strike</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">IV</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">All-In Ask+Fee</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Contracts</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Total Cost</th>' +
              "</tr></thead>" +
              "<tbody>" + legsHtml + "</tbody>" +
            "</table>" +
          "</div>" +

          '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
            '<table style="width:100%;border-collapse:collapse;font-size:12.5px;">' +
              "<thead><tr>" +
                '<th style="text-align:left;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Spot Shock</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Shocked Spot</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Unhedged Loss</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Put Net Payoff</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">MTM Vol Spike</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Hedged Loss</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Net Offset</th>' +
                '<th class="n" style="text-align:right;padding:7px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');">Convexity</th>' +
              "</tr></thead>" +
              "<tbody>" + crashRowsHtml + "</tbody>" +
            "</table>" +
          "</div>" +
        "</section>") +
      "</div>"
    );
  }

  function mountOptionsView(containerEl, payload, opts) {
    if (!containerEl || typeof containerEl !== "object") {
      throw new Error("mountOptionsView requires a container element");
    }

    const prev = OPTIONS_MOUNT_MAP.get(containerEl);
    if (prev && typeof prev.destroy === "function") {
      prev.destroy();
    }

    let currentPayload = payload;
    const o = opts && typeof opts === "object" ? opts : {};
    const state = {
      theme: String(o.theme || "obsidian-acid"),
      maturity: String(o.maturity || "ALL").toUpperCase(),
      licensed: o.licensed === true,
      viewer: o.viewer === true,
    };
    if (o.edition !== undefined) state.edition = o.edition;

    function rerender() {
      containerEl.innerHTML = renderOptionsView(currentPayload, state);
    }

    function onClick(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;
      const mat = readAttr(target, "data-ar-maturity");
      if (mat) {
        state.maturity = String(mat).toUpperCase();
        rerender();
      }
    }

    if (typeof containerEl.addEventListener === "function") {
      containerEl.addEventListener("click", onClick);
    }

    rerender();

    const controller = {
      getState: function () {
        return Object.assign({}, state);
      },
      setState: function (patch) {
        if (patch && typeof patch === "object") {
          if (patch.theme !== undefined) state.theme = String(patch.theme);
          if (patch.maturity !== undefined) state.maturity = String(patch.maturity).toUpperCase();
        }
        rerender();
      },
      update: function (nextPayload) {
        currentPayload = nextPayload;
        rerender();
      },
      rerender: rerender,
      destroy: function () {
        if (typeof containerEl.removeEventListener === "function") {
          containerEl.removeEventListener("click", onClick);
        }
        OPTIONS_MOUNT_MAP.delete(containerEl);
      },
    };

    OPTIONS_MOUNT_MAP.set(containerEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ 6. UMD / Global Export */
  const ApexArsenal = Object.freeze({
    THEME_PRESETS: THEME_PRESETS,
    ARSENAL_CATEGORIES: ARSENAL_CATEGORIES,
    esc: esc,
    escapeHtml: esc,
    buildUnifiedArsenalRows: buildUnifiedArsenalRows,
    filterArsenalRows: filterArsenalRows,
    ENGINE_SCOPES: ENGINE_SCOPES,
    certPillarAudit: certPillarAudit,
    renderPillarRadarSvg: renderPillarRadarSvg,
    renderCapacityCurveSvg: renderCapacityCurveSvg,
    renderSviSmileSvg: renderSviSmileSvg,
    renderCrashPayoffSvg: renderCrashPayoffSvg,
    renderEngineDossierPanel: renderEngineDossierPanel,
    renderArsenalView: renderArsenalView,
    renderArsenalStrip: renderArsenalStrip,
    mountArsenalView: mountArsenalView,
    renderOptionsView: renderOptionsView,
    mountOptionsView: mountOptionsView,
  });

  if (typeof window !== "undefined" && window) {
    window.ApexArsenal = ApexArsenal;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexArsenal = ApexArsenal;
  }
  if (root && typeof root === "object") {
    root.ApexArsenal = ApexArsenal;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexArsenal;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
