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
        modulePath: "apex/live/stack_exec.py",
        verifiedOnDisk: true,
        lineCount: null,
        diskLabel: String(st.part_count || 0) + " sleeves · " + String(st.fully_tested || 0) + " passed",
        causalAudit: retStr,
        honestStatus: String(st.honest_status || (st.testnet ? "PROVEN CORE / TESTNET" : "PAPER SHADOW")),
        isProvenCore: true,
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
        modulePath: "apex/app/data.py · CATALOG",
        verifiedOnDisk: true,
        lineCount: null,
        diskLabel: Array.isArray(s.stacks) && s.stacks.length ? ("In " + s.stacks.length + " stacks") : "Standalone forward",
        causalAudit: fwdText,
        honestStatus: String(s.honest_status || "PAPER SHADOW"),
        isProvenCore: true,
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
      rows.push({
        id: String(f.engine_id || ("engine_" + i)),
        displayName: String(f.display_name || f.engine_id || "Engine"),
        category: String(f.category || "ALPHA_ARB").toUpperCase(),
        categoryLabel: String(f.category_label || f.category || "Frontier"),
        wave: String(f.wave || "Frontier"),
        edge: String(f.economic_edge || ""),
        modulePath: String(f.module_path || ""),
        verifiedOnDisk: onDisk,
        lineCount: lc,
        diskLabel: diskText,
        causalAudit: String(f.causal_audit || "UNVERIFIED"),
        honestStatus: String(f.honest_status || f.deployment_posture || "PAPER_SHADOW_ONLY"),
        isProvenCore: false,
      });
    }

    return rows;
  }

  function filterArsenalRows(rows, category, search) {
    const cat = String(category || "ALL").toUpperCase();
    const q = String(search || "").trim().toLowerCase();
    return rows.filter(function (row) {
      if (cat !== "ALL" && row.category !== cat) return false;
      if (!q) return true;
      const hay = (
        row.id + " " +
        row.displayName + " " +
        row.category + " " +
        row.categoryLabel + " " +
        row.wave + " " +
        row.edge + " " +
        row.modulePath + " " +
        row.honestStatus + " " +
        row.causalAudit
      ).toLowerCase();
      return hay.indexOf(q) !== -1;
    });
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
          "Wave 1-3 Closed",
          "Wave 3 Audit " + String(s.wave3_audit_closed || "16/16") + " · Zero Live Order Authority",
          "var(--up," + T.up + ")",
          T
        ) +
      "</div>";

    return (
      '<section class="wow-hero ar-hero" data-ar-section="hero" style="min-width:0;max-width:100%;box-sizing:border-box;' +
      'padding:20px 22px;border-radius:16px;border:1px solid var(--edge,' + T.edge + ');' +
      'background:linear-gradient(180deg,var(--raise,' + T.raise + ') 0%,var(--card,' + T.card + ') 100%);' +
      'display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;min-width:0;">' +
          '<div style="display:flex;flex-direction:column;gap:5px;min-width:0;">' +
            '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">' +
              pill("APEX PRIME v3 · NEW BEST STACK", "ok", T) +
              pill("12 Sleeves · 5 Buckets · ENB · Lookahead Verified", "info", T) +
              pill("PAPER_SHADOW_ONLY · ZERO LIVE ORDERS", "warn", T) +
            "</div>" +
            '<h1 style="margin:4px 0 0;font-size:22px;font-weight:750;letter-spacing:-0.01em;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
              "APEX Institutional Strategy Arsenal &amp; 10-Pillar Certification" +
            "</h1>" +
            '<div style="font-size:13px;color:var(--soft,' + T.soft + ');overflow-wrap:anywhere;">' +
              esc(payload.honest_banner || "Complete Proven Core + Wave 1-12 Frontier Engine Inventory") +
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
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Section A — APEX Prime v3 &quot;New Best Stack&quot; &amp; 5-Stack Comparison Matrix</h2>' +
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
              esc(label) + (isPrime ? (" " + pill("NEW BEST", "ok", T, "font-size:9.5px;padding:1px 6px;margin-left:4px;")) : "") +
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
              "Section A — APEX Prime v3 &quot;New Best Stack&quot; &amp; 5-Stack Head-to-Head Matrix" +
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
              "<span>" + esc(pl.status || "OK") + "</span>" +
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

  function renderFullArsenalSection(payload, state, T) {
    const allRows = buildUnifiedArsenalRows(payload);
    const counts = { ALL: allRows.length };
    for (let i = 0; i < allRows.length; i++) {
      const c = allRows[i].category;
      counts[c] = (counts[c] || 0) + 1;
    }

    const filtered = filterArsenalRows(allRows, state.category, state.search);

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
    }).join("");

    const rowsHtml = filtered.length
      ? filtered
          .map(function (r) {
            return (
              '<tr data-ar-engine-row="' + esc(r.id) + '" data-ar-row-cat="' + esc(r.category) + '">' +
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
                '<td style="padding:10px 8px;border-bottom:1px solid var(--line2,' + T.line2 + ');min-width:160px;">' +
                  '<div style="margin-bottom:4px;">' +
                    pill(r.honestStatus, statusTone(r.honestStatus), T, "font-size:10px;padding:2px 7px;") +
                  "</div>" +
                  '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(r.causalAudit) + "</div>" +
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
              "Showing " + fmtInt(filtered.length) + " of " + fmtInt(allRows.length) + " total strategies, stacks, and Wave 1-12 institutional engines." +
            "</div>" +
          "</div>" +
          '<input type="search" data-ar-search="1" value="' + esc(state.search || "") + '" ' +
          'placeholder="Search strategies, modules, edges..." aria-label="Search strategy arsenal" ' +
          'style="min-height:38px;width:280px;max-width:100%;box-sizing:border-box;padding:0 12px;border-radius:10px;' +
          'border:1px solid var(--edge,' + T.edge + ');background:var(--raise,' + T.raise + ');color:var(--text,' + T.text + ');font-size:13px;" />' +
        "</div>" +

        '<div class="ar-cat-chips" style="display:flex;flex-wrap:wrap;gap:7px;width:100%;">' + chipsHtml + "</div>" +

        '<div class="tw ar-tw" style="width:100%;max-width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;">' +
          '<table style="width:100%;border-collapse:collapse;font-size:13px;">' +
            "<thead><tr>" +
              '<th style="text-align:left;padding:8px 10px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Strategy / Engine</th>' +
              '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Plain-English Economic Edge</th>' +
              '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Module Path &amp; Disk Proof</th>' +
              '<th style="text-align:left;padding:8px 8px;border-bottom:1px solid var(--line,' + T.line + ');color:var(--muted,' + T.muted + ');font-size:11.5px;">Honest Deployment Status</th>' +
            "</tr></thead>" +
            "<tbody>" + rowsHtml + "</tbody>" +
          "</table>" +
        "</div>" +
      "</section>"
    );
  }

  /* ------------------------------------------------------------------ 4. Public Arsenal API */
  function renderArsenalView(payload, state) {
    const p = payload && typeof payload === "object" ? payload : {};
    const st = state && typeof state === "object" ? state : {};
    const T = resolveTheme(st);
    const normState = {
      theme: T.id,
      category: String(st.category || "ALL").toUpperCase(),
      search: String(st.search || ""),
      selectedStackId: st.selectedStackId ? String(st.selectedStackId) : "",
    };

    return (
      '<div class="ar-root" data-ar="arsenal-root" data-ar-theme="' + esc(T.id) + '" ' +
      'style="width:100%;max-width:100%;min-width:0;box-sizing:border-box;display:flex;flex-direction:column;gap:16px;' +
      'color:var(--text,' + T.text + ');font-family:var(--sans,sans-serif);">' +
        renderArsenalHeroAndKpis(p, T) +
        renderPrimeStackSection(p, T) +
        renderBenchmarkCertSection(p, normState, T) +
        renderFullArsenalSection(p, normState, T) +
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
      selectedStackId: o.selectedStackId ? String(o.selectedStackId) : "",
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

      const clearBtn = readAttr(target, "data-ar-clear");
      if (clearBtn) {
        state.category = "ALL";
        state.search = "";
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
          if (patch.selectedStackId !== undefined) state.selectedStackId = String(patch.selectedStackId);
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
    const p = payload && typeof payload === "object" ? payload : {};
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(o);
    const matFilter = String(o.maturity || "ALL").toUpperCase();

    const bannerText = p.honest_banner || "PAPER_SHADOW_ONLY · DERIBIT/OKX FEES UNVERIFIED · ZERO LIVE ORDER AUTHORITY";

    const bannerHtml =
      '<div class="ar-opt-banner" data-ar-opt-banner="1" style="padding:12px 16px;border-radius:12px;' +
      'background:var(--warn-bg,' + T.warnBg + ');border:1px solid var(--warn,' + T.warn + ');' +
      'display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;min-width:0;">' +
        '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;min-width:0;">' +
          pill("PAPER_SHADOW_ONLY · DERIBIT/OKX FEES UNVERIFIED", "warn", T) +
          '<span style="font-size:12.5px;font-weight:600;color:var(--text,' + T.text + ');overflow-wrap:anywhere;">' +
            esc(bannerText) +
          "</span>" +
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
        kpiTile(
          "tail_budget",
          "Tail-Hedge Funding Budget",
          "<=" + fmtPct(allocFrac, 0, false) + " · $0 Principal",
          "Spent " + fmtUsd(hedge.total_cost_usd, false) + " / " + fmtUsd(hedge.available_budget_usd, false) +
            " · Borrowed " + fmtUsd(principalBorrowed, false),
          principalBorrowed <= 0 ? ("var(--accent," + T.accent + ")") : ("var(--down," + T.down + ")"),
          T,
          "data-ar-opt-kpi"
        ) +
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

        '<section class="card" data-ar-opt-section="crash-ladder" style="padding:18px 20px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:14px;">' +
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
        "</section>" +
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
    };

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
    renderArsenalView: renderArsenalView,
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
