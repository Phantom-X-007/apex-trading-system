/* APEX Live Predictions, Forward Performance & Multi-Stack Equity/Correlation Telemetry View
   (window.ApexPredictions).

   Strict security & architecture invariants:
     - 100% CSP 'self' compliant: ZERO external URLs, ZERO CDNs, ZERO fetch or network calls,
       ZERO inline script tags, ZERO inline DOM event handlers, ZERO eval or dynamic Function.
     - Full HTML entity escaping via esc() on every interpolated string + strict hex color checks.
     - WeakMap lifecycle cleanup on mountPredictionsView() so re-mounting never leaks listeners.
     - Responsive zero-horizontal-overflow layout from 390px mobile to 1280px+ desktop,
       >= 44px mobile touch targets, WCAG >= 4.5:1 text contrast on obsidian-acid theme.
     - Honest provenance badges distinguishing LIVE FORWARD ON-DISK vs PAPER_SHADOW_ONLY vs
       OFFLINE CAUSAL FORECAST with live_order_capable=false clearly indicated. */
(function (root) {
  "use strict";

  const HEX_COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;
  const MOUNT_REGISTRY = new WeakMap();

  const FILTER_CATEGORIES = Object.freeze([
    { id: "ALL", label: "All Forecasts" },
    { id: "LIVE_ON_DISK", label: "Live On-Disk" },
    { id: "PRIME_V3_TILTS", label: "Prime v3 Tilts" },
    { id: "OPTIONS_VOL", label: "Options & Vol" },
    { id: "RISK_REGIME", label: "Risk Regime" },
    { id: "ALPHA_SIGNALS", label: "Alpha Signals" },
  ]);

  const PROVENANCE_BADGES = Object.freeze({
    "LIVE FORWARD ON-DISK": Object.freeze({ tone: "ok", short: "LIVE ON-DISK" }),
    "PAPER SHADOW MODEL": Object.freeze({ tone: "info", short: "PAPER SHADOW" }),
    "PAPER_SHADOW_ONLY": Object.freeze({ tone: "info", short: "PAPER SHADOW" }),
    "OFFLINE CAUSAL FORECAST": Object.freeze({ tone: "warn", short: "OFFLINE CAUSAL" }),
  });

  const THEME_PRESETS = Object.freeze({
    "obsidian-acid": Object.freeze({
      id: "obsidian-acid",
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
      edge: "#353944",
      text: "#f3f0e8",
      text2: "#d6d0c4",
      soft: "#aea79a",
      muted: "#8f8a80",
      acid: "#ff9f1c",
      cyan: "#38bdf8",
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
      edge: "#32445c",
      text: "#edf2f7",
      text2: "#cbd5e1",
      soft: "#9fb0c4",
      muted: "#8496ab",
      acid: "#d4af37",
      cyan: "#38bdf8",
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
      edge: "#263c63",
      text: "#e6f1ff",
      text2: "#c2d7f0",
      soft: "#94b0d1",
      muted: "#7e98b8",
      acid: "#22d3ee",
      cyan: "#2dd4bf",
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

  /* ------------------------------------------------------------------ Pure Security & Formatting Helpers */
  function esc(val) {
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

  function safeHex(val, fallback) {
    if (typeof val === "string" && HEX_COLOR_RE.test(val.trim())) {
      return val.trim();
    }
    return fallback;
  }

  function hexToRgba(hex, alpha) {
    const clean = safeHex(hex, "#d6fb3e").slice(1);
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

  function toNum(val, fallback) {
    if (val === null || val === undefined || val === "" || typeof val === "boolean") {
      return fallback;
    }
    const n = Number(val);
    if (!Number.isFinite(n)) return fallback;
    return n === 0 ? 0 : n;
  }

  function clamp(val, lo, hi) {
    return val < lo ? lo : (val > hi ? hi : val);
  }

  function resolveTheme(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const key = typeof o.theme === "string" && Object.prototype.hasOwnProperty.call(THEME_PRESETS, o.theme)
      ? o.theme
      : "obsidian-acid";
    return THEME_PRESETS[key];
  }

  function fmtFixed(val, digits) {
    const n = toNum(val, NaN);
    if (!Number.isFinite(n)) return "--";
    return n.toFixed(digits === undefined ? 2 : digits);
  }

  function fmtPctFromDec(val, digits, signed) {
    const n = toNum(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const pct = n * 100.0;
    const d = digits === undefined ? 1 : digits;
    const prefix = signed && pct > 0 ? "+" : "";
    return prefix + pct.toFixed(d) + "%";
  }

  function fmtUsd(val) {
    const n = toNum(val, NaN);
    if (!Number.isFinite(n)) return "--";
    const sign = n < 0 ? "-" : "";
    return sign + "$" + Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtShortTs(ts) {
    if (!ts) return "--";
    const s = String(ts).trim();
    if (s.length >= 16 && (s[10] === "T" || s[10] === " ")) {
      return s.slice(0, 16).replace("T", " ") + " UTC";
    }
    return s.slice(0, 24);
  }

  function stackColor(stackId, idx, T) {
    const id = String(stackId || "").toLowerCase();
    if (id === "apex_prime_v3") return "#d6fb3e";
    if (id === "apex_all_weather_v2" || id === "apex_all_weather_superstack") return T.cyan;
    if (id === "stack_combo") return T.info;
    if (id === "stack_core") return T.warn;
    if (id === "hl_core") return T.muted;
    const palette = ["#d6fb3e", T.cyan, T.info, T.warn, T.halt, T.muted];
    return palette[idx % palette.length];
  }

  function directionStyle(direction, T) {
    const d = String(direction || "NEUTRAL").toUpperCase();
    if (d === "LONG") return { fg: T.up, bg: T.okBg, border: T.up, cls: "pill ok" };
    if (d === "SHORT") return { fg: T.down, bg: T.badBg, border: T.down, cls: "pill bad" };
    if (d === "HEDGE") return { fg: T.cyan, bg: T.infoBg, border: T.cyan, cls: "pill info" };
    if (d === "CAUTION") return { fg: T.warn, bg: T.warnBg, border: T.warn, cls: "pill warn" };
    return { fg: T.soft, bg: T.mutedBg, border: T.edge, cls: "pill" };
  }

  function provenancePillHtml(prov, T) {
    const p = String(prov || "OFFLINE CAUSAL FORECAST");
    const meta = PROVENANCE_BADGES[p] || { tone: "warn", short: p };
    const fg = meta.tone === "ok" ? T.up : (meta.tone === "info" ? T.info : T.warn);
    const bg = meta.tone === "ok" ? T.okBg : (meta.tone === "info" ? T.infoBg : T.warnBg);
    return (
      '<span class="pill ' + esc(meta.tone) + '" ' +
      'style="display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;' +
      'letter-spacing:0.03em;white-space:nowrap;color:' + fg + ';background:' + bg + ';border:1px solid ' + hexToRgba(fg, 0.35) + ';">' +
      esc(p) +
      "</span>"
    );
  }

  function statusTone(status, present, T) {
    const s = String(status || "").toUpperCase();
    if (!present || s === "NOT YET WRITTEN") {
      return { fg: T.muted, bg: T.mutedBg, border: T.line, cls: "pill" };
    }
    if (s === "HALTED" || s === "FAILED") {
      return { fg: T.down, bg: T.badBg, border: T.danger, cls: "pill bad" };
    }
    if (s === "WARN" || s === "IDLE" || s === "COLLECTING") {
      return { fg: T.warn, bg: T.warnBg, border: T.warn, cls: "pill warn" };
    }
    if (s === "ENABLED" || s === "RUNNING" || s === "CANDIDATE" || s === "ACTIVE") {
      return { fg: T.up, bg: T.okBg, border: T.up, cls: "pill ok" };
    }
    return { fg: T.info, bg: T.infoBg, border: T.info, cls: "pill info" };
  }

  /* ------------------------------------------------------------------ Pure Prediction Filtering */
  function filterPredictions(predictions, state) {
    const items = Array.isArray(predictions) ? predictions : [];
    const st = state && typeof state === "object" ? state : {};
    const cat = String(st.categoryFilter || "ALL").toUpperCase();
    const q = String(st.search || "").trim().toLowerCase();

    return items.filter(function (item) {
      if (!item || typeof item !== "object") return false;
      if (cat && cat !== "ALL") {
        if (String(item.category || "").toUpperCase() !== cat) return false;
      }
      if (q) {
        const hay = [
          item.engine,
          item.asset,
          item.direction,
          item.category,
          item.expected_edge,
          item.horizon,
          item.rationale,
          item.provenance,
        ]
          .map(function (x) { return String(x || ""); })
          .join(" ")
          .toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });
  }

  function normalizeState(payload, rawState) {
    const s = rawState && typeof rawState === "object" ? rawState : {};
    const stacks = payload && payload.stack_performance && Array.isArray(payload.stack_performance.stacks)
      ? payload.stack_performance.stacks
      : [];
    const hidden = {};
    if (s.hiddenStacks && typeof s.hiddenStacks === "object") {
      Object.keys(s.hiddenStacks).forEach(function (k) {
        if (s.hiddenStacks[k]) hidden[k] = true;
      });
    }
    const expanded = {};
    if (s.expandedEngines && typeof s.expandedEngines === "object") {
      Object.keys(s.expandedEngines).forEach(function (k) {
        if (s.expandedEngines[k]) expanded[k] = true;
      });
    }
    const visibleStacks = stacks.filter(function (stk) {
      return stk && stk.stack_id && !hidden[stk.stack_id];
    });
    const openDrawers = {};
    if (s.openDrawers && typeof s.openDrawers === "object") {
      Object.keys(s.openDrawers).forEach(function (k) {
        openDrawers[k] = s.openDrawers[k] === true;
      });
    }
    return {
      theme: String(s.theme || "obsidian-acid"),
      categoryFilter: String(s.categoryFilter || "ALL").toUpperCase(),
      search: String(s.search || ""),
      hiddenStacks: hidden,
      expandedEngines: expanded,
      visibleStacks: visibleStacks,
      edition: s.edition === undefined || s.edition === null ? "" : String(s.edition),
      viewer: s.viewer === true,
      openDrawers: openDrawers,
      nowMs: typeof s.nowMs === "number" ? s.nowMs : undefined,
    };
  }

  const MARATHON_TIER_LABELS = Object.freeze({
    prime_10v_lp: "LP Conservative (10% Vol)",
    prime_35v_prop: "Prop Core (35% Vol)",
    prime_50v_maxprop: "Max Prop (50% Vol)",
    prime_dynamic_ratchet: "Dynamic Ratchet (35–50% Vol)",
  });

  function humanMarathonTier(tierId) {
    const raw = String(tierId || "").trim();
    if (!raw) return "--";
    if (Object.prototype.hasOwnProperty.call(MARATHON_TIER_LABELS, raw)) {
      return MARATHON_TIER_LABELS[raw];
    }
    return raw
      .replace(/^prime_/i, "")
      .split(/[_\-]+/)
      .filter(Boolean)
      .map(function (w) {
        if (/^\d+v$/i.test(w)) return w.slice(0, -1) + "% Vol";
        return w.charAt(0).toUpperCase() + w.slice(1).toLowerCase();
      })
      .join(" ");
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

  /* ------------------------------------------------------------------ 3-Second Executive Edge Strip (Wave 40-C)
     Simulated fixtures and model-only forecasts are never counted as live edges and never raise a CRIT. */
  const MARKET_FEED_RE = /weather|polymarket|kalshi|outcome|prediction/i;

  function itemClass(item) {
    return fosClassify(item);
  }

  function isLiveEdge(item) {
    if (!item || typeof item !== "object") return false;
    if (String(item.provenance || "") !== "LIVE FORWARD ON-DISK") return false;
    const dir = String(item.direction || "").toUpperCase();
    if (dir !== "LONG" && dir !== "SHORT" && dir !== "HEDGE") return false;
    const c = itemClass(item);
    return !c.simulated && !c.stale;
  }

  function divergenceFlag(item) {
    if (!item || typeof item !== "object") return null;
    const keys = ["resolution_divergence", "divergence_risk", "resolution_risk"];
    for (let i = 0; i < keys.length; i++) {
      const v = item[keys[i]];
      if (v === true) return true;
      if (v === false) return false;
      if (typeof v === "string" && v.trim() !== "") {
        const u = v.trim().toUpperCase();
        return u === "HIGH" || u === "ELEVATED" || u === "YES" || u === "TRUE" || u === "WARN";
      }
    }
    return null;
  }

  function ageText(p, nowMs) {
    const direct = toNum(p.age_s, NaN);
    let sec = direct;
    if (!Number.isFinite(sec) && p.as_of_utc) {
      const t = Date.parse(String(p.as_of_utc));
      if (Number.isFinite(t)) sec = Math.max(0, (nowMs - t) / 1000);
    }
    if (!Number.isFinite(sec) || sec < 0) return "age not reported";
    if (sec < 90) return "updated " + Math.round(sec) + "s ago";
    if (sec < 5400) return "updated " + Math.round(sec / 60) + "m ago";
    if (sec < 172800) return "updated " + (sec / 3600).toFixed(1) + "h ago";
    return "updated " + Math.round(sec / 86400) + "d ago";
  }

  function renderPredictionsStrip(payload, st) {
    const p = payload && typeof payload === "object" ? payload : {};
    const sum = p.summary && typeof p.summary === "object" ? p.summary : {};
    const preds = Array.isArray(p.alpha_predictions) ? p.alpha_predictions : [];
    const engines = Array.isArray(p.live_forward_engines) ? p.live_forward_engines : [];
    const cls = fosClassify(Object.assign({}, sum, p));

    let liveEdges = 0;
    let modelOnly = 0;
    let simulatedItems = 0;
    let divergent = 0;
    let divergenceReported = false;
    for (let i = 0; i < preds.length; i++) {
      const it = preds[i];
      if (!it || typeof it !== "object") continue;
      if (isLiveEdge(it)) liveEdges += 1;
      else modelOnly += 1;
      if (itemClass(it).simulated) simulatedItems += 1;
      const dv = divergenceFlag(it);
      if (dv !== null) divergenceReported = true;
      if (dv === true) divergent += 1;
    }

    let feedTotal = 0;
    let feedPresent = 0;
    let feedStale = 0;
    let feedSimulated = 0;
    for (let j = 0; j < engines.length; j++) {
      const e = engines[j];
      if (!e || typeof e !== "object") continue;
      const dv = divergenceFlag(e);
      if (dv !== null) divergenceReported = true;
      if (dv === true) divergent += 1;
      const label = String(e.id || "") + " " + String(e.label || "");
      if (!MARKET_FEED_RE.test(label)) continue;
      feedTotal += 1;
      const ecl = itemClass(e);
      if (ecl.simulated) feedSimulated += 1;
      else if (ecl.stale) feedStale += 1;
      else if (e.present) feedPresent += 1;
    }

    const hasPayload = preds.length > 0 || engines.length > 0;
    const edgeSub = hasPayload
      ? modelOnly + " model-only forecast" + (modelOnly === 1 ? "" : "s") + " not counted" + (simulatedItems ? " · " + simulatedItems + " simulated" : "")
      : "No predictions in this snapshot yet";
    const feedValue = feedTotal > 0 ? feedPresent + " / " + feedTotal : "None";
    const feedSub = feedTotal > 0
      ? "Weather / Polymarket / Kalshi feeds" + (feedSimulated ? " · " + feedSimulated + " simulated" : "") + (feedStale ? " · " + feedStale + " stale" : "")
      : "Weather / Polymarket / Kalshi recorders not in this payload";
    /* Simulated and stale feeds are calm warnings (never CRIT) and never count as healthy live feeds. */
    const feedTone = feedTotal === 0 ? "muted" : feedPresent < feedTotal ? "warn" : "ok";
    const divValue = divergenceReported ? String(divergent) : "n/a";
    const divTone = !divergenceReported ? "muted" : divergent > 0 ? "warn" : "ok";
    const divSub = !divergenceReported
      ? "No resolution-divergence flags reported"
      : "Contracts whose resolution source may differ from the quoted market";
    const nowMs = typeof st.nowMs === "number" && Number.isFinite(st.nowMs) ? st.nowMs : Date.now();
    const fresh = ageText(p, nowMs);

    const hasData = preds.length > 0 || engines.length > 0 || Object.keys(sum).length > 0;
    const ageKnown = fresh !== "age not reported";
    const kpis =
      fosKpi(
        "Live actionable edges",
        String(liveEdges),
        edgeSub,
        cls.simulated ? "muted" : liveEdges > 0 ? "ok" : "muted",
        "live-edges"
      ) +
      fosKpi("Market feed health", feedValue, feedSub, feedTone, "feed-health") +
      fosKpi("Resolution-divergence risk", divValue, divSub, divTone, "divergence") +
      fosKpi(
        "Freshness",
        cls.stale ? "STALE" : cls.simulated ? "SAMPLE" : ageKnown ? "CURRENT" : "UNKNOWN",
        fresh,
        cls.stale ? "warn" : cls.simulated || !ageKnown ? "muted" : "ok",
        "freshness"
      );
    const pills = fosStatePill(cls, hasData) + fosPill("ADVISORY · ZERO ORDERS", "info");
    return fosStrip(
      "predictions",
      "Signal desk at a glance",
      pills,
      kpis,
      "Only live-forward, non-simulated, non-stale forecasts count as actionable. Model forecasts stay advisory."
    );
  }

  /* ------------------------------------------------------------------ 1. Executive KPI & Provenance Header */
  function renderHeaderAndKpis(payload, T) {
    const p = payload && typeof payload === "object" ? payload : {};
    const sum = p.summary && typeof p.summary === "object" ? p.summary : {};
    const sp = p.stack_performance && typeof p.stack_performance === "object" ? p.stack_performance : {};
    const cm = sp.correlation_matrix && typeof sp.correlation_matrix === "object" ? sp.correlation_matrix : {};

    const enginesList = Array.isArray(p.live_forward_engines) ? p.live_forward_engines : [];
    const feedsActive = Math.max(0, Math.round(toNum(sum.live_on_disk_feeds_active, 0)));
    const rawFeedsTotal = toNum(sum.live_on_disk_feeds_total, enginesList.length);
    const feedsTotal = Number.isFinite(rawFeedsTotal) ? Math.max(0, Math.round(rawFeedsTotal)) : 0;
    const feedsDisplay = feedsTotal > 0 ? (feedsActive + " / " + feedsTotal) : (feedsActive > 0 ? String(feedsActive) : "--");
    const totalPreds = Math.max(0, Math.round(toNum(sum.total_predictions_count, 0)));
    const livePreds = Math.max(0, Math.round(toNum(sum.live_predictions_count, 0)));
    const modelPreds = Math.max(0, Math.round(toNum(sum.model_predictions_count, totalPreds - livePreds)));
    const primeSharpe = toNum(sum.prime_v3_sharpe, NaN);
    const primeRet = toNum(sum.prime_v3_return, NaN);
    const primeDd = toNum(sum.prime_v3_max_dd, NaN);
    const primeEnb = toNum(sum.prime_v3_enb, NaN);
    const avgCorr = toNum(cm.avg_pairwise_corr, NaN);
    const regime = String(sum.current_regime || "UNKNOWN");
    const posture = String(sum.honest_posture || "LIVE FORWARD TELEMETRY + PAPER_SHADOW_ONLY MODELS");
    const asOf = fmtShortTs(p.as_of_utc);

    const kpiCards = [
      {
        label: "Live On-Disk Feeds",
        value: feedsDisplay,
        sub: feedsActive > 0 ? "Real PC state under state/" : "Awaiting local state writes",
        accent: feedsActive > 0 ? T.up : T.muted,
      },
      {
        label: "Active Predictions",
        value: String(totalPreds),
        sub: livePreds + " live on-disk · " + modelPreds + " causal models",
        accent: T.acid,
      },
      {
        label: "Prime v3 Net Sharpe",
        value: Number.isFinite(primeSharpe) ? primeSharpe.toFixed(2) : "--",
        sub: "PAPER_SHADOW_ONLY · 12 sleeves",
        accent: "#d6fb3e",
      },
      {
        label: "Prime v3 Return / DD",
        value: fmtPctFromDec(primeRet, 1, true),
        sub: "Max DD " + (Number.isFinite(primeDd) ? (primeDd * 100.0).toFixed(2) + "%" : "--"),
        accent: Number.isFinite(primeRet) && primeRet >= 0 ? T.up : T.down,
      },
      {
        label: "Effective Bets (ENB)",
        value: Number.isFinite(primeEnb) ? primeEnb.toFixed(2) : "--",
        sub: "Avg pairwise corr " + (Number.isFinite(avgCorr) ? avgCorr.toFixed(3) : "--"),
        accent: T.cyan,
      },
      {
        label: "Causal Regime Posture",
        value: regime.replace(/_/g, " "),
        sub: "Advisory only · No auto-orders",
        accent: regime.indexOf("STRESS") !== -1 || regime.indexOf("CONTAGION") !== -1 ? T.warn : T.info,
      },
    ];

    const kpiHtml = kpiCards.map(function (k) {
      return (
        '<article class="card kpi" ' +
        'style="padding:14px 16px;border-radius:12px;background:var(--raise,' + T.raise + ');' +
        'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:5px;min-width:0;">' +
          '<div style="font-size:11px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
            esc(k.label) +
          "</div>" +
          '<div class="num" style="font-size:21px;font-weight:700;line-height:1.15;color:' + safeHex(k.accent, T.text) + ';overflow-wrap:anywhere;">' +
            esc(k.value) +
          "</div>" +
          '<div style="font-size:12px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
            esc(k.sub) +
          "</div>" +
        "</article>"
      );
    }).join("");

    return (
      '<section data-pr="kpi-header" aria-label="Predictions Executive Summary" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');' +
      'border:1px solid var(--edge,' + T.edge + ');display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;">' +
        '<header style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:12px;">' +
          '<div style="display:flex;flex-direction:column;gap:4px;min-width:0;flex:1 1 260px;">' +
            '<div style="font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:var(--acid,' + T.acid + ');">' +
              "APEX FORWARD TELEMETRY &amp; MULTI-STACK ALPHA INTELLIGENCE" +
            "</div>" +
            '<h2 style="margin:0;font-size:20px;font-weight:700;color:var(--text,' + T.text + ');">' +
              "Live Predictions, Forward Performance &amp; Sleeve Correlation" +
            "</h2>" +
            '<div style="font-size:12.5px;color:var(--soft,' + T.soft + ');">' +
              esc(posture) + " · As of " + esc(asOf) +
            "</div>" +
          "</div>" +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
            provenancePillHtml("LIVE FORWARD ON-DISK", T) +
            provenancePillHtml("PAPER_SHADOW_ONLY", T) +
            provenancePillHtml("OFFLINE CAUSAL FORECAST", T) +
          "</div>" +
        "</header>" +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:10px;width:100%;">' +
          kpiHtml +
        "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 2. Inline SVG Equity & Underwater Charts */
  function renderEquityChartSvg(stacks, visibleMap, T) {
    const W = 680;
    const H = 260;
    const padL = 56;
    const padR = 22;
    const padT = 22;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const allStacks = Array.isArray(stacks) ? stacks : [];
    const active = allStacks.filter(function (s) {
      return s && s.stack_id && !visibleMap[s.stack_id] && Array.isArray(s.equity_curve) && s.equity_curve.length > 0;
    });

    if (active.length === 0) {
      return (
        '<svg data-pr-svg="equity" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Multi-Stack Normalized Equity Curve" ' +
        'style="width:100%;max-width:100%;height:auto;display:block;background:' + T.bg + ';border-radius:10px;border:1px solid ' + T.line + ';">' +
          '<text x="' + (W / 2) + '" y="' + (H / 2) + '" text-anchor="middle" fill="' + T.muted + '" font-size="13" font-family="sans-serif">' +
            "Toggle one or more stacks above to display normalized NAV curves." +
          "</text>" +
        "</svg>"
      );
    }

    let minNav = 100.0;
    let maxNav = 100.0;
    let maxIdx = 1;
    let xLabels = [];

    active.forEach(function (s) {
      s.equity_curve.forEach(function (pt, idx) {
        const nav = toNum(pt.nav, 100.0);
        if (nav < minNav) minNav = nav;
        if (nav > maxNav) maxNav = nav;
        const xi = toNum(pt.i, idx);
        if (xi > maxIdx) maxIdx = xi;
      });
      if (s.equity_curve.length > xLabels.length) {
        xLabels = s.equity_curve;
      }
    });

    const span = Math.max(2.0, maxNav - minNav);
    const yMin = Math.floor((minNav - span * 0.12) * 10) / 10;
    const yMax = Math.ceil((maxNav + span * 0.12) * 10) / 10;
    const yRange = Math.max(1e-6, yMax - yMin);

    function xOf(val) {
      return padL + (clamp(val / Math.max(1, maxIdx), 0, 1) * plotW);
    }
    function yOf(nav) {
      return padT + ((yMax - nav) / yRange) * plotH;
    }

    /* Horizontal grid & Y labels */
    let gridHtml = "";
    const yTicks = 4;
    for (let k = 0; k <= yTicks; k++) {
      const frac = k / yTicks;
      const yVal = yMax - frac * yRange;
      const yy = padT + frac * plotH;
      gridHtml +=
        '<line x1="' + padL + '" y1="' + yy.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + yy.toFixed(1) + '" ' +
        'stroke="' + T.line + '" stroke-width="1" stroke-dasharray="3 3"/>' +
        '<text x="' + (padL - 8) + '" y="' + (yy + 4).toFixed(1) + '" text-anchor="end" fill="' + T.muted + '" ' +
        'font-size="10.5" font-family="monospace">' + yVal.toFixed(1) + "</text>";
    }

    /* NAV 100.0 baseline */
    if (100.0 >= yMin && 100.0 <= yMax) {
      const y100 = yOf(100.0);
      gridHtml +=
        '<line x1="' + padL + '" y1="' + y100.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + y100.toFixed(1) + '" ' +
        'stroke="' + T.edge + '" stroke-width="1.2"/>';
    }

    /* X-axis date ticks (start, mid, end) */
    let xAxisHtml = "";
    if (xLabels.length > 0) {
      const pick = [0, Math.floor((xLabels.length - 1) / 2), xLabels.length - 1];
      const seen = {};
      pick.forEach(function (pi) {
        if (seen[pi]) return;
        seen[pi] = true;
        const pt = xLabels[pi];
        const xx = xOf(toNum(pt.i, pi));
        const anchor = pi === 0 ? "start" : (pi === xLabels.length - 1 ? "end" : "middle");
        xAxisHtml +=
          '<text x="' + xx.toFixed(1) + '" y="' + (H - 10) + '" text-anchor="' + anchor + '" fill="' + T.muted + '" ' +
          'font-size="10" font-family="monospace">' + esc(pt.label || ("T" + pi)) + "</text>";
      });
    }

    /* Draw non-Prime stacks first, then APEX Prime v3 on top so acid green shines cleanly */
    const ordered = active.slice().sort(function (a, b) {
      const pa = a.stack_id === "apex_prime_v3" ? 1 : 0;
      const pb = b.stack_id === "apex_prime_v3" ? 1 : 0;
      return pa - pb;
    });

    let seriesHtml = "";
    ordered.forEach(function (s) {
      const origIdx = allStacks.indexOf(s);
      const isPrime = s.stack_id === "apex_prime_v3";
      const col = safeHex(stackColor(s.stack_id, origIdx < 0 ? 0 : origIdx, T), T.acid);
      const pts = s.equity_curve.map(function (pt, idx) {
        const px = xOf(toNum(pt.i, idx));
        const py = yOf(toNum(pt.nav, 100.0));
        return px.toFixed(1) + "," + py.toFixed(1);
      });
      if (isPrime && pts.length >= 2) {
        const firstX = xOf(toNum(s.equity_curve[0].i, 0)).toFixed(1);
        const lastX = xOf(toNum(s.equity_curve[s.equity_curve.length - 1].i, s.equity_curve.length - 1)).toFixed(1);
        const baseY = (padT + plotH).toFixed(1);
        seriesHtml +=
          '<polygon points="' + firstX + "," + baseY + " " + pts.join(" ") + " " + lastX + "," + baseY + '" ' +
          'fill="' + hexToRgba("#d6fb3e", 0.09) + '"/>';
      }
      seriesHtml +=
        '<polyline fill="none" stroke="' + col + '" stroke-width="' + (isPrime ? "2.6" : "1.7") + '" ' +
        'stroke-linejoin="round" stroke-linecap="round" opacity="' + (isPrime ? "1" : "0.86") + '" ' +
        'data-pr-series="' + esc(s.stack_id) + '" points="' + pts.join(" ") + '">' +
          "<title>" + esc(s.display_name || s.stack_id) + " · End NAV " + fmtFixed(s.equity_curve[s.equity_curve.length - 1].nav, 2) + "</title>" +
        "</polyline>";

      const lastPt = s.equity_curve[s.equity_curve.length - 1];
      const lx = xOf(toNum(lastPt.i, s.equity_curve.length - 1));
      const ly = yOf(toNum(lastPt.nav, 100.0));
      seriesHtml +=
        '<circle cx="' + lx.toFixed(1) + '" cy="' + ly.toFixed(1) + '" r="' + (isPrime ? "3.8" : "2.6") + '" fill="' + col + '"/>';
    });

    return (
      '<svg data-pr-svg="equity" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Multi-Stack Normalized Equity Curve" ' +
      'style="width:100%;max-width:100%;height:auto;display:block;background:' + T.bg + ';border-radius:10px;border:1px solid ' + T.line + ';">' +
        gridHtml +
        seriesHtml +
        xAxisHtml +
        '<text x="' + padL + '" y="14" fill="' + T.soft + '" font-size="10.5" font-weight="700" font-family="sans-serif">' +
          "NORMALIZED NAV (START = 100.0 · NET OF FRICTION)" +
        "</text>" +
      "</svg>"
    );
  }

  function renderDrawdownChartSvg(stacks, visibleMap, T) {
    const W = 680;
    const H = 200;
    const padL = 56;
    const padR = 22;
    const padT = 22;
    const padB = 32;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const allStacks = Array.isArray(stacks) ? stacks : [];
    const active = allStacks.filter(function (s) {
      return s && s.stack_id && !visibleMap[s.stack_id] && Array.isArray(s.equity_curve) && s.equity_curve.length > 0;
    });

    if (active.length === 0) {
      return (
        '<svg data-pr-svg="drawdown" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Underwater Drawdown Chart" ' +
        'style="width:100%;max-width:100%;height:auto;display:block;background:' + T.bg + ';border-radius:10px;border:1px solid ' + T.line + ';">' +
          '<text x="' + (W / 2) + '" y="' + (H / 2) + '" text-anchor="middle" fill="' + T.muted + '" font-size="13" font-family="sans-serif">' +
            "Toggle one or more stacks above to display underwater drawdowns." +
          "</text>" +
        "</svg>"
      );
    }

    let minDd = -1.0;
    let maxIdx = 1;
    let xLabels = [];
    active.forEach(function (s) {
      s.equity_curve.forEach(function (pt, idx) {
        const dd = -Math.abs(toNum(pt.dd_pct, 0.0));
        if (dd < minDd) minDd = dd;
        const xi = toNum(pt.i, idx);
        if (xi > maxIdx) maxIdx = xi;
      });
      if (s.equity_curve.length > xLabels.length) {
        xLabels = s.equity_curve;
      }
    });

    const yMin = Math.floor(minDd * 1.15 * 10) / 10;
    const yRange = Math.max(0.5, 0.0 - yMin);

    function xOf(val) {
      return padL + (clamp(val / Math.max(1, maxIdx), 0, 1) * plotW);
    }
    function yOf(dd) {
      return padT + ((0.0 - dd) / yRange) * plotH;
    }

    let gridHtml = "";
    const yTicks = 3;
    for (let k = 0; k <= yTicks; k++) {
      const frac = k / yTicks;
      const yVal = 0.0 - frac * yRange;
      const yy = padT + frac * plotH;
      gridHtml +=
        '<line x1="' + padL + '" y1="' + yy.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + yy.toFixed(1) + '" ' +
        'stroke="' + (k === 0 ? T.edge : T.line) + '" stroke-width="' + (k === 0 ? "1.2" : "1") + '"' +
        (k === 0 ? "" : ' stroke-dasharray="3 3"') + "/>" +
        '<text x="' + (padL - 8) + '" y="' + (yy + 4).toFixed(1) + '" text-anchor="end" fill="' + T.muted + '" ' +
        'font-size="10.5" font-family="monospace">' + yVal.toFixed(1) + "%</text>";
    }

    let xAxisHtml = "";
    if (xLabels.length > 0) {
      const pick = [0, Math.floor((xLabels.length - 1) / 2), xLabels.length - 1];
      const seen = {};
      pick.forEach(function (pi) {
        if (seen[pi]) return;
        seen[pi] = true;
        const pt = xLabels[pi];
        const xx = xOf(toNum(pt.i, pi));
        const anchor = pi === 0 ? "start" : (pi === xLabels.length - 1 ? "end" : "middle");
        xAxisHtml +=
          '<text x="' + xx.toFixed(1) + '" y="' + (H - 10) + '" text-anchor="' + anchor + '" fill="' + T.muted + '" ' +
          'font-size="10" font-family="monospace">' + esc(pt.label || ("T" + pi)) + "</text>";
      });
    }

    const ordered = active.slice().sort(function (a, b) {
      const pa = a.stack_id === "apex_prime_v3" ? 1 : 0;
      const pb = b.stack_id === "apex_prime_v3" ? 1 : 0;
      return pa - pb;
    });

    let seriesHtml = "";
    ordered.forEach(function (s) {
      const origIdx = allStacks.indexOf(s);
      const isPrime = s.stack_id === "apex_prime_v3";
      const col = safeHex(stackColor(s.stack_id, origIdx < 0 ? 0 : origIdx, T), T.down);
      const pts = s.equity_curve.map(function (pt, idx) {
        const px = xOf(toNum(pt.i, idx));
        const dd = -Math.abs(toNum(pt.dd_pct, 0.0));
        const py = yOf(dd);
        return px.toFixed(1) + "," + py.toFixed(1);
      });
      if (isPrime && pts.length >= 2) {
        const firstX = xOf(toNum(s.equity_curve[0].i, 0)).toFixed(1);
        const lastX = xOf(toNum(s.equity_curve[s.equity_curve.length - 1].i, s.equity_curve.length - 1)).toFixed(1);
        const topY = padT.toFixed(1);
        seriesHtml +=
          '<polygon points="' + firstX + "," + topY + " " + pts.join(" ") + " " + lastX + "," + topY + '" ' +
          'fill="' + hexToRgba(T.down, 0.14) + '"/>';
      }
      seriesHtml +=
        '<polyline fill="none" stroke="' + col + '" stroke-width="' + (isPrime ? "2.4" : "1.5") + '" ' +
        'stroke-linejoin="round" stroke-linecap="round" opacity="' + (isPrime ? "1" : "0.82") + '" ' +
        'data-pr-dd-series="' + esc(s.stack_id) + '" points="' + pts.join(" ") + '">' +
          "<title>" + esc(s.display_name || s.stack_id) + " · Max DD " + fmtPctFromDec(s.max_drawdown, 2, false) + "</title>" +
        "</polyline>";
    });

    return (
      '<svg data-pr-svg="drawdown" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Underwater Drawdown Chart" ' +
      'style="width:100%;max-width:100%;height:auto;display:block;background:' + T.bg + ';border-radius:10px;border:1px solid ' + T.line + ';">' +
        gridHtml +
        seriesHtml +
        xAxisHtml +
        '<text x="' + padL + '" y="14" fill="' + T.soft + '" font-size="10.5" font-weight="700" font-family="sans-serif">' +
          "UNDERWATER DRAWDOWN (% FROM PEAK)" +
        "</text>" +
      "</svg>"
    );
  }

  function renderStackPerformanceSection(payload, st, T) {
    const sp = payload && payload.stack_performance && typeof payload.stack_performance === "object"
      ? payload.stack_performance
      : {};
    const stacks = Array.isArray(sp.stacks) ? sp.stacks : [];
    const prSnap = sp.paper_runner_snapshot && typeof sp.paper_runner_snapshot === "object"
      ? sp.paper_runner_snapshot
      : null;

    const chipsHtml = stacks.map(function (s, idx) {
      const sid = String(s.stack_id || ("stack_" + idx));
      const isOn = !st.hiddenStacks[sid];
      const col = safeHex(stackColor(sid, idx, T), T.acid);
      return (
        '<button type="button" data-pr-stack="' + esc(sid) + '" aria-pressed="' + (isOn ? "true" : "false") + '" ' +
        'style="display:inline-flex;align-items:center;gap:8px;min-height:44px;padding:8px 14px;border-radius:999px;cursor:pointer;' +
        'font-size:12.5px;font-weight:700;border:1px solid ' + (isOn ? col : T.edge) + ';' +
        'background:' + (isOn ? hexToRgba(col, 0.14) : T.raise) + ';color:' + (isOn ? T.text : T.muted) + ';">' +
          '<span aria-hidden="true" style="width:9px;height:9px;border-radius:50%;background:' + col + ';opacity:' + (isOn ? "1" : "0.35") + ';"></span>' +
          "<span>" + esc(s.display_name || sid) + "</span>" +
        "</button>"
      );
    }).join("");

    const rowsHtml = stacks.map(function (s, idx) {
      const sid = String(s.stack_id || "");
      const isPrime = sid === "apex_prime_v3";
      const col = safeHex(stackColor(sid, idx, T), T.acid);
      const isOn = !st.hiddenStacks[sid];
      return (
        '<tr style="opacity:' + (isOn ? "1" : "0.48") + ';border-bottom:1px solid var(--line,' + T.line + ');">' +
          '<td style="padding:10px 10px;font-weight:' + (isPrime ? "700" : "600") + ';color:' + (isPrime ? "#d6fb3e" : T.text) + ';white-space:nowrap;">' +
            '<span aria-hidden="true" style="display:inline-block;width:8px;height:8px;border-radius:50%;background:' + col + ';margin-right:7px;"></span>' +
            esc(s.display_name || sid) +
          "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtFixed(s.net_sharpe, 2) + "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);color:' + (toNum(s.annualized_return, 0) >= 0 ? T.up : T.down) + ';">' + fmtPctFromDec(s.annualized_return, 1, true) + "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);color:' + T.down + ';">-' + fmtPctFromDec(Math.abs(toNum(s.max_drawdown, 0)), 2, false) + "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtFixed(s.calmar, 2) + "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtFixed(s.dsr, 3) + "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);color:' + T.cyan + ';">' + fmtFixed(s.enb, 2) + "</td>" +
          '<td class="n num" style="padding:10px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtPctFromDec(s.win_rate, 1, false) + "</td>" +
          '<td style="padding:10px 8px;">' + provenancePillHtml(s.provenance || "PAPER_SHADOW_ONLY", T) + "</td>" +
        "</tr>"
      );
    }).join("");

    const paperRibbonHtml = prSnap && prSnap.available
      ? (
        '<div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;' +
        'padding:10px 12px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');font-size:12px;">' +
          '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">' +
            '<span style="font-weight:700;color:var(--info,' + T.info + ');">Multi-Sleeve Paper Shadow Runner</span>' +
            '<span style="color:var(--soft,' + T.soft + ');">Status: ' + esc(prSnap.status || "READY") + "</span>" +
            '<span class="mono" style="color:var(--text2,' + T.text2 + ');">Eq ' + esc(fmtUsd(prSnap.equity_usd)) + " · Ticks " + esc(String(prSnap.tick_count || 0)) + " · Sleeves " + esc(String(prSnap.sleeve_count || 15)) + "</span>" +
          "</div>" +
          '<span style="color:var(--muted,' + T.muted + ');font-family:var(--mono,monospace);">' +
            "PAPER_SHADOW_ONLY · live_orders_sent=0 · Sentinel " + esc(prSnap.sentinel_level || "NOMINAL") +
          "</span>" +
        "</div>"
      )
      : "";

    const pmSnap = (sp.paper_marathon && typeof sp.paper_marathon === "object")
      ? sp.paper_marathon
      : ((payload && payload.paper_marathon && typeof payload.paper_marathon === "object") ? payload.paper_marathon : null);

    let marathonHtml = "";
    if (pmSnap) {
      const pmPresent = pmSnap.present === true;
      const pmTiers = Array.isArray(pmSnap.tiers) ? pmSnap.tiers : [];
      const pmRows = pmTiers.map(function (t) {
        if (!t || typeof t !== "object") return "";
        const isRatchet = String(t.tier_id || "") === "prime_dynamic_ratchet";
        const retP = toNum(t.total_return_pct, NaN);
        const cagrP = toNum(t.cagr_pct, NaN);
        const ddP = toNum(t.max_drawdown_pct, NaN);
        return (
          '<tr data-pr-marathon-tier="' + esc(t.tier_id || "") + '" style="border-bottom:1px solid var(--line,' + T.line + ');background:' + (isRatchet ? T.okBg : "transparent") + ';">' +
            '<td style="padding:8px 10px;font-weight:' + (isRatchet ? "750" : "600") + ';color:' + (isRatchet ? "#d6fb3e" : T.text) + ';white-space:nowrap;">' +
              esc(humanMarathonTier(t.tier_id)) +
              (t.tier_id ? ' <code class="mono pro-only" style="font-size:10px;color:var(--muted,' + T.muted + ');margin-left:5px;">' + esc(t.tier_id) + "</code>" : "") +
            "</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);font-weight:700;">' + esc(fmtUsd(t.current_nav_usd)) + "</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);color:' + (retP >= 0 ? T.up : T.down) + ';">' + (Number.isFinite(retP) ? ((retP > 0 ? "+" : "") + retP.toFixed(2) + "%") : "--") + "</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);color:' + (cagrP >= 0 ? T.up : T.down) + ';">' + (Number.isFinite(cagrP) ? ((cagrP > 0 ? "+" : "") + cagrP.toFixed(1) + "%") : "--") + "</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtFixed(t.sharpe, 2) + "</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);color:' + T.down + ';">' + (Number.isFinite(ddP) ? (ddP.toFixed(2) + "%") : "--") + "</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtFixed(t.realized_vol_ann_pct, 1) + "%</td>" +
            '<td class="n num" style="padding:8px 8px;text-align:right;font-family:var(--mono,monospace);">' + fmtFixed(t.current_gross_leverage, 2) + "x</td>" +
            '<td class="mono" style="padding:8px 8px;font-size:11px;color:' + T.soft + ';white-space:nowrap;">' + esc(t.active_regime || "--") + "</td>" +
          "</tr>"
        );
      }).join("");

      marathonHtml =
        '<div data-pr="paper-marathon" data-pr-marathon-present="' + (pmPresent ? "true" : "false") + '" ' +
        'style="display:flex;flex-direction:column;gap:10px;padding:12px 14px;border-radius:12px;' +
        'background:var(--raise,' + T.raise + ');border:1px solid var(--edge,' + T.edge + ');min-width:0;max-width:100%;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<div style="display:flex;flex-direction:column;gap:2px;min-width:0;">' +
              '<div style="font-size:13px;font-weight:750;color:var(--text,' + T.text + ');">' +
                "Live Real-Data $200k 4-Tier Multi-Vol Paper Marathon (Wave 13)" +
              "</div>" +
              '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');overflow-wrap:anywhere;">' +
                (pmPresent
                  ? ("Last Bar " + esc(pmSnap.last_bar_date || "--") + " · Ticks " + esc(String(pmSnap.tick_count || 0)) +
                     " · Coins " + esc(String(pmSnap.universe_coins_count || 0)) +
                     " · Chain " + (pmSnap.chain_valid ? "VALID" : "CHECK") +
                     (pmSnap.chain_head_short ? (" (" + esc(pmSnap.chain_head_short) + "...)") : "") +
                     " · live_orders_sent=0")
                  : ("Path " + esc(pmSnap.state_path || "state/paper/live_marathon/marathon_summary.json") + " · NOT YET WRITTEN on this host (never fabricated)")) +
              "</div>" +
            "</div>" +
            '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
              provenancePillHtml(pmPresent ? "LIVE FORWARD ON-DISK" : "PAPER_SHADOW_ONLY", T) +
              '<span class="pill" style="padding:3px 9px;border-radius:999px;font-size:10.5px;font-weight:700;color:' +
              (pmPresent ? T.up : T.muted) + ';background:' + (pmPresent ? T.okBg : T.mutedBg) + ';white-space:nowrap;">' +
                esc(pmSnap.status || (pmPresent ? "ACTIVE" : "NOT YET WRITTEN")) +
              "</span>" +
            "</div>" +
          "</div>" +
          (pmPresent && pmTiers.length
            ? '<div class="tw" style="overflow-x:auto;max-width:100%;border:1px solid var(--line,' + T.line + ');border-radius:10px;">' +
                '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
                  '<thead><tr style="background:var(--bg,' + T.bg + ');border-bottom:1px solid var(--edge,' + T.edge + ');">' +
                    '<th style="text-align:left;padding:8px 10px;color:var(--muted,' + T.muted + ');">Tier ($200k)</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">NAV ($)</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">Ret %</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">CAGR %</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">Sharpe</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">Max DD</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">Real. Vol</th>' +
                    '<th style="text-align:right;padding:8px 8px;color:var(--muted,' + T.muted + ');">Gross</th>' +
                    '<th style="text-align:left;padding:8px 8px;color:var(--muted,' + T.muted + ');">Regime</th>' +
                  "</tr></thead>" +
                  "<tbody>" + pmRows + "</tbody>" +
                "</table>" +
              "</div>"
            : '<div style="padding:9px 11px;border-radius:8px;border:1px dashed var(--edge,' + T.edge + ');font-size:12px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
                "No real-data paper marathon summary written on disk yet. Run <code class=\"mono\">python -m apex.fund.live_paper_marathon_runner --backfill-days 90</code> to initialize the SHA-256 hash-chained $200k 4-tier paper ledger." +
              "</div>") +
        "</div>";
    }

    const grandSnap = (sp.grand_main_stack && typeof sp.grand_main_stack === "object")
      ? sp.grand_main_stack
      : ((payload && payload.grand_main_stack && typeof payload.grand_main_stack === "object") ? payload.grand_main_stack : null);
    let grandHtml = "";
    if (grandSnap) {
      const gStatus = String(grandSnap.status || "NOT YET WRITTEN");
      const gMismatch = gStatus === "SAFETY_CONTRACT_MISMATCH";
      const gPresent = grandSnap.present === true && gStatus === "ACTIVE";
      const gIsRealPc = grandSnap.real_historical_market_data === true;
      const gFm = grandSnap.flagship_metrics && typeof grandSnap.flagship_metrics === "object" ? grandSnap.flagship_metrics : {};
      const gFa = grandSnap.flagship_accounting && typeof grandSnap.flagship_accounting === "object" ? grandSnap.flagship_accounting : {};
      const gFt = grandSnap.flagship_telemetry && typeof grandSnap.flagship_telemetry === "object" ? grandSnap.flagship_telemetry : {};
      const gDr = grandSnap.date_range && typeof grandSnap.date_range === "object" ? grandSnap.date_range : {};
      const gAb = grandSnap.three_way_stacking_ab_proof && typeof grandSnap.three_way_stacking_ab_proof === "object" ? grandSnap.three_way_stacking_ab_proof : {};
      const gSv = grandSnap.statistical_validation && typeof grandSnap.statistical_validation === "object" ? grandSnap.statistical_validation : {};
      const gWf = gSv.purged_walk_forward_oos && typeof gSv.purged_walk_forward_oos === "object" ? gSv.purged_walk_forward_oos : {};
      const gPbo = gSv.cscv_pbo && typeof gSv.cscv_pbo === "object" ? gSv.cscv_pbo : {};
      const gLa = gSv.lookahead_invariance && typeof gSv.lookahead_invariance === "object" ? gSv.lookahead_invariance : {};
      const gPut = grandSnap.svi_put_discipline && typeof grandSnap.svi_put_discipline === "object" ? grandSnap.svi_put_discipline : {};
      const gW20 = grandSnap.wave20_profit_uncapping_ablation && typeof grandSnap.wave20_profit_uncapping_ablation === "object" ? grandSnap.wave20_profit_uncapping_ablation : null;
      const gHyg = grandSnap.sleeve_hygiene_summary && typeof grandSnap.sleeve_hygiene_summary === "object" ? grandSnap.sleeve_hygiene_summary : null;
      const gHl = grandSnap.hyperliquid_only_flagship && typeof grandSnap.hyperliquid_only_flagship === "object" ? grandSnap.hyperliquid_only_flagship : null;
      const gOmni = grandSnap.full_system_omnibus_model && typeof grandSnap.full_system_omnibus_model === "object" ? grandSnap.full_system_omnibus_model : null;
      const gOmniFlag = gOmni && gOmni.flagship_separate_margin && typeof gOmni.flagship_separate_margin === "object" ? gOmni.flagship_separate_margin : null;
      const gW20Card = gW20 && gW20.wave20_uncapped_flagship && gW20.wave19_legacy_constrained
        ? (
          '<div style="padding:8px 10px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid ' + T.cyan + ';min-width:0;">' +
            '<div style="font-size:10px;text-transform:uppercase;color:' + T.cyan + ';font-weight:700;">Wave 20 Uncapping Lift (vs W19)</div>' +
            '<div class="mono" style="font-size:13px;font-weight:750;color:' + (toNum(gW20.cagr_delta_pct_pts, 0) >= 0 ? T.up : T.down) + ';">' + (toNum(gW20.cagr_delta_pct_pts, 0) > 0 ? "+" : "") + fmtFixed(gW20.cagr_delta_pct_pts, 2) + " pp CAGR · " + (toNum(gW20.sharpe_delta, 0) > 0 ? "+" : "") + fmtFixed(gW20.sharpe_delta, 2) + " SR</div>" +
            '<div class="mono" style="font-size:10px;color:var(--soft,' + T.soft + ');">NAV ' + (toNum(gW20.ending_nav_delta_usd, 0) >= 0 ? "+" : "") + esc(fmtUsd(gW20.ending_nav_delta_usd)) + " · ENB " + (toNum(gW20.enb_delta, 0) >= 0 ? "+" : "") + fmtFixed(gW20.enb_delta, 2) + "</div>" +
          "</div>"
        )
        : "";
      const gHlCard = gHl && gHl.metrics
        ? (
          '<div style="padding:8px 10px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid ' + T.info + ';min-width:0;">' +
            '<div style="font-size:10px;text-transform:uppercase;color:' + T.info + ';font-weight:700;">Pure Hyperliquid-Only (Zero Binance)</div>' +
            '<div class="mono" style="font-size:13px;font-weight:750;color:' + (toNum(gHl.metrics.cagr, 0) >= 0 ? T.up : T.down) + ';">' + fmtPctFromDec(gHl.metrics.cagr, 2, true) + " CAGR · SR " + fmtFixed(gHl.metrics.sharpe, 2) + "</div>" +
            '<div class="mono" style="font-size:10px;color:var(--soft,' + T.soft + ');">DD -' + fmtPctFromDec(gHl.metrics.max_drawdown, 2, false) + " · " + esc(String(gHl.eligible_sleeves || 0)) + " native HL slv</div>" +
          "</div>"
        )
        : "";
      const gOmniCard = gOmniFlag
        ? (
          '<div style="padding:8px 10px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid ' + T.warn + ';min-width:0;">' +
            '<div style="font-size:10px;text-transform:uppercase;color:' + T.warn + ';font-weight:700;">Full-System Omnibus (Offline Infra Model)</div>' +
            '<div class="mono" style="font-size:13px;font-weight:750;color:' + (toNum(gOmniFlag.cagr_pct, 0) >= 0 ? T.up : T.down) + ';">' + (toNum(gOmniFlag.cagr_pct, 0) > 0 ? "+" : "") + fmtFixed(gOmniFlag.cagr_pct, 2) + "% CAGR · SR " + fmtFixed(gOmniFlag.sharpe, 2) + "</div>" +
            '<div class="mono" style="font-size:10px;color:var(--soft,' + T.soft + ');">DD -' + fmtFixed(gOmniFlag.max_drawdown_pct, 2) + "% · ENB " + fmtFixed(gOmniFlag.avg_enb, 2) + " · " + esc(String(gOmni.total_sleeves || 0)) + " slv (+" + esc(String(gOmni.external_infra_sleeves_count || 0)) + " ext)</div>" +
          "</div>"
        )
        : "";
      const gIsW20 = String(grandSnap.engine_version || "").indexOf("20.") === 0 || !!(gW20 && gW20.wave20_uncapped_flagship);
      const gHygieneLine = gHyg && toNum(gHyg.total_sleeves, 0) > 0
        ? ('<div class="mono" style="font-size:11px;color:var(--soft,' + T.soft + ');">Sleeve Hygiene: <b style="color:' + T.up + ';">' + esc(String(gHyg.active_diamonds || 0)) + ' Active Diamonds</b> · ' +
           esc(String(gHyg.active_diversifiers || 0)) + " Diversifiers · " +
           esc(String(gHyg.causally_standby_marginal || 0)) + " Standby · " +
           '<span style="color:' + T.warn + ';">' + esc(String(gHyg.causally_quarantined_bleeders || 0)) + " Causally Quarantined Bleeders</span> (0% weight, $0 P&amp;L)</div>")
        : "";
      const gAbCards = ["live_core_and_w2_3_only", "wave17_omni_only", "grand_all_waves_combined"].map(function (ck) {
        const row = gAb[ck];
        if (!row || row.available === false) return "";
        const isMain = ck === "grand_all_waves_combined";
        const waveLbl = gIsW20 ? "Wave 20" : "Wave 19";
        const lbl = isMain ? (gIsRealPc ? (waveLbl + " Grand Real-PC") : (waveLbl + " Grand Preview")) : (ck === "wave17_omni_only" ? "Wave 17 Omni Only" : "Live Core + Wave 2-3");
        return (
          '<div style="padding:8px 10px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid ' + (isMain ? T.acid : T.line) + ';min-width:0;">' +
            '<div style="font-size:10px;text-transform:uppercase;color:' + (isMain ? T.acid : T.muted) + ';font-weight:700;">' + esc(lbl) + "</div>" +
            '<div class="mono" style="font-size:13px;font-weight:750;color:' + (toNum(row.cagr_pct, 0) >= 0 ? T.up : T.down) + ';">' + (toNum(row.cagr_pct, 0) > 0 ? "+" : "") + fmtFixed(row.cagr_pct, 2) + "% CAGR · SR " + fmtFixed(row.sharpe, 2) + "</div>" +
            '<div class="mono" style="font-size:10px;color:var(--soft,' + T.soft + ');">DD -' + fmtFixed(row.max_drawdown_pct, 2) + "% · ENB " + fmtFixed(row.avg_enb, 2) + " · " + esc(String(row.eligible_sleeves || 0)) + " slv</div>" +
          "</div>"
        );
      }).join("") + gW20Card + gHlCard + gOmniCard;
      grandHtml =
        '<div data-pr="grand-main-stack" data-pr-grand-present="' + (gPresent ? "true" : "false") + '" data-pr-grand-status="' + esc(gStatus) + '" ' +
        'style="display:flex;flex-direction:column;gap:10px;padding:13px 15px;border-radius:12px;' +
        'background:var(--raise,' + T.raise + ');border:1px solid ' + (gMismatch ? T.danger : (gPresent ? T.acid : T.edge)) + ';min-width:0;max-width:100%;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<div style="display:flex;flex-direction:column;gap:2px;min-width:0;">' +
              '<div style="font-size:13.5px;font-weight:750;color:var(--text,' + T.text + ');">' +
                (gPresent ? (gIsW20 ? "Wave 20 Uncapped " : "Wave 19 ") : "Wave 20 Uncapped ") +
                "Grand All-Waves Combined Main Super-Stack (" + esc(String((grandSnap.engines_loaded || []).length)) + " Engines · " + esc(String(grandSnap.total_sleeves_loaded || 0)) + " Sleeves)" +
              "</div>" +
              '<div class="mono" style="font-size:11px;color:' + (gMismatch ? T.danger : 'var(--muted,' + T.muted + ')') + ';overflow-wrap:anywhere;">' +
                (gMismatch
                  ? ("FAIL-CLOSED REJECTED: " + esc(grandSnap.state_path || "state/paper/grand_main_stack/grand_main_summary.json") + " failed safety contract verification (SAFETY_CONTRACT_MISMATCH).")
                  : (gPresent
                    ? ((gIsRealPc ? "Real PC " : "Offline Preview ") + esc(gDr.start || "--") + " .. " + esc(gDr.end || "--") + " (" + esc(String(gDr.sim_days || 0)) + "d) · Flagship CAGR " +
                       fmtPctFromDec(gFm.cagr, 2, true) + " · SR " + fmtFixed(gFm.sharpe, 2) + " · MaxDD -" + fmtPctFromDec(gFm.max_drawdown, 2, false) +
                       " · OOS SR " + fmtFixed(gWf.oos_sharpe, 2) + " · PBO " + fmtFixed(gPbo.pbo, 2) +
                       " · Lookahead " + (gLa.passed ? "PASS" : "CHECK") + " · SVI Put Borrow $" + esc(gPut.principal_borrowed_usd || "--") +
                       " · Residual $" + esc(gFa.conservation_residual_usd || "--"))
                    : ("Path " + esc(grandSnap.state_path || "state/paper/grand_main_stack/grand_main_summary.json") + " · NOT YET WRITTEN on this host (never fabricated)"))) +
              "</div>" +
              gHygieneLine +
            "</div>" +
            '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
              provenancePillHtml("PAPER_SHADOW_ONLY", T) +
              '<span class="pill" style="padding:3px 9px;border-radius:999px;font-size:10.5px;font-weight:700;color:' +
              (gMismatch ? T.danger : (gPresent ? T.acid : T.muted)) + ';background:' + (gMismatch ? T.badBg : (gPresent ? T.okBg : T.mutedBg)) + ';white-space:nowrap;">' +
                esc(gMismatch ? "SAFETY_CONTRACT_MISMATCH" : (gPresent ? ((gIsRealPc ? "REAL PC · " : "OFFLINE PREVIEW · ") + (gFt.latest_regime || "ACTIVE")) : "NOT YET WRITTEN")) +
              "</span>" +
            "</div>" +
          "</div>" +
          (gMismatch
            ? '<div style="padding:8px 10px;border-radius:8px;border:1px solid ' + T.danger + ';background:' + T.badBg + ';font-size:12px;color:' + T.text + ';overflow-wrap:anywhere;">' +
                "Summary rejected fail-closed because execution_mode or live_order_capable violated PAPER_SHADOW_ONLY invariants." +
              "</div>"
            : (gPresent && gAbCards
              ? '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:8px;">' + gAbCards + "</div>"
              : '<div style="padding:8px 10px;border-radius:8px;border:1px dashed var(--edge,' + T.edge + ');font-size:12px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
                  "Run <code class=\"mono\">python -m apex.fund.apex_grand_combined_main_stack --run --verify</code> to populate Wave 20 real-PC Grand Main Stack telemetry." +
                "</div>")) +
        "</div>";
    }

    const omSnap = (sp.omni_market_stack && typeof sp.omni_market_stack === "object")
      ? sp.omni_market_stack
      : ((payload && payload.omni_market_stack && typeof payload.omni_market_stack === "object") ? payload.omni_market_stack : null);
    const uniSnap = (sp.unified_real_stack && typeof sp.unified_real_stack === "object")
      ? sp.unified_real_stack
      : ((payload && payload.unified_real_stack && typeof payload.unified_real_stack === "object") ? payload.unified_real_stack : null);

    let omniHtml = "";
    if (omSnap) {
      const omPresent = omSnap.present === true;
      const omFm = omSnap.flagship_metrics && typeof omSnap.flagship_metrics === "object" ? omSnap.flagship_metrics : {};
      const omFa = omSnap.flagship_accounting && typeof omSnap.flagship_accounting === "object" ? omSnap.flagship_accounting : {};
      const omFt = omSnap.flagship_telemetry && typeof omSnap.flagship_telemetry === "object" ? omSnap.flagship_telemetry : {};
      const omDr = omSnap.date_range && typeof omSnap.date_range === "object" ? omSnap.date_range : {};
      const omAb = omSnap.bandit_vs_static_ab && typeof omSnap.bandit_vs_static_ab === "object" ? omSnap.bandit_vs_static_ab : {};
      const omSv = omSnap.statistical_validation && typeof omSnap.statistical_validation === "object" ? omSnap.statistical_validation : {};
      const omWf = omSv.purged_walk_forward_oos && typeof omSv.purged_walk_forward_oos === "object" ? omSv.purged_walk_forward_oos : {};
      const omPbo = omSv.cscv_pbo && typeof omSv.cscv_pbo === "object" ? omSv.cscv_pbo : {};
      const omLa = omSv.lookahead_invariance && typeof omSv.lookahead_invariance === "object" ? omSv.lookahead_invariance : {};
      const omMatrix = Array.isArray(omSnap.multi_venue_omni_matrix) ? omSnap.multi_venue_omni_matrix : [];
      const omVerts = omSnap.verticals && typeof omSnap.verticals === "object" ? omSnap.verticals : {};
      const omEq = Array.isArray(omSnap.equity_curve_tail) ? omSnap.equity_curve_tail : [];

      let omniSparkSvg = "";
      if (omPresent && omEq.length >= 2) {
        const vals = omEq.map(function (pt) { return toNum(pt && pt.nav_usd, 200000); });
        let mn = Math.min.apply(null, vals);
        let mx = Math.max.apply(null, vals);
        if (mx <= mn) { mx = mn + 1000; }
        const W = 540, H = 110, pL = 56, pR = 12, pT = 14, pB = 22;
        const pts = vals.map(function (v, idx) {
          const x = pL + (idx / Math.max(1, vals.length - 1)) * (W - pL - pR);
          const y = pT + ((mx - v) / (mx - mn)) * (H - pT - pB);
          return x.toFixed(1) + "," + y.toFixed(1);
        }).join(" ");
        const area = pL + "," + (H - pB) + " " + pts + " " + (W - pR) + "," + (H - pB);
        omniSparkSvg =
          '<svg data-pr-svg="omni-equity" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Wave 17 Omni-Market Flagship NAV Curve" ' +
          'style="width:100%;max-width:100%;height:auto;display:block;background:' + T.bg + ';border:1px solid ' + T.line + ';border-radius:8px;">' +
            '<polygon points="' + area + '" fill="' + hexToRgba(T.acid, 0.14) + '" />' +
            '<polyline points="' + pts + '" fill="none" stroke="' + safeHex(T.acid, "#d6fb3e") + '" stroke-width="2" stroke-linejoin="round" />' +
            '<text x="6" y="' + (pT + 6) + '" fill="' + T.soft + '" font-size="9" font-family="monospace">' + esc(fmtUsd(mx)) + "</text>" +
            '<text x="6" y="' + (H - pB) + '" fill="' + T.muted + '" font-size="9" font-family="monospace">' + esc(fmtUsd(mn)) + "</text>" +
            '<text x="' + pL + '" y="' + (H - 6) + '" fill="' + T.muted + '" font-size="9" font-family="monospace">' + esc(omEq[0].date || "") + "</text>" +
            '<text x="' + (W - pR) + '" y="' + (H - 6) + '" text-anchor="end" fill="' + T.acid + '" font-size="9" font-family="monospace">' + esc(omEq[omEq.length - 1].date || "") + " (" + esc(fmtUsd(vals[vals.length - 1])) + ")</text>" +
          "</svg>";
      }

      const omKeyRows = omMatrix.filter(function (r) {
        return r && (r.profile === "LP_10V" || r.profile === "DYNAMIC_RATCHET" || r.profile === "MAX_PROP_50V");
      }).map(function (r) {
        const isFlag = r.venue_mode === "ALL_EXCHANGES_OMNI_SEPARATE_MARGIN" && r.profile === "DYNAMIC_RATCHET";
        const cagrP = toNum(r.cagr_pct, NaN);
        const srV = toNum(r.sharpe, NaN);
        const vLbl = r.venue_mode === "HYPERLIQUID_ONLY" ? "Hyperliquid Only"
          : (r.venue_mode === "ALL_EXCHANGES_OMNI_SEPARATE_MARGIN" ? "All Exchanges (Sep. Margin)" : "All Exchanges (Prime Custody)");
        return (
          '<tr data-pr-omni-row="' + esc((r.venue_mode || "") + "_" + (r.profile || "")) + '" style="border-bottom:1px solid var(--line,' + T.line + ');background:' + (isFlag ? T.okBg : "transparent") + ';">' +
            '<td style="padding:7px 9px;font-weight:' + (isFlag ? "750" : "600") + ';color:' + (isFlag ? "#d6fb3e" : T.text) + ';white-space:nowrap;">' + esc(vLbl) + "</td>" +
            '<td class="mono" style="padding:7px 8px;color:' + T.text2 + ';white-space:nowrap;">' + esc(r.profile || "--") + "</td>" +
            '<td class="n num" style="padding:7px 8px;text-align:right;font-family:var(--mono,monospace);font-weight:700;color:' + (cagrP >= 0 ? T.up : T.down) + ';">' + (Number.isFinite(cagrP) ? ((cagrP > 0 ? "+" : "") + cagrP.toFixed(2) + "%") : "--") + "</td>" +
            '<td class="n num" style="padding:7px 8px;text-align:right;font-family:var(--mono,monospace);font-weight:700;">' + fmtFixed(srV, 2) + "</td>" +
            '<td class="n num" style="padding:7px 8px;text-align:right;font-family:var(--mono,monospace);color:' + T.down + ';">-' + fmtFixed(r.max_drawdown_pct, 2) + "%</td>" +
            '<td class="n num" style="padding:7px 8px;text-align:right;font-family:var(--mono,monospace);color:' + T.cyan + ';">' + fmtFixed(r.avg_enb, 2) + "</td>" +
            '<td class="n num" style="padding:7px 8px;text-align:right;font-family:var(--mono,monospace);font-weight:700;">' + esc(fmtUsd(r.ending_nav_usd)) + "</td>" +
          "</tr>"
        );
      }).join("");

      const vertChips = Object.keys(omVerts).sort().map(function (vk) {
        const v = omVerts[vk];
        if (!v || typeof v !== "object") return "";
        const pnl = toNum(v.pnl_contribution_usd, 0);
        return (
          '<div style="padding:7px 9px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid var(--line,' + T.line + ');min-width:0;">' +
            '<div style="font-size:10px;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' + esc(vk.replace(/_/g, " ")) + "</div>" +
            '<div class="mono" style="font-size:12px;font-weight:700;color:' + (pnl > 0 ? T.up : (pnl < 0 ? T.down : T.muted)) + ';">' + (pnl > 0 ? "+" : "") + esc(fmtUsd(pnl)) + "</div>" +
            '<div class="mono" style="font-size:10px;color:var(--soft,' + T.soft + ');">Wt ' + (toNum(v.avg_weight, 0) * 100.0).toFixed(1) + "% · " + esc(String(v.sleeve_count || 0)) + " slv</div>" +
          "</div>"
        );
      }).join("");

      omniHtml =
        '<div data-pr="omni-market-stack" data-pr-omni-present="' + (omPresent ? "true" : "false") + '" ' +
        'style="display:flex;flex-direction:column;gap:10px;padding:13px 15px;border-radius:12px;' +
        'background:var(--raise,' + T.raise + ');border:1px solid var(--edge,' + T.edge + ');min-width:0;max-width:100%;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
            '<div style="display:flex;flex-direction:column;gap:2px;min-width:0;">' +
              '<div style="font-size:13.5px;font-weight:750;color:var(--text,' + T.text + ');">' +
                "Wave 17 Grand Omni-Market All-Venues Real-PC Superstack (" + esc(String((omSnap.engines_loaded || []).length)) + " Engines · " + esc(String(omSnap.total_sleeves_loaded || 0)) + " Sleeves)" +
              "</div>" +
              '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');overflow-wrap:anywhere;">' +
                (omPresent
                  ? ("Real PC Parquets " + esc(omDr.start || "--") + " .. " + esc(omDr.end || "--") + " (" + esc(String(omDr.sim_days || 0)) + "d) · Flagship CAGR " +
                     fmtPctFromDec(omFm.cagr, 2, true) + " · SR " + fmtFixed(omFm.sharpe, 2) + " · Purged OOS SR " + fmtFixed(omWf.oos_sharpe, 2) +
                     " · PBO " + fmtFixed(omPbo.pbo, 2) + " · Lookahead " + (omLa.passed ? "PASS" : "CHECK") +
                     " · Bandit Lift +" + fmtFixed(omAb.sharpe_delta, 2) + " SR · Residual $" + esc(omFa.conservation_residual_usd || "0.00"))
                  : ("Path " + esc(omSnap.state_path || "state/paper/omni_market_stack/omni_stack_summary.json") + " · NOT YET WRITTEN on this host (never fabricated)")) +
              "</div>" +
            "</div>" +
            '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
              provenancePillHtml("PAPER_SHADOW_ONLY", T) +
              '<span class="pill" style="padding:3px 9px;border-radius:999px;font-size:10.5px;font-weight:700;color:' +
              (omPresent ? T.up : T.muted) + ';background:' + (omPresent ? T.okBg : T.mutedBg) + ';white-space:nowrap;">' +
                esc(omPresent ? ("REAL PC · " + (omFt.latest_regime || "ACTIVE")) : "NOT YET WRITTEN") +
              "</span>" +
            "</div>" +
          "</div>" +
          (omPresent
            ? (omniSparkSvg +
               '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,145px),1fr));gap:8px;">' + vertChips + "</div>" +
               '<div class="tw" style="overflow-x:auto;max-width:100%;border:1px solid var(--line,' + T.line + ');border-radius:10px;">' +
                 '<table style="width:100%;border-collapse:collapse;font-size:12px;">' +
                   '<thead><tr style="background:var(--bg,' + T.bg + ');border-bottom:1px solid var(--edge,' + T.edge + ');">' +
                     '<th style="text-align:left;padding:7px 9px;color:var(--muted,' + T.muted + ');">Venue Architecture</th>' +
                     '<th style="text-align:left;padding:7px 8px;color:var(--muted,' + T.muted + ');">Vol Tier</th>' +
                     '<th style="text-align:right;padding:7px 8px;color:var(--muted,' + T.muted + ');">CAGR</th>' +
                     '<th style="text-align:right;padding:7px 8px;color:var(--muted,' + T.muted + ');">Sharpe</th>' +
                     '<th style="text-align:right;padding:7px 8px;color:var(--muted,' + T.muted + ');">Max DD</th>' +
                     '<th style="text-align:right;padding:7px 8px;color:var(--muted,' + T.muted + ');">ENB</th>' +
                     '<th style="text-align:right;padding:7px 8px;color:var(--muted,' + T.muted + ');">End NAV ($200k)</th>' +
                   "</tr></thead>" +
                   "<tbody>" + omKeyRows + "</tbody>" +
                 "</table>" +
               "</div>" +
               (uniSnap && uniSnap.present
                 ? '<div class="mono" style="font-size:11px;color:var(--info,' + T.info + ');">Wave 17 Unified Top-150 Crypto Stack on disk · SHA ' + esc(uniSnap.summary_sha256 || "--") + " · " + esc(String((uniSnap.multi_venue_matrix || []).length)) + " venue tiers · PAPER_SHADOW_ONLY</div>"
                 : ""))
            : '<div style="padding:9px 11px;border-radius:8px;border:1px dashed var(--edge,' + T.edge + ');font-size:12px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
                "No Wave 17 Omni-Market real-PC summary written on disk yet. Run <code class=\"mono\">python -m apex.fund.omni_market_unified_stack --run --verify</code> to populate." +
              "</div>") +
        "</div>";
    }

    return (
      '<section data-pr="charts" aria-label="Multi-Stack Equity and Drawdown Performance" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');' +
      'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;">' +
        '<header style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div>' +
            '<h3 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Multi-Stack Equity Curve &amp; Underwater Drawdown</h3>' +
            '<div style="font-size:12px;color:var(--muted,' + T.muted + ');">APEX Prime v3 (acid green) vs Wave 9 All-Weather &amp; Core Baselines · Click chips to toggle stacks</div>' +
          "</div>" +
          provenancePillHtml("PAPER_SHADOW_ONLY", T) +
        "</header>" +
        '<div style="display:flex;flex-wrap:wrap;gap:8px;" role="group" aria-label="Toggle stack series">' +
          chipsHtml +
        "</div>" +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:14px;width:100%;">' +
          '<div style="min-width:0;max-width:100%;overflow:hidden;">' + renderEquityChartSvg(stacks, st.hiddenStacks, T) + "</div>" +
          '<div style="min-width:0;max-width:100%;overflow:hidden;">' + renderDrawdownChartSvg(stacks, st.hiddenStacks, T) + "</div>" +
        "</div>" +
        (stacks.length
          ? (
            '<div class="tw" style="overflow-x:auto;max-width:100%;border:1px solid var(--line,' + T.line + ');border-radius:10px;">' +
              '<table style="width:100%;border-collapse:collapse;font-size:12.5px;">' +
                '<thead><tr style="background:var(--raise,' + T.raise + ');border-bottom:1px solid var(--edge,' + T.edge + ');">' +
                  '<th style="text-align:left;padding:9px 10px;color:var(--muted,' + T.muted + ');">Stack</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">Net Sharpe</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">Ann. Ret</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">Max DD</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">Calmar</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">DSR</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">ENB</th>' +
                  '<th style="text-align:right;padding:9px 8px;color:var(--muted,' + T.muted + ');">Win Rate</th>' +
                  '<th style="text-align:left;padding:9px 8px;color:var(--muted,' + T.muted + ');">Provenance</th>' +
                "</tr></thead>" +
                "<tbody>" + rowsHtml + "</tbody>" +
              "</table>" +
            "</div>"
          )
          : "") +
        paperRibbonHtml +
        marathonHtml +
        grandHtml +
        omniHtml +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 3. Live On-Disk Forward Desk Grid */
  function formatMetricValue(v) {
    if (v === null || v === undefined) return "--";
    if (typeof v === "boolean") return v ? "YES" : "NO";
    if (typeof v === "number") {
      if (!Number.isFinite(v)) return "--";
      return Math.abs(v) >= 1000 ? v.toLocaleString("en-US", { maximumFractionDigits: 2 }) : String(v);
    }
    if (typeof v === "object") {
      const ks = Object.keys(v);
      return ks.length ? ks.slice(0, 4).map(function (k) { return k + ":" + v[k]; }).join(", ") : "--";
    }
    return String(v);
  }

  function renderLiveForwardEnginesSection(payload, st, T) {
    const engines = payload && Array.isArray(payload.live_forward_engines)
      ? payload.live_forward_engines
      : [];

    const cardsHtml = engines.map(function (eng, idx) {
      const e = eng && typeof eng === "object" ? eng : {};
      const eid = String(e.id || ("engine_" + idx));
      const present = Boolean(e.present);
      const baseTone = statusTone(e.status, present, T);
      const eCls = fosClassify(e);
      const tone = eCls.simulated
        ? { fg: T.halt, bg: T.mutedBg, border: T.line, cls: "pill" }
        : (eCls.stale && baseTone.cls === "pill bad"
            ? { fg: T.warn, bg: T.warnBg, border: T.warn, cls: "pill warn" }
            : baseTone);
      const metrics = e.metrics && typeof e.metrics === "object" ? e.metrics : {};
      const metricKeys = Object.keys(metrics).filter(function (k) {
        return metrics[k] !== null && metrics[k] !== undefined && metrics[k] !== "";
      }).slice(0, 4);
      const recent = Array.isArray(e.recent_items) ? e.recent_items : [];
      const expanded = Boolean(st.expandedEngines[eid]);

      const metricsHtml = metricKeys.length
        ? (
          '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;">' +
            metricKeys.map(function (mk) {
              return (
                '<div style="padding:6px 8px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid var(--line,' + T.line + ');min-width:0;">' +
                  '<div style="font-size:10px;text-transform:uppercase;letter-spacing:0.04em;color:var(--muted,' + T.muted + ');overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' +
                    esc(mk.replace(/_/g, " ")) +
                  "</div>" +
                  '<div class="mono" style="font-size:12px;font-weight:700;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
                    esc(formatMetricValue(metrics[mk])) +
                  "</div>" +
                "</div>"
              );
            }).join("") +
          "</div>"
        )
        : (
          '<div style="padding:8px 10px;border-radius:8px;border:1px dashed var(--edge,' + T.edge + ');font-size:12px;color:var(--muted,' + T.muted + ');">' +
            "No local state written yet on this host (never fabricated)." +
          "</div>"
        );

      const recentPanelHtml = recent.length
        ? (
          '<div style="display:flex;flex-direction:column;gap:6px;margin-top:4px;">' +
            '<button type="button" data-pr-engine-toggle="' + esc(eid) + '" aria-expanded="' + (expanded ? "true" : "false") + '" ' +
            'style="min-height:44px;padding:6px 12px;border-radius:8px;background:var(--bg,' + T.bg + ');color:var(--text2,' + T.text2 + ');' +
            'border:1px solid var(--edge,' + T.edge + ');font-size:12px;font-weight:600;cursor:pointer;text-align:left;display:flex;justify-content:space-between;align-items:center;">' +
              "<span>" + (expanded ? "Hide" : "Show") + " Recent Activity (" + recent.length + ")</span>" +
              '<span aria-hidden="true">' + (expanded ? "-" : "+") + "</span>" +
            "</button>" +
            (expanded
              ? (
                '<div data-pr-engine-recent="' + esc(eid) + '" style="display:flex;flex-direction:column;gap:5px;max-height:220px;overflow-y:auto;">' +
                  recent.slice(0, 6).map(function (it) {
                    const ds = directionStyle(it.direction, T);
                    return (
                      '<div style="padding:7px 9px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid var(--line,' + T.line + ');font-size:11.5px;display:flex;flex-direction:column;gap:3px;">' +
                        '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">' +
                          '<strong style="color:var(--text,' + T.text + ');">' + esc(it.asset || "ITEM") + "</strong>" +
                          '<span style="padding:1px 7px;border-radius:999px;font-size:10px;font-weight:700;color:' + ds.fg + ';background:' + ds.bg + ';">' +
                            esc(it.direction || "INFO") +
                          "</span>" +
                        "</div>" +
                        '<div style="color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' + esc(it.detail || "") + "</div>" +
                        (it.ts ? '<div class="mono" style="font-size:10px;color:var(--muted,' + T.muted + ');">' + esc(fmtShortTs(it.ts)) + "</div>" : "") +
                      "</div>"
                    );
                  }).join("") +
                "</div>"
              )
              : "") +
          "</div>"
        )
        : "";

      return (
        '<article data-pr-engine-card="' + esc(eid) + '" data-pr-present="' + (present ? "true" : "false") + '" ' +
        'style="padding:14px;border-radius:12px;background:var(--raise,' + T.raise + ');' +
        'border:1px solid ' + (present ? hexToRgba(tone.fg, 0.35) : T.line) + ';display:flex;flex-direction:column;gap:9px;min-width:0;">' +
          '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;flex-wrap:wrap;">' +
            '<div style="min-width:0;">' +
              '<h4 style="margin:0;font-size:14px;font-weight:700;color:var(--text,' + T.text + ');">' + esc(e.label || eid) + "</h4>" +
              '<div class="mono" style="font-size:10.5px;color:var(--muted,' + T.muted + ');">' + esc(e.as_of_utc ? fmtShortTs(e.as_of_utc) : "state/" + eid) + "</div>" +
            "</div>" +
            '<span class="' + tone.cls + '" style="padding:3px 9px;border-radius:999px;font-size:10.5px;font-weight:700;' +
            'color:' + tone.fg + ';background:' + tone.bg + ';border:1px solid ' + hexToRgba(tone.fg, 0.35) + ';white-space:nowrap;">' +
              esc(e.status || (present ? "ACTIVE" : "NOT YET WRITTEN")) +
              (eCls.simulated ? " · SIMULATED" : eCls.stale ? " · STALE" : "") +
            "</span>" +
          "</div>" +
          '<p style="margin:0;font-size:12px;line-height:1.42;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
            esc(e.summary_line || "") +
          "</p>" +
          metricsHtml +
          recentPanelHtml +
        "</article>"
      );
    }).join("");

    return (
      '<section data-pr="engines" aria-label="Live On-Disk Forward Desk and AI Prediction Engines" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');' +
      'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;">' +
        '<header style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div>' +
            '<h3 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Live On-Disk Forward Desk &amp; AI Prediction Engines</h3>' +
            '<div style="font-size:12px;color:var(--muted,' + T.muted + ');">' +
              (engines.length ? ("Direct read-only parsers across " + engines.length + " local PC state/ forward modules (secret-scrubbed)") : "Direct read-only parsers across local PC state/ forward modules (secret-scrubbed)") +
            "</div>" +
          "</div>" +
          provenancePillHtml("LIVE FORWARD ON-DISK", T) +
        "</header>" +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,265px),1fr));gap:12px;width:100%;">' +
          cardsHtml +
        "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 4. Filterable Predictions Board */
  function renderPredictionsBoardSection(payload, st, T) {
    const allPreds = payload && Array.isArray(payload.alpha_predictions) ? payload.alpha_predictions : [];
    const filtered = filterPredictions(allPreds, st);

    const chipsHtml = FILTER_CATEGORIES.map(function (cat) {
      const count = cat.id === "ALL"
        ? allPreds.length
        : allPreds.filter(function (x) { return String(x.category || "").toUpperCase() === cat.id; }).length;
      const active = st.categoryFilter === cat.id;
      return (
        '<button type="button" data-pr-filter="' + esc(cat.id) + '" aria-pressed="' + (active ? "true" : "false") + '" ' +
        'style="min-height:44px;padding:8px 14px;border-radius:999px;cursor:pointer;font-size:12.5px;font-weight:700;' +
        'border:1px solid ' + (active ? T.acid : T.edge) + ';' +
        'background:' + (active ? T.acid : T.raise) + ';color:' + (active ? T.bg : T.text2) + ';">' +
          esc(cat.label) + ' <span class="mono" style="opacity:0.8;">(' + count + ")</span>" +
        "</button>"
      );
    }).join("");

    const cardsHtml = filtered.length
      ? filtered.map(function (item, idx) {
          const ds = directionStyle(item.direction, T);
          const conv = clamp(toNum(item.conviction_pct, 0), 0, 100);
          const score = toNum(item.signal_score, 0);
          return (
            '<article data-pr-pred-id="' + esc(item.id || ("pred_" + idx)) + '" data-pr-category="' + esc(item.category || "") + '" ' +
            'style="padding:14px;border-radius:12px;background:var(--raise,' + T.raise + ');' +
            'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:9px;min-width:0;">' +
              '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;flex-wrap:wrap;">' +
                '<div style="min-width:0;">' +
                  '<div style="font-size:11px;font-weight:700;letter-spacing:0.05em;text-transform:uppercase;color:var(--muted,' + T.muted + ');">' +
                    esc(item.engine || "APEX Engine") + " · " + esc(item.horizon || "1D") +
                  "</div>" +
                  '<div style="font-size:15px;font-weight:700;color:var(--text,' + T.text + ');margin-top:2px;overflow-wrap:anywhere;">' +
                    esc(item.asset || "PORTFOLIO") +
                  "</div>" +
                "</div>" +
                '<span class="' + ds.cls + '" style="padding:3px 10px;border-radius:999px;font-size:11px;font-weight:800;' +
                'color:' + ds.fg + ';background:' + ds.bg + ';border:1px solid ' + hexToRgba(ds.border, 0.45) + ';white-space:nowrap;">' +
                  esc(String(item.direction || "NEUTRAL").toUpperCase()) +
                "</span>" +
              "</div>" +

              /* Conviction Meter Bar */
              '<div style="display:flex;flex-direction:column;gap:4px;">' +
                '<div style="display:flex;justify-content:space-between;align-items:center;font-size:11.5px;">' +
                  '<span style="color:var(--muted,' + T.muted + ');">Conviction · Score ' + esc(score.toFixed(3)) + "</span>" +
                  '<strong class="mono" style="color:' + ds.fg + ';">' + conv.toFixed(1) + "%</strong>" +
                "</div>" +
                '<div role="progressbar" aria-valuenow="' + conv.toFixed(1) + '" aria-valuemin="0" aria-valuemax="100" ' +
                'style="height:6px;border-radius:4px;background:var(--line,' + T.line + ');overflow:hidden;">' +
                  '<div style="height:6px;width:' + conv.toFixed(1) + '%;background:' + ds.fg + ';border-radius:4px;"></div>' +
                "</div>" +
              "</div>" +

              '<div style="padding:7px 9px;border-radius:8px;background:var(--bg,' + T.bg + ');border:1px solid var(--line,' + T.line + ');' +
              'font-size:12px;font-weight:600;color:var(--text2,' + T.text2 + ');overflow-wrap:anywhere;">' +
                '<span style="color:var(--muted,' + T.muted + ');font-weight:500;">Expected Edge: </span>' +
                esc(item.expected_edge || "--") +
              "</div>" +

              '<p style="margin:0;font-size:12px;line-height:1.45;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
                esc(item.rationale || "") +
              "</p>" +

              '<div style="margin-top:auto;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding-top:4px;border-top:1px solid var(--line,' + T.line + ');">' +
                provenancePillHtml(item.provenance || "OFFLINE CAUSAL FORECAST", T) +
                (function () {
                  const ic = fosClassify(item);
                  return ic.simulated || ic.stale ? fosStatePill(ic) : "";
                })() +
                '<span class="mono" style="font-size:10.5px;color:var(--muted,' + T.muted + ');">' + esc(fmtShortTs(item.as_of_utc)) + "</span>" +
              "</div>" +
            "</article>"
          );
        }).join("")
      : (
        '<div style="padding:18px;border-radius:10px;border:1px dashed var(--edge,' + T.edge + ');color:var(--muted,' + T.muted + ');font-size:13px;">' +
          "No predictions match the active category filter and search query." +
        "</div>"
      );

    return (
      '<section data-pr="predictions" aria-label="Filterable Causal Predictions and Alpha Forecast Board" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');' +
      'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;">' +
        '<header style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div>' +
            '<h3 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Causal Predictions &amp; Alpha Forecast Board</h3>' +
            '<div style="font-size:12px;color:var(--muted,' + T.muted + ');" data-pr-pred-count="1">' +
              "Showing " + filtered.length + " of " + allPreds.length + " forecasts · Advisory only · No auto-orders" +
            "</div>" +
          "</div>" +
          '<input type="search" data-pr-search="1" value="' + esc(st.search) + '" ' +
          'placeholder="Search asset, engine, rationale..." aria-label="Search predictions" ' +
          'style="min-height:44px;min-width:0;width:100%;max-width:290px;padding:8px 12px;border-radius:10px;' +
          'background:var(--raise,' + T.raise + ');color:var(--text,' + T.text + ');border:1px solid var(--edge,' + T.edge + ');font-size:13px;"/>' +
        "</header>" +
        '<div style="display:flex;flex-wrap:wrap;gap:8px;" role="group" aria-label="Filter prediction category">' +
          chipsHtml +
        "</div>" +
        '<div data-pr-pred-grid="1" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr));gap:12px;width:100%;">' +
          cardsHtml +
        "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 5. 12-Sleeve Pairwise Correlation Heatmap */
  function corrCellColor(rho, isDiag, T) {
    if (isDiag) return "#22291f";
    const r = clamp(toNum(rho, 0), -1, 1);
    if (r >= 0) {
      /* 0 -> #121612, +1 -> warm amber/crimson */
      const t = Math.pow(r, 0.85);
      const R = Math.round(18 + t * (239 - 18));
      const G = Math.round(22 + t * (88 - 22));
      const B = Math.round(18 + t * (94 - 18));
      return "rgb(" + R + "," + G + "," + B + ")";
    }
    /* 0 -> #121612, -1 -> cool institutional cyan/blue */
    const t = Math.pow(-r, 0.85);
    const R = Math.round(18 + t * (34 - 18));
    const G = Math.round(22 + t * (190 - 22));
    const B = Math.round(18 + t * (224 - 18));
    return "rgb(" + R + "," + G + "," + B + ")";
  }

  function renderCorrelationMatrixSvg(corrObj, T) {
    const cm = corrObj && typeof corrObj === "object" ? corrObj : {};
    const labels = Array.isArray(cm.labels) ? cm.labels : (Array.isArray(cm.sleeve_ids) ? cm.sleeve_ids : []);
    const matrix = Array.isArray(cm.matrix) ? cm.matrix : [];
    const n = Math.min(labels.length, matrix.length);

    if (n === 0) {
      return (
        '<svg data-pr-svg="corr" viewBox="0 0 640 160" role="img" aria-label="12-Sleeve Correlation Matrix" ' +
        'style="width:100%;max-width:100%;height:auto;display:block;background:' + T.bg + ';border-radius:10px;border:1px solid ' + T.line + ';">' +
          '<text x="320" y="84" text-anchor="middle" fill="' + T.muted + '" font-size="13" font-family="sans-serif">' +
            "12-sleeve correlation matrix unavailable." +
          "</text>" +
        "</svg>"
      );
    }

    const cell = 38;
    const padL = 104;
    const padT = 82;
    const padR = 18;
    const padB = 34;
    const W = padL + n * cell + padR;
    const H = padT + n * cell + padB;

    let cellsHtml = "";
    let labelsHtml = "";

    for (let i = 0; i < n; i++) {
      const row = Array.isArray(matrix[i]) ? matrix[i] : [];
      const rowY = padT + i * cell;
      const lbl = String(labels[i] || ("S" + (i + 1)));

      /* Row label */
      labelsHtml +=
        '<text x="' + (padL - 8) + '" y="' + (rowY + cell / 2 + 4).toFixed(1) + '" text-anchor="end" ' +
        'fill="' + T.text2 + '" font-size="10.5" font-weight="600" font-family="sans-serif">' +
          esc(lbl) +
        "</text>";

      /* Column label rotated -40 deg */
      const colX = padL + i * cell + cell / 2;
      labelsHtml +=
        '<text x="' + colX.toFixed(1) + '" y="' + (padT - 8) + '" text-anchor="start" ' +
        'transform="rotate(-40 ' + colX.toFixed(1) + " " + (padT - 8) + ')" ' +
        'fill="' + T.text2 + '" font-size="10.5" font-weight="600" font-family="sans-serif">' +
          esc(lbl) +
        "</text>";

      for (let j = 0; j < n; j++) {
        const val = i === j ? 1.0 : clamp(toNum(row[j], 0.0), -1.0, 1.0);
        const cx = padL + j * cell;
        const fill = corrCellColor(val, i === j, T);
        const textCol = i === j ? T.acid : (Math.abs(val) > 0.55 ? "#060706" : T.text);
        cellsHtml +=
          '<rect x="' + cx + '" y="' + rowY + '" width="' + (cell - 2) + '" height="' + (cell - 2) + '" rx="4" ' +
          'fill="' + fill + '" stroke="' + T.bg + '" stroke-width="1">' +
            "<title>" + esc(lbl) + " vs " + esc(labels[j] || "") + ": " + val.toFixed(3) + "</title>" +
          "</rect>" +
          '<text x="' + (cx + (cell - 2) / 2).toFixed(1) + '" y="' + (rowY + (cell - 2) / 2 + 3.5).toFixed(1) + '" ' +
          'text-anchor="middle" fill="' + textCol + '" font-size="9.5" font-weight="' + (i === j ? "700" : "600") + '" font-family="monospace">' +
            (i === j ? "1.00" : val.toFixed(2)) +
          "</text>";
      }
    }

    /* Legend strip at bottom */
    const legY = padT + n * cell + 14;
    const legendHtml =
      '<text x="' + padL + '" y="' + (legY + 9) + '" fill="' + T.cyan + '" font-size="10" font-family="monospace">-1.0 Inverse</text>' +
      '<rect x="' + (padL + 84) + '" y="' + legY + '" width="22" height="10" rx="2" fill="rgb(34,190,224)"/>' +
      '<rect x="' + (padL + 108) + '" y="' + legY + '" width="22" height="10" rx="2" fill="rgb(24,90,104)"/>' +
      '<rect x="' + (padL + 132) + '" y="' + legY + '" width="22" height="10" rx="2" fill="rgb(18,22,18)" stroke="' + T.edge + '"/>' +
      '<rect x="' + (padL + 156) + '" y="' + legY + '" width="22" height="10" rx="2" fill="rgb(138,56,58)"/>' +
      '<rect x="' + (padL + 180) + '" y="' + legY + '" width="22" height="10" rx="2" fill="rgb(239,88,94)"/>' +
      '<text x="' + (padL + 208) + '" y="' + (legY + 9) + '" fill="' + T.down + '" font-size="10" font-family="monospace">+1.0 Crowded</text>';

    return (
      '<svg data-pr-svg="corr" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="12-Sleeve Pairwise Correlation Matrix Heatmap" ' +
      'style="width:100%;max-width:700px;height:auto;display:block;margin:0 auto;background:' + T.bg + ';border-radius:10px;border:1px solid ' + T.line + ';">' +
        labelsHtml +
        cellsHtml +
        legendHtml +
      "</svg>"
    );
  }

  function renderCorrelationSection(payload, T) {
    const sp = payload && payload.stack_performance && typeof payload.stack_performance === "object"
      ? payload.stack_performance
      : {};
    const cm = sp.correlation_matrix && typeof sp.correlation_matrix === "object" ? sp.correlation_matrix : {};
    const avgCorr = toNum(cm.avg_pairwise_corr, NaN);
    const enb = toNum(cm.effective_bets_enb, NaN);
    const avgEnb = toNum(cm.avg_enb, NaN);

    return (
      '<section data-pr="correlation" aria-label="12-Sleeve Pairwise Correlation Matrix" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');' +
      'border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;min-width:0;max-width:100%;">' +
        '<header style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div>' +
            '<h3 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">12-Sleeve Pairwise Correlation Matrix (APEX Prime v3)</h3>' +
            '<div style="font-size:12px;color:var(--muted,' + T.muted + ');">Trailing shrunk causal covariance matrix across all 5 orthogonal risk buckets</div>' +
          "</div>" +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
            '<span class="pill info" style="padding:4px 10px;border-radius:999px;font-size:11.5px;font-weight:700;color:' + T.cyan + ';background:' + T.infoBg + ';">' +
              "ENB " + (Number.isFinite(enb) ? enb.toFixed(2) : "--") +
              (Number.isFinite(avgEnb) ? " (avg " + avgEnb.toFixed(2) + ")" : "") +
            "</span>" +
            '<span class="pill ok" style="padding:4px 10px;border-radius:999px;font-size:11.5px;font-weight:700;color:' + T.up + ';background:' + T.okBg + ';">' +
              "Avg Corr " + (Number.isFinite(avgCorr) ? avgCorr.toFixed(3) : "--") +
            "</span>" +
          "</div>" +
        "</header>" +
        '<div style="overflow-x:auto;max-width:100%;">' +
          renderCorrelationMatrixSvg(cm, T) +
        "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ Public Render & Interactive Mount */
  function renderPredictionsView(payload, state) {
    const p = payload && typeof payload === "object" ? payload : {};
    const st = normalizeState(p, state);
    const T = resolveTheme(st);
    const spf = p.stack_performance && typeof p.stack_performance === "object" ? p.stack_performance : {};
    const stackCount = Array.isArray(spf.stacks) ? spf.stacks.length : 0;
    const engineList = Array.isArray(p.live_forward_engines) ? p.live_forward_engines : [];
    const engineCount = engineList.length;
    const cmx = spf.correlation_matrix && typeof spf.correlation_matrix === "object" ? spf.correlation_matrix : {};
    const sleeveCount = Array.isArray(cmx.labels) ? cmx.labels.length : (Array.isArray(cmx.sleeve_ids) ? cmx.sleeve_ids.length : 0);
    const needle = st.search.trim().toLowerCase();
    const searchHitsEngine = needle !== "" && engineList.some(function (e) {
      if (!e || typeof e !== "object") return false;
      return (String(e.id || "") + " " + String(e.label || "") + " " + String(e.summary_line || "")).toLowerCase().indexOf(needle) !== -1;
    });
    const stackOpen = st.openDrawers["stack-performance"] === true || (st.openDrawers["stack-performance"] !== false && Object.keys(st.hiddenStacks).length > 0);
    const enginesOpen = st.openDrawers["live-engines"] === true || (st.openDrawers["live-engines"] !== false && (searchHitsEngine || Object.keys(st.expandedEngines).length > 0));
    const corrOpen = st.openDrawers.correlation === true;

    return (
      '<div class="pr-root" data-pr="root" data-pr-theme="' + esc(T.id) + '" ' +
      'style="display:flex;flex-direction:column;gap:16px;width:100%;max-width:100%;box-sizing:border-box;' +
      'color:var(--text,' + T.text + ');font-family:var(--sans,sans-serif);">' +
        renderPredictionsStrip(p, st) +
        renderHeaderAndKpis(p, T) +
        renderPredictionsBoardSection(p, st, T) +
        fosDrawer("stack-performance", "Stack performance, equity and drawdown", stackCount + " stacks", renderStackPerformanceSection(p, st, T), stackOpen) +
        fosDrawer("live-engines", "Live on-disk forward engines", engineCount + " engines", renderLiveForwardEnginesSection(p, st, T), enginesOpen) +
        fosDrawer("correlation", "Sleeve correlation matrix", sleeveCount + " sleeves", renderCorrelationSection(p, T), corrOpen) +
      "</div>"
    );
  }

  function _readAttr(node, attrName) {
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

  function mountPredictionsView(containerEl, payload, opts) {
    if (!containerEl || typeof containerEl !== "object") {
      throw new Error("mountPredictionsView requires a container element");
    }

    const prevCtrl = MOUNT_REGISTRY.get(containerEl);
    if (prevCtrl && typeof prevCtrl.destroy === "function") {
      prevCtrl.destroy();
    }

    let currentPayload = payload;
    const o = opts && typeof opts === "object" ? opts : {};
    const state = {
      theme: String(o.theme || "obsidian-acid"),
      categoryFilter: String(o.categoryFilter || "ALL").toUpperCase(),
      search: String(o.search || ""),
      hiddenStacks: Object.assign({}, o.hiddenStacks || {}),
      expandedEngines: Object.assign({}, o.expandedEngines || {}),
      edition: o.edition === undefined || o.edition === null ? "" : String(o.edition),
      viewer: o.viewer === true,
      openDrawers: {},
    };

    function rerender(preserveSearchFocus) {
      let caretPos = null;
      if (
        preserveSearchFocus &&
        typeof document !== "undefined" &&
        document &&
        document.activeElement &&
        typeof document.activeElement.getAttribute === "function" &&
        document.activeElement.getAttribute("data-pr-search") === "1"
      ) {
        caretPos = document.activeElement.selectionStart;
      }

      containerEl.innerHTML = renderPredictionsView(currentPayload, state);

      if (
        preserveSearchFocus &&
        caretPos !== null &&
        typeof containerEl.querySelector === "function"
      ) {
        const inp = containerEl.querySelector('[data-pr-search="1"]');
        if (inp && typeof inp.focus === "function") {
          inp.focus();
          if (typeof inp.setSelectionRange === "function") {
            inp.setSelectionRange(caretPos, caretPos);
          }
        }
      }
    }

    function onClick(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;

      /* Progressive-disclosure drawers: remember the operator's choice so a re-render never snaps them shut. */
      const drawerId = _readAttr(target, "data-fos-drawer-summary");
      if (drawerId) {
        const det = typeof target.closest === "function" ? target.closest("details") : null;
        state.openDrawers[String(drawerId)] = det && typeof det.open === "boolean" ? !det.open : state.openDrawers[String(drawerId)] !== true;
        return;
      }

      const filterVal = _readAttr(target, "data-pr-filter");
      if (filterVal) {
        state.categoryFilter = String(filterVal).toUpperCase();
        rerender(false);
        return;
      }

      const stackVal = _readAttr(target, "data-pr-stack");
      if (stackVal) {
        const sid = String(stackVal);
        if (state.hiddenStacks[sid]) {
          delete state.hiddenStacks[sid];
        } else {
          state.hiddenStacks[sid] = true;
        }
        rerender(false);
        return;
      }

      const engVal = _readAttr(target, "data-pr-engine-toggle");
      if (engVal) {
        const eid = String(engVal);
        state.expandedEngines[eid] = !state.expandedEngines[eid];
        rerender(false);
      }
    }

    function onInput(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;
      const isSearch = _readAttr(target, "data-pr-search");
      if (isSearch) {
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
        return {
          theme: state.theme,
          categoryFilter: state.categoryFilter,
          search: state.search,
          hiddenStacks: Object.assign({}, state.hiddenStacks),
          expandedEngines: Object.assign({}, state.expandedEngines),
        };
      },
      setState: function (patch) {
        if (patch && typeof patch === "object") {
          if (patch.theme !== undefined) state.theme = String(patch.theme);
          if (patch.categoryFilter !== undefined) state.categoryFilter = String(patch.categoryFilter).toUpperCase();
          if (patch.search !== undefined) state.search = String(patch.search);
          if (patch.hiddenStacks && typeof patch.hiddenStacks === "object") {
            state.hiddenStacks = Object.assign({}, patch.hiddenStacks);
          }
          if (patch.expandedEngines && typeof patch.expandedEngines === "object") {
            state.expandedEngines = Object.assign({}, patch.expandedEngines);
          }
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
        MOUNT_REGISTRY.delete(containerEl);
      },
    };

    MOUNT_REGISTRY.set(containerEl, controller);
    return controller;
  }

  /* ------------------------------------------------------------------ Public Export (Browser + globalThis + CJS) */
  const ApexPredictions = Object.freeze({
    THEME_PRESETS: THEME_PRESETS,
    FILTER_CATEGORIES: FILTER_CATEGORIES,
    PROVENANCE_BADGES: PROVENANCE_BADGES,
    esc: esc,
    escapeHtml: esc,
    filterPredictions: filterPredictions,
    renderEquityChartSvg: renderEquityChartSvg,
    renderDrawdownChartSvg: renderDrawdownChartSvg,
    renderCorrelationMatrixSvg: renderCorrelationMatrixSvg,
    renderPredictionsView: renderPredictionsView,
    renderPredictionsStrip: renderPredictionsStrip,
    mountPredictionsView: mountPredictionsView,
  });

  if (typeof window !== "undefined" && window) {
    window.ApexPredictions = ApexPredictions;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexPredictions = ApexPredictions;
  }
  if (root && typeof root === "object") {
    root.ApexPredictions = ApexPredictions;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexPredictions;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
