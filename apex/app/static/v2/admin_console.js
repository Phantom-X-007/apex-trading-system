/* APEX Owner-Only Super-Admin Control Plane & Multi-Tenant Licensee Console (window.ApexAdminConsole).
   Stripe x Linear x Palantir executive density.
   Strict security invariants:
     - 100% CSP 'self' compliant: ZERO external URLs and CDNs, same-origin seat actions through the app shell,
       ZERO inline scripts, ZERO inline DOM event handler attributes, ZERO dynamic eval/Function.
     - Full HTML entity escaping via esc() on every interpolated string + strict hex color validation.
     - Fail-closed rendering when payload.owner_only !== true.
     - The registry inspector is read-only. Seat mutations require an explicit owner action.
     - Works identically in modern browsers and headless Node VM. */
(function (root) {
  "use strict";

  const HEX_COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i;
  const OWNER_BANNER_TEXT = "OWNER-ONLY CONTROL PLANE · 403 LOCKED TO ALL LICENSEES";
  const MOUNT_REGISTRY = new WeakMap();

  const THEME_PRESETS = Object.freeze({
    "apex-ember": Object.freeze({
      id: "apex-ember",
      label: "APEX Ember",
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
      accent: "#ff6a2b",
      up: "#34d399",
      down: "#fb7185",
      warn: "#ffc65c",
      info: "#7dd3fc",
      danger: "#ff5c72",
      halt: "#c084fc",
      okBg: "#0d2a20",
      warnBg: "#2e220c",
      badBg: "#2e1017",
      infoBg: "#0e2238",
      mutedBg: "#171c26",
    }),
    "obsidian-acid": Object.freeze({
      id: "obsidian-acid",
      label: "Obsidian Acid",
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
      accent: "#d6fb3e",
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
      label: "Bloomberg Amber",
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
      accent: "#ff9f1c",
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
      label: "Institutional Slate",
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
      accent: "#d4af37",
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
      label: "Midnight Cyan",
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
      accent: "#22d3ee",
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

  const TIER_CHIPS = Object.freeze([
    { id: "ALL", label: "All" },
    { id: "HEDGE_FUND", label: "Hedge Fund" },
    { id: "FAMILY_OFFICE", label: "Family Office" },
    { id: "EXCHANGE_PARTNER", label: "Exchange" },
    { id: "PRO_TRADER", label: "Pro" },
    { id: "TRIAL_14D", label: "Trial" },
    { id: "PROPRIETARY_DESK", label: "Prop Desk" },
  ]);

  const STATUS_CHIPS = Object.freeze([
    { id: "ALL", label: "All Status" },
    { id: "ACTIVE", label: "Active" },
    { id: "TRIAL", label: "Trial" },
    { id: "SUSPENDED", label: "Suspended" },
    { id: "REVOKED", label: "Revoked" },
  ]);

  const MODULE_LABELS = Object.freeze({
    terminal: "Terminal",
    cockpit: "Cockpit",
    sim_studio: "Sim Studio",
    war_room: "War Room",
    ddq_export: "DDQ Export",
    ccxt_110: "CCXT 110",
    intafaced_mm: "Intafaced MM",
    market_surveillance: "Surveillance",
    flashloan_sim: "Flashloan Sim",
    alpha_factory: "Alpha Factory",
    zk_solvency: "ZK Solvency",
  });

  /* Inline geometric SVG glyphs (zero external icons/URLs) */
  const ICONS = Object.freeze({
    shield:
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    lock:
      '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>',
    check:
      '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<polyline points="20 6 9 17 4 12"/></svg>',
    alert:
      '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/>' +
      '<line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
    chain:
      '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/>' +
      '<path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>',
  });

  /* ------------------------------------------------------------------ Utilities & Sanitization */
  function esc(value) {
    return String(value === null || value === undefined ? "" : value).replace(
      /[&<>"']/g,
      function (ch) {
        if (ch === "&") return "&amp;";
        if (ch === "<") return "&lt;";
        if (ch === ">") return "&gt;";
        if (ch === '"') return "&quot;";
        return "&#39;";
      }
    );
  }

  function safeHex(val, fallback) {
    const s = String(val || "").trim();
    return HEX_COLOR_RE.test(s) ? s.toLowerCase() : fallback;
  }

  function toFinite(val, fallback) {
    if (typeof val === "boolean" || val === null || val === undefined || val === "") return fallback;
    const n = Number(val);
    return Number.isFinite(n) ? n : fallback;
  }

  function clamp(v, lo, hi) {
    return Math.min(hi, Math.max(lo, v));
  }

  function fmtUsd(val, exactStr) {
    const n = toFinite(exactStr !== undefined && exactStr !== null ? exactStr : val, NaN);
    if (!Number.isFinite(n)) return "--";
    const sign = n < 0 ? "-" : "";
    return (
      sign +
      "$" +
      Math.abs(n).toLocaleString("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })
    );
  }

  function fmtUsdCompact(val, exactStr) {
    const n = toFinite(exactStr !== undefined && exactStr !== null ? exactStr : val, NaN);
    if (!Number.isFinite(n)) return "--";
    const sign = n < 0 ? "-" : "";
    const abs = Math.abs(n);
    const hasCents = Math.abs(abs - Math.round(abs)) > 1e-6;
    return (
      sign +
      "$" +
      abs.toLocaleString("en-US", {
        minimumFractionDigits: hasCents ? 2 : 0,
        maximumFractionDigits: hasCents ? 2 : 0,
      })
    );
  }

  function fmtInt(val) {
    const n = toFinite(val, NaN);
    if (!Number.isFinite(n)) return "0";
    return Math.round(n).toLocaleString("en-US");
  }

  function fmtShortTs(iso) {
    const s = String(iso || "").trim();
    if (!s) return "--";
    return s.replace("T", " ").replace("Z", " UTC");
  }

  function resolveTheme(opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const key = String(o.theme || "obsidian-acid").trim().toLowerCase();
    return THEME_PRESETS[key] || THEME_PRESETS["obsidian-acid"];
  }

  function statusTone(status) {
    const s = String(status || "").toUpperCase();
    if (s === "ACTIVE" || s === "ONLINE") return "ok";
    if (s === "TRIAL" || s === "IDLE" || s === "RATE_LIMITED") return "warn";
    if (s === "SUSPENDED" || s === "REVOKED" || s === "LOCKED") return "bad";
    return "";
  }

  function roleTone(role) {
    const r = String(role || "").toUpperCase();
    if (r === "SUPER_ADMIN") return "ok";
    if (r === "LICENSED_TENANT_ADMIN") return "info";
    if (r === "LICENSED_PRO_TRADER") return "";
    if (r === "LP_READ_ONLY_VIEWER") return "warn";
    return "";
  }

  function healthTone(score, T) {
    const n = toFinite(score, 0);
    if (n >= 85) return { cls: "ok", color: "var(--up," + T.up + ")" };
    if (n >= 65) return { cls: "warn", color: "var(--warn," + T.warn + ")" };
    return { cls: "bad", color: "var(--down," + T.down + ")" };
  }

  /* ------------------------------------------------------------------ Pure Filter Helper */
  function filterTenants(tenants, state) {
    const list = Array.isArray(tenants) ? tenants : [];
    const st = state && typeof state === "object" ? state : {};
    const q = String(st.search || "").trim().toLowerCase();
    const tierF = String(st.tierFilter || "ALL").trim().toUpperCase();
    const statusF = String(st.statusFilter || "ALL").trim().toUpperCase();

    return list.filter(function (t) {
      if (!t || typeof t !== "object") return false;
      if (tierF && tierF !== "ALL" && String(t.tier || "").toUpperCase() !== tierF) {
        return false;
      }
      if (statusF && statusF !== "ALL" && String(t.status || "").toUpperCase() !== statusF) {
        return false;
      }
      if (q) {
        const hay = [
          t.firm_name,
          t.tenant_id,
          t.tier,
          t.tier_label,
          t.status,
          t.region,
          t.theme_id,
          Array.isArray(t.entitled_modules) ? t.entitled_modules.join(" ") : "",
        ]
          .join(" ")
          .toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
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

  function canManageSeats(opts) {
    return Boolean(opts && opts.role === "owner" && !fosFirewalled(opts));
  }

  function isCommercialSeat(seat) {
    return seat.role === "licensed" || seat.edition === "terminal";
  }

  function renderCommercialSeatManagerHtml(state, opts) {
    if (!canManageSeats(opts)) return "";
    const s = state || {};
    const team = s.seatRole === "viewer";
    const disabled = s.busy ? " disabled" : "";
    const rows = (Array.isArray(s.links) ? s.links : []).filter(function (seat) {
      return seat && typeof seat.id === "string" && seat.id;
    }).map(function (seat) {
      const badge = isCommercialSeat(seat)
        ? '<span class="pill info">COMMERCIAL TERMINAL</span>'
        : '<span class="pill">TEAM VIEWER</span>';
      return '<li style="display:flex;align-items:center;flex-wrap:wrap;gap:8px;padding:8px 0;border-top:1px solid var(--line);">' +
        '<strong style="overflow-wrap:anywhere;">' + esc(seat.name || "Unnamed seat") + '</strong>' + badge +
        '<button type="button" class="ghost small" style="margin-inline-start:auto;" aria-label="Revoke ' + esc(seat.name || "seat") +
        '" data-acp-seat-revoke="' + esc(seat.id) + '"' + disabled + '>Revoke</button></li>';
    }).join("");
    return '<section class="card" data-acp-seat-manager aria-labelledby="acp-seat-title" style="min-width:0;">' +
      '<h2 id="acp-seat-title">Commercial APEX TERMINAL Seat Manager</h2>' +
      '<div class="banner" style="margin-block:10px 14px;overflow-wrap:anywhere;">' +
      '<strong>IP Firewall Contract</strong><div class="small soft">' +
      '7 public routes only · keep-list scrubbed · read-only 403 on all POSTs · zero alpha/MM/fusion/ledger keys</div></div>' +
      '<form data-acp-seat-form="1" autocomplete="off" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,175px),1fr));gap:10px;align-items:end;">' +
      '<label for="acp-seat-name">Seat name<input id="acp-seat-name" class="field" name="name" required maxlength="40" value="' + esc(s.name) +
      '" style="display:block;width:100%;min-width:0;"></label>' +
      '<label for="acp-seat-role">Seat role<select id="acp-seat-role" class="field" name="role" style="display:block;width:100%;min-width:0;">' +
      '<option value="licensed"' + (team ? "" : " selected") + '>APEX TERMINAL</option>' +
      '<option value="viewer"' + (team ? " selected" : "") + '>Team Read-Only</option></select></label>' +
      '<label for="acp-seat-host">Public Terminal hostname <span class="small muted">(optional)</span>' +
      '<input id="acp-seat-host" class="field" name="host" maxlength="253" spellcheck="false" value="' + esc(s.host) +
      '" style="display:block;width:100%;min-width:0;"></label>' +
      '<button type="submit" class="primary" style="white-space:normal;"' + disabled + '>' +
      (team ? "Issue Team Viewer Link" : "Issue Commercial Terminal Seat") + '</button></form>' +
      '<p class="small soft" role="status">' + esc(s.message || s.listStatus) + '</p>' +
      (s.seatUrl ? '<div class="toolbar"><label for="acp-issued-seat-url">Issued seat URL</label>' +
        '<input id="acp-issued-seat-url" class="field mono" style="flex:1;min-width:0;" readonly value="' + esc(s.seatUrl) + '">' +
        '<button type="button" class="ghost" data-copy="' + esc(s.seatUrl) + '" data-copy-what="Seat URL">Copy seat URL</button></div>' : "") +
      '<h3>Existing seat links</h3>' +
      (rows ? '<ul style="padding:0;margin:0;list-style:none;">' + rows + '</ul>'
        : s.listStatus ? "" : '<p class="small muted">No active links.</p>') +
      '</section>';
  }

  function issuedSeatUrl(raw, role, host) {
    try {
      const url = new URL(raw);
      const token = url.searchParams.get("t");
      if (url.protocol !== "https:" || url.username || url.password || !/^[A-Za-z0-9_-]+$/.test(token || "")) return "";
      if (role === "licensed" && host) {
        url.hostname = host;
        url.port = "";
      }
      url.pathname = "/v2/";
      url.search = "";
      url.searchParams.set("t", token);
      url.hash = role === "licensed" ? "/licensed" : "";
      return url.href;
    } catch (_) {
      return "";
    }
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

  /* ------------------------------------------------------------------ 3-Second Executive Control-Plane Strip (Wave 40-C)
     Owner-only: rendered only after the owner_only gate passes. Shows counts and a 12-char chain head, never secrets. */
  function renderAdminStrip(p, T) {
    const k = p.kpis && typeof p.kpis === "object" ? p.kpis : p;
    const cls = fosClassify(p);
    const active = Math.max(0, Math.round(toFinite(k.active_tenants, 0)));
    const trial = Math.max(0, Math.round(toFinite(k.trial_tenants, 0)));
    const prop = Math.max(0, Math.round(toFinite(k.proprietary_desks, 0)));
    const suspended = Math.max(0, Math.round(toFinite(k.suspended_tenants, 0)));
    const seatsUsed = Math.max(0, Math.round(toFinite(k.active_seats_used, 0)));
    const seatsCap = Math.max(0, Math.round(toFinite(k.active_seats_capacity, 0)));
    const mrr = fmtUsdCompact(k.total_mrr_usd, k.total_mrr_usd_exact);
    const arr = fmtUsdCompact(k.total_arr_usd, k.total_arr_usd_exact);
    const anomalyReported = Number.isFinite(toFinite(k.security_anomaly_count, NaN)) || Array.isArray(p.security_anomalies);
    const anomalies = Math.max(0, Math.round(toFinite(k.security_anomaly_count, Array.isArray(p.security_anomalies) ? p.security_anomalies.length : 0)));
    const chainOk = p.audit_chain_verified === true;
    const chainFailed = p.audit_chain_verified === false;
    const auditLen = Array.isArray(p.audit_chain) ? p.audit_chain.length : 0;
    const head = String(p.audit_chain_head_hash || "").slice(0, 12) || "000000000000";
    const hasData = Object.keys(k === p ? {} : k).length > 0 || (Array.isArray(p.tenants) && p.tenants.length > 0);

    /* A demo sample never reads as a live alarm, and missing telemetry is "not reported", never a verdict. */
    const postureTone = !anomalyReported ? "muted" : anomalies === 0 ? "ok" : cls.simulated ? "warn" : anomalies >= 3 ? "crit" : "warn";
    const chainTone = chainOk ? "ok" : chainFailed ? (cls.simulated ? "warn" : "crit") : "muted";
    const chainValue = chainOk ? "VERIFIED" : chainFailed ? (cls.simulated ? "UNVERIFIED SAMPLE" : "TAMPER ALERT") : "NOT REPORTED";

    const kpis =
      fosKpi(
        "Active licensees",
        String(active),
        trial + " trial · " + prop + " prop desks · " + suspended + " suspended",
        active > 0 ? "ok" : "muted",
        "licensees"
      ) +
      fosKpi(
        "Commercial MRR / seats",
        mrr,
        "ARR " + arr + " · seats " + seatsUsed + " / " + seatsCap,
        mrr === "--" ? "muted" : "ok",
        "mrr-seats"
      ) +
      fosKpi(
        "Control-plane posture",
        !anomalyReported ? "NOT REPORTED" : anomalies === 0 ? "HARDENED" : anomalies + (anomalies === 1 ? " ANOMALY" : " ANOMALIES"),
        "403-locked to licensees · zero raw secrets · salted fingerprints",
        postureTone,
        "posture"
      ) +
      fosKpi(
        "Audit chain integrity",
        chainValue,
        "SHA-256 head " + head + " · " + auditLen + " entries",
        chainTone,
        "audit-chain"
      );
    const pills =
      fosStatePill(cls, hasData) +
      fosPill("OWNER ONLY", "accent") +
      (anomalyReported ? fosPill(anomalies === 0 ? "NO ANOMALIES" : anomalies + " TO REVIEW", anomalies === 0 ? "ok" : "warn") : "");
    return fosStrip(
      "admin",
      "Control plane at a glance",
      pills,
      kpis,
      "Owner-only multi-tenant registry. Read-only inspector: no secrets, no silent mutations."
    );
  }

  /* ------------------------------------------------------------------ Section Renderers */
  function renderLockedAccessPanel(T) {
    return (
      '<section class="acp-root acp-locked wow-hero" data-acp="access-denied" aria-label="Super-Admin Access Denied" ' +
      'style="padding:28px;border-radius:14px;border:1px solid var(--danger,' + T.danger + ');background:var(--bad-bg,' + T.badBg + ');color:var(--text,' + T.text + ');">' +
        '<div style="display:flex;align-items:center;gap:10px;color:var(--down,' + T.down + ');font-weight:800;letter-spacing:0.08em;font-size:13px;">' +
          ICONS.lock + '<span>HTTP 403 · SUPER_ADMIN_ONLY · ACCESS LOCKED</span>' +
        '</div>' +
        '<p style="margin:10px 0 0;color:var(--text2,' + T.text2 + ');font-size:14px;line-height:1.5;">' +
          'The APEX Multi-Tenant Super-Admin Control Plane requires verified Owner authentication (<code>owner_only=true</code>). ' +
          'Licensed tenant admins, pro traders, and read-only LP viewers are fail-closed blocked.' +
        '</p>' +
      '</section>'
    );
  }

  function renderHeaderBanner(p, T) {
    const isDemo = p.mode === "DEMO_PREVIEW_SAMPLE" || Boolean(p.is_demo_sample);
    const modePillCls = isDemo ? "pill warn" : "pill ok";
    const modeLabel = isDemo ? "DEMO PREVIEW SAMPLE" : "LIVE REGISTRY";
    const chainOk = Boolean(p.audit_chain_verified);
    const chainPillCls = chainOk ? "pill ok" : "pill bad";
    const chainText = chainOk ? "SHA-256 VERIFIED" : "AUDIT CHAIN TAMPER ALERT";
    const headShort = esc(String(p.audit_chain_head_hash || "").slice(0, 12) || "000000000000");
    const genAt = esc(fmtShortTs(p.generated_at));
    const bannerDesc = esc(
      p.demo_banner ||
      (isDemo
        ? "Representative multi-tenant demo preview. Zero real client credentials or mainnet state accessed."
        : "Owner-only multi-tenant commercial control plane. Zero raw secrets stored.")
    );

    return (
      '<header class="acp-banner" data-acp="security-banner" ' +
      'style="display:flex;flex-direction:column;gap:12px;padding:18px 20px;border-radius:14px;' +
      'background:var(--card,' + T.card + ');border:1px solid var(--edge,' + T.edge + ');">' +
        '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;">' +
          '<div style="display:flex;flex-direction:column;gap:5px;min-width:0;">' +
            '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
              '<span class="pill bad" data-acp="owner-lock-seal" ' +
              'style="border:1px solid var(--danger,' + T.danger + ');letter-spacing:0.06em;font-size:11px;font-weight:800;">' +
                ICONS.lock + ' ' + esc(OWNER_BANNER_TEXT) +
              '</span>' +
              '<span class="' + modePillCls + '" data-acp="registry-mode-badge">' + esc(modeLabel) + '</span>' +
            '</div>' +
            '<h1 style="margin:2px 0 0;font-family:var(--num,sans-serif);font-size:24px;font-weight:700;letter-spacing:-0.01em;color:var(--text,' + T.text + ');">' +
              'APEX Super-Admin Control Plane' +
            '</h1>' +
          '</div>' +
          '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">' +
            '<span class="' + chainPillCls + '" data-acp="audit-integrity-seal" ' +
            'style="font-family:var(--mono,monospace);font-size:11.5px;">' +
              (chainOk ? ICONS.shield : ICONS.alert) + ' ' + esc(chainText) + ' · ' + headShort +
            '</span>' +
            '<span class="pill" style="font-family:var(--mono,monospace);font-size:11px;">' +
              'Snapshot ' + genAt +
            '</span>' +
          '</div>' +
        '</div>' +
        '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;' +
        'padding:9px 12px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');' +
        'font-size:12.5px;color:var(--soft,' + T.soft + ');">' +
          '<span>' + bannerDesc + '</span>' +
          '<span style="font-family:var(--mono,monospace);font-size:11px;color:var(--muted,' + T.muted + ');">' +
            'Zero Raw Keys · Salted 16-Hex Fingerprints · Non-Custodial' +
          '</span>' +
        '</div>' +
      '</header>'
    );
  }

  function renderKpiHeroStrip(p, T) {
    const k = p.kpis && typeof p.kpis === "object" ? p.kpis : p;
    const mrrText = fmtUsd(k.total_mrr_usd, k.total_mrr_usd_exact);
    const arrText = fmtUsd(k.total_arr_usd, k.total_arr_usd_exact);
    const pipeText = fmtUsdCompact(k.trial_pipeline_mrr_usd, k.trial_pipeline_mrr_usd_exact);
    const activeTenants = toFinite(k.active_tenants, 0);
    const trialTenants = toFinite(k.trial_tenants, 0);
    const propDesks = toFinite(k.proprietary_desks, 0);
    const suspendedTenants = toFinite(k.suspended_tenants, 0);
    const seatsUsed = toFinite(k.active_seats_used, 0);
    const seatsCap = toFinite(k.active_seats_capacity, 0);
    const seatPct = clamp(toFinite(k.seat_utilization_pct, 0), 0, 100);
    const actions24h = toFinite(k.actions_24h, 0);
    const exports24h = toFinite(k.exports_24h, 0);
    const anomalies = toFinite(k.security_anomaly_count, 0);
    const churnRisk = toFinite(k.churn_risk_count, 0);

    const anomColor =
      anomalies === 0
        ? "var(--up," + T.up + ")"
        : (anomalies >= 3 ? "var(--danger," + T.danger + ")" : "var(--warn," + T.warn + ")");
    const anomBorder =
      anomalies === 0
        ? "var(--line," + T.line + ")"
        : (anomalies >= 3 ? "var(--danger," + T.danger + ")" : "var(--warn," + T.warn + ")");
    const seatBarColor =
      seatPct >= 90
        ? "var(--warn," + T.warn + ")"
        : "var(--acid," + T.acid + ")";

    const tiles = [
      {
        id: "mrr",
        label: "Monthly Recurring Revenue",
        value: mrrText,
        valueColor: "var(--up," + T.up + ")",
        note: "Trial pipeline: +" + pipeText + "/mo · Exact Decimal",
        border: "var(--edge," + T.edge + ")",
      },
      {
        id: "arr",
        label: "Annualized Run-Rate (ARR)",
        value: arrText,
        valueColor: "var(--text," + T.text + ")",
        note: "Active commercial contracts (12x MRR)",
        border: "var(--line," + T.line + ")",
      },
      {
        id: "tenants",
        label: "Active Licensed Tenants",
        value: fmtInt(activeTenants) + " Paid",
        valueColor: "var(--text," + T.text + ")",
        note: fmtInt(trialTenants) + " Trial · " + fmtInt(propDesks) + " Prop Desk · " + fmtInt(suspendedTenants) + " Suspended",
        border: "var(--line," + T.line + ")",
      },
      {
        id: "seats",
        label: "Active Seats (Used / Cap)",
        value: fmtInt(seatsUsed) + " / " + fmtInt(seatsCap),
        valueColor: "var(--info," + T.info + ")",
        note: seatPct.toFixed(1) + "% seat utilization across active orgs",
        border: "var(--line," + T.line + ")",
        barPct: seatPct,
        barColor: seatBarColor,
      },
      {
        id: "actions",
        label: "24h Tracked User Actions",
        value: fmtInt(actions24h),
        valueColor: "var(--text," + T.text + ")",
        note: fmtInt(exports24h) + " Tearsheet & DDQ exports (24h)",
        border: "var(--line," + T.line + ")",
      },
      {
        id: "anomalies",
        label: "Security Anomalies",
        value: fmtInt(anomalies),
        valueColor: anomColor,
        note:
          (anomalies === 0 ? "Zero 403/429 alerts" : "403/429 guardrails triggered") +
          " · " + fmtInt(churnRisk) + " churn risk",
        border: anomBorder,
      },
    ];

    return (
      '<section class="acp-kpis" data-acp="kpi-strip" aria-label="Executive Commercial KPIs" ' +
      'style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;">' +
        tiles
          .map(function (tile) {
            return (
              '<article class="card kpi acp-kpi-tile" data-acp-kpi="' + esc(tile.id) + '" ' +
              'style="padding:16px 18px;border-radius:14px;background:var(--card,' + T.card + ');' +
              'border:1px solid ' + tile.border + ';display:flex;flex-direction:column;gap:6px;">' +
                '<div class="lbl" style="font-size:11px;letter-spacing:0.08em;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;">' +
                  esc(tile.label) +
                '</div>' +
                '<div class="big num" style="font-family:var(--num,sans-serif);font-size:26px;font-weight:700;line-height:1.15;color:' + tile.valueColor + ';">' +
                  esc(tile.value) +
                '</div>' +
                (tile.barPct !== undefined
                  ? '<div class="bar" role="progressbar" aria-valuenow="' + tile.barPct.toFixed(1) + '" aria-valuemin="0" aria-valuemax="100" ' +
                    'style="height:5px;border-radius:3px;background:var(--line,' + T.line + ');overflow:hidden;margin:2px 0;">' +
                      '<i style="display:block;height:5px;width:' + tile.barPct.toFixed(1) + '%;background:' + tile.barColor + ';"></i>' +
                    '</div>'
                  : "") +
                '<div class="note" style="font-size:12px;color:var(--soft,' + T.soft + ');">' +
                  esc(tile.note) +
                '</div>' +
              '</article>'
            );
          })
          .join("") +
      '</section>'
    );
  }

  function renderTierBreakdownStrip(p, T) {
    const tiers = Array.isArray(p.tier_breakdown) ? p.tier_breakdown : [];
    if (!tiers.length) return "";
    return (
      '<section class="acp-tier-mix" data-acp="tier-breakdown" aria-label="Commercial Tier Breakdown" ' +
      'style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;">' +
        tiers
          .map(function (b) {
            const share = clamp(toFinite(b.mrr_share_pct, 0), 0, 100);
            const mrrDisp = b.is_internal ? "Internal ($0)" : fmtUsdCompact(b.mrr_usd, b.mrr_usd_exact) + "/mo";
            return (
              '<div style="padding:11px 13px;border-radius:10px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:4px;">' +
                '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">' +
                  '<span style="font-size:11.5px;font-weight:700;color:var(--text2,' + T.text2 + ');">' + esc(b.short_label || b.label || b.tier_id) + '</span>' +
                  '<span class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' + fmtInt(b.tenant_count) + ' org</span>' +
                '</div>' +
                '<div class="num" style="font-size:15px;font-weight:700;color:var(--text,' + T.text + ');">' + esc(mrrDisp) + '</div>' +
                '<div style="font-size:11px;color:var(--muted,' + T.muted + ');">' +
                  fmtInt(b.seats_used) + '/' + fmtInt(b.seats_capacity) + ' seats' +
                  (b.is_internal ? '' : (' · ' + share.toFixed(1) + '% MRR')) +
                '</div>' +
              '</div>'
            );
          })
          .join("") +
      '</section>'
    );
  }

  function renderTenantInspector(tenant, T) {
    if (!tenant) {
      return (
        '<aside class="card acp-inspector" data-acp="tenant-inspector" aria-label="Tenant Detail Inspector" ' +
        'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');">' +
          '<div style="font-size:13px;color:var(--muted,' + T.muted + ');">Select any organization row to inspect seats, active users, white-label theme, and read-only CLI reference.</div>' +
        '</aside>'
      );
    }

    const accent = safeHex(tenant.theme_accent || tenant.brand_accent, T.accent);
    const themeBg = safeHex(tenant.theme_bg, T.bg);
    const hTone = healthTone(tenant.health_score, T);
    const mods = Array.isArray(tenant.entitled_modules) ? tenant.entitled_modules : [];
    const routes = Array.isArray(tenant.top_routes) ? tenant.top_routes : [];
    const flags = Array.isArray(tenant.risk_flags) ? tenant.risk_flags : [];
    const users = Array.isArray(tenant.users) ? tenant.users : [];
    const cliSnippet =
      tenant.cli_inspect_snippet ||
      ("python -m apex.app.admin_control_plane --inspect " + String(tenant.tenant_id || ""));

    const usersHtml = users.length
      ? users
          .map(function (u) {
            return (
              '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 9px;border-radius:8px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');font-size:12px;">' +
                '<div style="display:flex;flex-direction:column;gap:2px;min-width:0;">' +
                  '<span class="mono" style="color:var(--text,' + T.text + ');font-weight:600;">' + esc(u.masked_user_id) + '</span>' +
                  '<span style="font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(u.role) + ' · fp:' + esc(u.token_fingerprint) + '</span>' +
                '</div>' +
                '<div style="display:flex;align-items:center;gap:6px;flex:none;">' +
                  '<span class="pill" style="font-size:10.5px;">' + esc(u.active_workspace) + '</span>' +
                  '<span class="num" style="font-size:11.5px;color:var(--soft,' + T.soft + ');">' + fmtInt(u.requests_24h) + ' req</span>' +
                '</div>' +
              '</div>'
            );
          })
          .join("")
      : '<div style="font-size:12px;color:var(--muted,' + T.muted + ');">No tracked user sessions in the last 24 hours.</div>';

    return (
      '<aside class="card acp-inspector" data-acp="tenant-inspector" data-acp-selected-tenant="' + esc(tenant.tenant_id) + '" ' +
      'aria-label="Tenant Detail Inspector" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--edge,' + T.edge + ');display:flex;flex-direction:column;gap:14px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">' +
          '<div style="min-width:0;">' +
            '<div style="font-size:11px;letter-spacing:0.08em;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;">Tenant Detail Inspector</div>' +
            '<h3 style="margin:3px 0 2px;font-size:18px;font-weight:700;color:var(--text,' + T.text + ');word-break:break-word;">' + esc(tenant.firm_name) + '</h3>' +
            '<div class="mono" style="font-size:11.5px;color:var(--muted,' + T.muted + ');">' +
              esc(tenant.tenant_id) + ' · ' + esc(tenant.region || "global") +
            '</div>' +
          '</div>' +
          '<span class="pill ' + statusTone(tenant.status) + '">' + esc(tenant.status) + '</span>' +
        '</div>' +

        /* Metrics summary grid */
        '<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;">' +
          '<div style="padding:10px;border-radius:9px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');">' +
            '<div style="font-size:10.5px;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Active MRR / ARR</div>' +
            '<div class="num" style="font-size:14px;font-weight:700;color:var(--up,' + T.up + ');margin-top:2px;">' +
              esc(fmtUsdCompact(tenant.active_mrr_usd, tenant.active_mrr_usd_exact)) + ' / ' + esc(fmtUsdCompact(tenant.active_arr_usd, tenant.active_arr_usd_exact)) +
            '</div>' +
          '</div>' +
          '<div style="padding:10px;border-radius:9px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');">' +
            '<div style="font-size:10.5px;text-transform:uppercase;color:var(--muted,' + T.muted + ');">Health &amp; Last Active</div>' +
            '<div class="num" style="font-size:14px;font-weight:700;color:' + hTone.color + ';margin-top:2px;">' +
              fmtInt(tenant.health_score) + '/100' +
            '</div>' +
            '<div style="font-size:10.5px;color:var(--muted,' + T.muted + ');">' + esc(fmtShortTs(tenant.last_active_at)) + '</div>' +
          '</div>' +
        '</div>' +

        /* White-Label Brand Config */
        '<div style="padding:10px 12px;border-radius:9px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');display:flex;justify-content:space-between;align-items:center;gap:10px;">' +
          '<div>' +
            '<div style="font-size:10.5px;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;">White-Label Brand Theme</div>' +
            '<div style="font-size:13px;color:var(--text,' + T.text + ');font-weight:600;margin-top:2px;">' +
              esc(tenant.theme_label || tenant.theme_id) +
            '</div>' +
          '</div>' +
          '<div style="display:flex;align-items:center;gap:6px;">' +
            '<span style="width:14px;height:14px;border-radius:4px;background:' + themeBg + ';border:1px solid var(--edge,' + T.edge + ');display:inline-block;" aria-hidden="true"></span>' +
            '<span style="width:14px;height:14px;border-radius:50%;background:' + accent + ';display:inline-block;" aria-hidden="true"></span>' +
            '<code class="mono" style="font-size:11px;color:var(--soft,' + T.soft + ');">' + esc(accent) + '</code>' +
          '</div>' +
        '</div>' +

        /* Top Routes & Risk Flags */
        '<div>' +
          '<div style="font-size:11px;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;margin-bottom:6px;">Top Routes (24h)</div>' +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
            (routes.length
              ? routes.map(function (r) { return '<span class="pill" style="font-family:var(--mono,monospace);font-size:11px;">' + esc(r) + '</span>'; }).join("")
              : '<span style="font-size:12px;color:var(--muted,' + T.muted + ');">No recent route traffic</span>') +
          '</div>' +
        '</div>' +

        (flags.length
          ? '<div>' +
              '<div style="font-size:11px;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;margin-bottom:6px;">Governance &amp; Health Signals</div>' +
              '<div style="display:flex;flex-wrap:wrap;gap:6px;">' +
                flags.map(function (fl) {
                  const flCls = fl.indexOf("EXPANSION") !== -1 ? "pill info" : (fl.indexOf("WINDOW") !== -1 ? "pill warn" : "pill bad");
                  return '<span class="' + flCls + '" style="font-size:10.5px;">' + esc(fl) + '</span>';
                }).join("") +
              '</div>' +
            '</div>'
          : "") +

        /* Full Entitled Modules */
        '<div>' +
          '<div style="font-size:11px;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;margin-bottom:6px;">Entitled Modules (' + mods.length + ')</div>' +
          '<div style="display:flex;flex-wrap:wrap;gap:5px;">' +
            mods
              .map(function (m) {
                const lbl = MODULE_LABELS[m] || m;
                const hi = m === "intafaced_mm" || m === "market_surveillance" ? " info" : "";
                return '<span class="pill' + hi + '" style="font-size:11px;">' + esc(lbl) + '</span>';
              })
              .join("") +
          '</div>' +
        '</div>' +

        /* Tracked Users for Selected Tenant */
        '<div>' +
          '<div style="font-size:11px;text-transform:uppercase;color:var(--muted,' + T.muted + ');font-weight:700;margin-bottom:6px;">Tracked Users (' + users.length + ')</div>' +
          '<div style="display:flex;flex-direction:column;gap:6px;">' + usersHtml + '</div>' +
        '</div>' +

        /* Read-Only CLI Provisioning Snippet (never mutates live state from UI) */
        '<div style="padding:10px 12px;border-radius:10px;background:var(--bg,' + T.bg + ');border:1px solid var(--line,' + T.line + ');">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;margin-bottom:6px;">' +
            '<span style="font-size:10.5px;text-transform:uppercase;letter-spacing:0.06em;color:var(--warn,' + T.warn + ');font-weight:700;">Read-Only CLI Inspection Snippet</span>' +
            '<span style="font-size:10px;color:var(--muted,' + T.muted + ');">No Silent UI Mutations</span>' +
          '</div>' +
          '<pre class="block mono" style="margin:0;padding:8px;font-size:11.5px;white-space:pre-wrap;word-break:break-all;color:var(--text2,' + T.text2 + ');">' +
            esc(cliSnippet) +
          '</pre>' +
        '</div>' +
      '</aside>'
    );
  }

  function renderTenantManagementSection(p, state, T) {
    const allTenants = Array.isArray(p.tenants) ? p.tenants : [];
    const filtered = filterTenants(allTenants, state);

    let selected = null;
    if (state.selectedTenantId) {
      selected =
        filtered.find(function (t) { return t.tenant_id === state.selectedTenantId; }) ||
        allTenants.find(function (t) { return t.tenant_id === state.selectedTenantId; }) ||
        null;
    }
    if (!selected && filtered.length) selected = filtered[0];

    const tierChipsHtml = TIER_CHIPS.map(function (c) {
      const on = state.tierFilter === c.id;
      return (
        '<button type="button" class="acp-chip' + (on ? " on" : "") + '" ' +
        'data-acp-tier="' + esc(c.id) + '" aria-pressed="' + (on ? "true" : "false") + '" ' +
        'style="min-height:34px;padding:0 12px;border-radius:999px;font-size:12px;font-weight:600;cursor:pointer;' +
        'border:1px solid ' + (on ? ("var(--acid," + T.acid + ")") : ("var(--edge," + T.edge + ")")) + ';' +
        'background:' + (on ? ("var(--acid," + T.acid + ")") : "transparent") + ';' +
        'color:' + (on ? ("var(--bg," + T.bg + ")") : ("var(--soft," + T.soft + ")")) + ';">' +
          esc(c.label) +
        '</button>'
      );
    }).join("");

    const statusChipsHtml = STATUS_CHIPS.map(function (c) {
      const on = state.statusFilter === c.id;
      return (
        '<button type="button" class="acp-chip' + (on ? " on" : "") + '" ' +
        'data-acp-status="' + esc(c.id) + '" aria-pressed="' + (on ? "true" : "false") + '" ' +
        'style="min-height:32px;padding:0 11px;border-radius:999px;font-size:11.5px;font-weight:600;cursor:pointer;' +
        'border:1px solid ' + (on ? ("var(--info," + T.info + ")") : ("var(--line," + T.line + ")")) + ';' +
        'background:' + (on ? ("var(--info-bg," + T.infoBg + ")") : "transparent") + ';' +
        'color:' + (on ? ("var(--info," + T.info + ")") : ("var(--muted," + T.muted + ")")) + ';">' +
          esc(c.label) +
        '</button>'
      );
    }).join("");

    const rowsHtml = filtered.length
      ? filtered
          .map(function (t) {
            const isSel = selected && selected.tenant_id === t.tenant_id;
            const accent = safeHex(t.theme_accent || t.brand_accent, T.accent);
            const seatPct = clamp(toFinite(t.seat_utilization_pct, 0), 0, 100);
            const hTone = healthTone(t.health_score, T);
            const mods = Array.isArray(t.entitled_modules) ? t.entitled_modules : [];
            const shownMods = mods.slice(0, 3);
            const extraMods = mods.length - shownMods.length;
            const mrrDisp = t.is_proprietary
              ? "Internal"
              : fmtUsdCompact(t.active_mrr_usd, t.active_mrr_usd_exact);

            return (
              '<tr class="click acp-tenant-row' + (isSel ? " selected" : "") + '" ' +
              'data-acp-tenant-row="' + esc(t.tenant_id) + '" ' +
              'style="' + (isSel ? ("background:var(--hover," + T.hover + ");") : "") + '">' +
                '<td>' +
                  '<div style="display:flex;flex-direction:column;gap:2px;">' +
                    '<strong style="color:var(--text,' + T.text + ');">' + esc(t.firm_name) + '</strong>' +
                    '<span class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' +
                      esc(t.tenant_id) + ' · ' + esc(t.region || "global") +
                    '</span>' +
                  '</div>' +
                '</td>' +
                '<td>' +
                  '<span class="pill' + (t.is_proprietary ? " ok" : "") + '" style="font-size:11px;">' +
                    esc(t.tier_label || t.tier) +
                  '</span>' +
                '</td>' +
                '<td>' +
                  '<span style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--soft,' + T.soft + ');white-space:nowrap;">' +
                    '<span style="width:10px;height:10px;border-radius:50%;background:' + accent + ';display:inline-block;" aria-hidden="true"></span>' +
                    esc(t.theme_label || t.theme_id) +
                  '</span>' +
                '</td>' +
                '<td class="n">' +
                  '<div style="display:flex;flex-direction:column;gap:4px;min-width:92px;">' +
                    '<span class="num" style="font-size:12.5px;color:var(--text2,' + T.text2 + ');">' +
                      fmtInt(t.used_seats) + ' / ' + fmtInt(t.max_seats) +
                    '</span>' +
                    '<div class="bar" style="height:4px;border-radius:2px;background:var(--line,' + T.line + ');overflow:hidden;">' +
                      '<i style="display:block;height:4px;width:' + seatPct.toFixed(1) + '%;background:' + (seatPct >= 90 ? ("var(--warn," + T.warn + ")") : ("var(--acid," + T.acid + ")")) + ';"></i>' +
                    '</div>' +
                  '</div>' +
                '</td>' +
                '<td class="n" style="font-weight:700;color:' + (t.is_proprietary ? ("var(--muted," + T.muted + ")") : ("var(--up," + T.up + ")")) + ';">' +
                  esc(mrrDisp) +
                '</td>' +
                '<td class="n">' +
                  '<span class="num">' + fmtInt(t.actions_24h) + '</span>' +
                  '<div style="font-size:11px;color:var(--muted,' + T.muted + ');">' + fmtInt(t.exports_24h) + ' exp</div>' +
                '</td>' +
                '<td class="n">' +
                  '<span class="pill ' + hTone.cls + '">' + fmtInt(t.health_score) + '</span>' +
                '</td>' +
                '<td>' +
                  '<div style="display:flex;flex-wrap:wrap;gap:4px;max-width:210px;">' +
                    shownMods.map(function (m) {
                      return '<span class="pill" style="font-size:10.5px;padding:2px 7px;">' + esc(MODULE_LABELS[m] || m) + '</span>';
                    }).join("") +
                    (extraMods > 0
                      ? '<span class="pill info" style="font-size:10.5px;padding:2px 7px;">+' + extraMods + '</span>'
                      : "") +
                  '</div>' +
                '</td>' +
                '<td><span class="pill ' + statusTone(t.status) + '">' + esc(t.status) + '</span></td>' +
                '<td class="n">' +
                  '<button type="button" class="small ghost" data-acp-inspect="' + esc(t.tenant_id) + '" ' +
                  'style="min-height:30px;padding:0 10px;font-size:12px;">' +
                    (isSel ? "Inspecting" : "Inspect") +
                  '</button>' +
                '</td>' +
              '</tr>'
            );
          })
          .join("")
      : (
        '<tr><td colspan="10" style="text-align:center;padding:24px;color:var(--muted,' + T.muted + ');">' +
          'No organizations match the active search and tier/status filters.' +
        '</td></tr>'
      );

    return (
      '<section class="acp-org-grid" data-acp="tenant-management" aria-label="Licensee Organization Management" ' +
      'style="display:grid;grid-template-columns:minmax(0,2.15fr) minmax(300px,1fr);gap:16px;align-items:start;">' +
        '<div class="card" style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:12px;min-width:0;">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:10px;">' +
            '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">' +
              'Licensed Organizations &amp; Proprietary Desks ' +
              '<span class="aside mono" style="font-size:12px;color:var(--muted,' + T.muted + ');">(' + filtered.length + '/' + allTenants.length + ')</span>' +
            '</h2>' +
            '<input type="search" class="field" data-acp-search="1" aria-label="Search organizations" ' +
            'placeholder="Filter firm, tenant ID, region, module..." value="' + esc(state.search || "") + '" ' +
            'style="min-height:36px;min-width:240px;padding:0 12px;font-size:13px;border-radius:9px;' +
            'background:var(--raise,' + T.raise + ');color:var(--text,' + T.text + ');border:1px solid var(--edge,' + T.edge + ');"/>' +
          '</div>' +

          '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;">' +
            '<div class="chips" role="group" aria-label="Tier filter" style="display:flex;flex-wrap:wrap;gap:6px;">' + tierChipsHtml + '</div>' +
            '<div class="chips" role="group" aria-label="Status filter" style="display:flex;flex-wrap:wrap;gap:6px;">' + statusChipsHtml + '</div>' +
          '</div>' +

          '<div class="tw" style="overflow-x:auto;">' +
            '<table class="acp-table" data-acp="tenants-table" style="width:100%;border-collapse:collapse;">' +
              '<thead>' +
                '<tr>' +
                  '<th>Organization</th>' +
                  '<th>Tier</th>' +
                  '<th>Theme</th>' +
                  '<th class="n">Seats</th>' +
                  '<th class="n">MRR</th>' +
                  '<th class="n">24h Activity</th>' +
                  '<th class="n">Health</th>' +
                  '<th>Modules</th>' +
                  '<th>Status</th>' +
                  '<th class="n">Details</th>' +
                '</tr>' +
              '</thead>' +
              '<tbody>' + rowsHtml + '</tbody>' +
            '</table>' +
          '</div>' +
        '</div>' +

        renderTenantInspector(selected, T) +
      '</section>'
    );
  }

  function renderLiveSessionsFeed(p, T) {
    const sessions = Array.isArray(p.live_sessions) ? p.live_sessions : [];
    const rows = sessions.length
      ? sessions
          .map(function (s) {
            return (
              '<tr data-acp-session="' + esc(s.session_id) + '">' +
                '<td>' +
                  '<span class="mono" style="font-weight:600;color:var(--text,' + T.text + ');">' + esc(s.masked_user_id) + '</span>' +
                  '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">fp:' + esc(s.token_fingerprint) + '</div>' +
                '</td>' +
                '<td>' +
                  '<strong style="font-size:13px;color:var(--text2,' + T.text2 + ');">' + esc(s.firm_name || s.tenant_id) + '</strong>' +
                  '<div class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(s.tenant_id) + '</div>' +
                '</td>' +
                '<td><span class="pill ' + roleTone(s.role) + '" style="font-size:11px;">' + esc(s.role) + '</span></td>' +
                '<td><span class="pill" style="font-family:var(--mono,monospace);font-size:11px;">' + esc(s.active_workspace) + '</span></td>' +
                '<td class="mono" style="font-size:12px;color:var(--soft,' + T.soft + ');white-space:nowrap;">' + esc(fmtShortTs(s.last_seen_at)) + '</td>' +
                '<td class="n num">' + fmtInt(s.requests_24h) + '</td>' +
                '<td class="n num">' + fmtInt(s.exports_24h) + '</td>' +
                '<td><span class="pill ' + statusTone(s.status) + '">' + esc(s.status) + '</span></td>' +
              '</tr>'
            );
          })
          .join("")
      : '<tr><td colspan="8" style="text-align:center;padding:20px;color:var(--muted,' + T.muted + ');">No live tracked user sessions recorded.</td></tr>';

    return (
      '<section class="card acp-sessions" data-acp="live-sessions" aria-label="Live Licensed User Tracking Feed" ' +
      'style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:12px;">' +
        '<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">' +
          '<h2 style="margin:0;font-size:16px;font-weight:700;color:var(--text,' + T.text + ');">Live Licensed-User Tracking &amp; Telemetry Feed</h2>' +
          '<span class="mono" style="font-size:11.5px;color:var(--muted,' + T.muted + ');">' + fmtInt(sessions.length) + ' active masked sessions · raw tokens discarded</span>' +
        '</div>' +
        '<div class="tw" style="overflow-x:auto;">' +
          '<table style="width:100%;border-collapse:collapse;">' +
            '<thead>' +
              '<tr>' +
                '<th>Masked User &amp; Fingerprint</th>' +
                '<th>Tenant Organization</th>' +
                '<th>Role</th>' +
                '<th>Workspace</th>' +
                '<th>Last Seen</th>' +
                '<th class="n">24h Requests</th>' +
                '<th class="n">24h Exports</th>' +
                '<th>Status</th>' +
              '</tr>' +
            '</thead>' +
            '<tbody>' + rows + '</tbody>' +
          '</table>' +
        '</div>' +
      '</section>'
    );
  }

  function renderSecurityAndAuditSection(p, T) {
    const anomalies = Array.isArray(p.security_anomalies) ? p.security_anomalies : [];
    const audit = Array.isArray(p.audit_chain) ? p.audit_chain : [];
    const chainOk = Boolean(p.audit_chain_verified);

    const anomaliesHtml = anomalies.length
      ? anomalies
          .map(function (a) {
            return (
              '<div style="padding:10px 12px;border-radius:10px;background:var(--warn-bg,' + T.warnBg + ');border:1px solid var(--warn,' + T.warn + ');display:flex;flex-direction:column;gap:4px;">' +
                '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
                  '<span class="pill bad" style="font-size:10.5px;">' + ICONS.alert + ' ' + esc(a.event_type) + ' · HTTP ' + fmtInt(a.http_status) + '</span>' +
                  '<span class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(fmtShortTs(a.timestamp)) + '</span>' +
                '</div>' +
                '<div style="font-size:12.5px;color:var(--text,' + T.text + ');font-weight:600;">' +
                  esc(a.firm_name || a.tenant_id) + ' · <code class="mono">' + esc(a.route) + '</code>' +
                '</div>' +
                '<div style="font-size:12px;color:var(--soft,' + T.soft + ');">' +
                  esc(a.masked_user_id) + ' (fp:' + esc(a.token_fingerprint) + ') — ' + esc(a.detail || "Guardrail triggered") +
                '</div>' +
              '</div>'
            );
          })
          .join("")
      : (
        '<div style="padding:14px;border-radius:10px;background:var(--ok-bg,' + T.okBg + ');border:1px solid var(--edge,' + T.edge + ');color:var(--up,' + T.up + ');font-size:13px;display:flex;align-items:center;gap:8px;">' +
          ICONS.check + '<span>Zero unauthorized probes, rate-limit trips, or secret-rejection anomalies in window.</span>' +
        '</div>'
      );

    /* Render newest audit entries first for operator ergonomics while displaying exact #seq linkage */
    const auditOrdered = audit.slice().reverse();
    const auditHtml = auditOrdered.length
      ? auditOrdered
          .map(function (entry) {
            const prevShort = String(entry.prev_hash || "").slice(0, 10);
            const curShort = String(entry.entry_hash || "").slice(0, 12);
            const actTone = entry.action === "SECURITY_ANOMALY_FLAGGED" ? "warn" : "info";
            return (
              '<div data-acp-audit-seq="' + fmtInt(entry.seq) + '" ' +
              'style="padding:9px 11px;border-radius:9px;background:var(--raise,' + T.raise + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:4px;">' +
                '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
                  '<div style="display:flex;align-items:center;gap:6px;">' +
                    '<span class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">#' + fmtInt(entry.seq) + '</span>' +
                    '<span class="pill ' + actTone + '" style="font-size:10.5px;">' + esc(entry.action) + '</span>' +
                    '<span class="mono" style="font-size:11px;color:var(--text2,' + T.text2 + ');">' + esc(entry.tenant_id) + '</span>' +
                  '</div>' +
                  '<span class="mono" style="font-size:11px;color:var(--muted,' + T.muted + ');">' + esc(fmtShortTs(entry.timestamp)) + '</span>' +
                '</div>' +
                '<div style="font-size:12.5px;color:var(--text,' + T.text + ');">' + esc(entry.summary) + '</div>' +
                '<div class="mono" style="font-size:10.5px;color:var(--muted,' + T.muted + ');display:flex;flex-wrap:wrap;gap:10px;">' +
                  '<span>actor:' + esc(entry.actor_fingerprint) + '</span>' +
                  '<span>' + ICONS.chain + ' ' + esc(prevShort) + ' -&gt; ' + esc(curShort) + '</span>' +
                '</div>' +
              '</div>'
            );
          })
          .join("")
      : '<div style="font-size:12.5px;color:var(--muted,' + T.muted + ');">Audit chain at genesis state (0 entries).</div>';

    return (
      '<section class="acp-security-grid" data-acp="security-and-audit" aria-label="Security Anomalies and Tamper-Evident Audit Chain" ' +
      'style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:16px;align-items:start;">' +
        '<div class="card" data-acp="anomalies-panel" style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid var(--line,' + T.line + ');display:flex;flex-direction:column;gap:10px;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">' +
            '<h2 style="margin:0;font-size:15px;font-weight:700;color:var(--text,' + T.text + ');">Security Anomalies &amp; Guardrail Alerts</h2>' +
            '<span class="pill ' + (anomalies.length ? "warn" : "ok") + '">' + fmtInt(anomalies.length) + ' alerts</span>' +
          '</div>' +
          '<div style="display:flex;flex-direction:column;gap:8px;">' + anomaliesHtml + '</div>' +
        '</div>' +

        '<div class="card" data-acp="audit-chain-panel" style="padding:18px;border-radius:14px;background:var(--card,' + T.card + ');border:1px solid ' + (chainOk ? ("var(--line," + T.line + ")") : ("var(--danger," + T.danger + ")")) + ';display:flex;flex-direction:column;gap:10px;">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">' +
            '<h2 style="margin:0;font-size:15px;font-weight:700;color:var(--text,' + T.text + ');">Tamper-Evident SHA-256 Admin Audit Trail</h2>' +
            '<span class="pill ' + (chainOk ? "ok" : "bad") + '" style="font-family:var(--mono,monospace);font-size:11px;">' +
              esc(p.audit_chain_status || (chainOk ? "SHA-256 VERIFIED" : "TAMPER_DETECTED")) +
            '</span>' +
          '</div>' +
          '<div style="display:flex;flex-direction:column;gap:8px;max-height:420px;overflow-y:auto;">' + auditHtml + '</div>' +
        '</div>' +
      '</section>'
    );
  }

  /* ------------------------------------------------------------------ Public Render & Mount API */
  function renderAdminConsole(payload, opts) {
    const o = opts && typeof opts === "object" ? opts : {};
    const T = resolveTheme(o);

    if (!payload || typeof payload !== "object" || payload.owner_only !== true) {
      return renderLockedAccessPanel(T);
    }
    /* Fail closed for read-only viewers and the licensed APEX TERMINAL edition: the Super-Admin console is owner-only. */
    if (fosFirewalled(o) || (o.role !== undefined && o.role !== "owner")) {
      return renderLockedAccessPanel(T);
    }

    const state = {
      search: String(o.search || ""),
      tierFilter: String(o.tierFilter || "ALL").toUpperCase(),
      statusFilter: String(o.statusFilter || "ALL").toUpperCase(),
      selectedTenantId: o.selectedTenantId ? String(o.selectedTenantId) : "",
    };
    const openMap = o.openDrawers && typeof o.openDrawers === "object" ? o.openDrawers : {};
    const filtersActive = state.search.trim() !== "" || state.tierFilter !== "ALL" || state.statusFilter !== "ALL";
    const sessionCount = Array.isArray(payload.live_sessions) ? payload.live_sessions.length : 0;
    const anomalyCount = Array.isArray(payload.security_anomalies) ? payload.security_anomalies.length : 0;
    const auditCount = Array.isArray(payload.audit_chain) ? payload.audit_chain.length : 0;
    const needsAttention = anomalyCount > 0 || !payload.audit_chain_verified;
    const sessionsOpen = openMap.sessions === true || (openMap.sessions !== false && filtersActive);
    const securityOpen = openMap.security === true || (openMap.security !== false && needsAttention);

    return (
      '<div class="acp-root" data-acp="console-root" data-acp-theme="' + esc(T.id) + '" ' +
      'data-acp-mode="' + esc(payload.mode || "LIVE_REGISTRY") + '" ' +
      'style="display:flex;flex-direction:column;gap:16px;color:var(--text,' + T.text + ');font-family:var(--sans,sans-serif);">' +
        renderAdminStrip(payload, T) +
        renderHeaderBanner(payload, T) +
        renderCommercialSeatManagerHtml(o.commercialSeats, o) +
        renderKpiHeroStrip(payload, T) +
        renderTierBreakdownStrip(payload, T) +
        renderTenantManagementSection(payload, state, T) +
        fosDrawer("sessions", "Live licensed-user sessions", sessionCount + " sessions", renderLiveSessionsFeed(payload, T), sessionsOpen) +
        fosDrawer(
          "security",
          "Security anomalies and tamper-evident audit trail",
          anomalyCount + " alerts · " + auditCount + " entries",
          renderSecurityAndAuditSection(payload, T),
          securityOpen
        ) +
      '</div>'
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

  function mountAdminConsole(containerEl, payload, opts) {
    if (!containerEl || typeof containerEl !== "object") {
      throw new Error("mountAdminConsole requires a container element");
    }

    /* Clean up any previous mount controller on the same container */
    const prevCtrl = MOUNT_REGISTRY.get(containerEl);
    if (prevCtrl && typeof prevCtrl.destroy === "function") {
      prevCtrl.destroy();
    }

    let currentPayload = payload;
    const o = opts && typeof opts === "object" ? opts : {};
    const roleMeta = root.document && root.document.querySelector('meta[name="apex-role"]');
    const pageRole = roleMeta ? roleMeta.content : undefined;
    const preview = typeof IS_PREVIEW !== "undefined" && IS_PREVIEW;
    const effectiveRole = (role) => pageRole && pageRole !== "owner" ? pageRole : role;
    const state = {
      theme: String(o.theme || "obsidian-acid"),
      search: String(o.search || ""),
      tierFilter: String(o.tierFilter || "ALL").toUpperCase(),
      statusFilter: String(o.statusFilter || "ALL").toUpperCase(),
      selectedTenantId: o.selectedTenantId ? String(o.selectedTenantId) : "",
      edition: o.edition === undefined || o.edition === null ? "" : String(o.edition),
      viewer: o.viewer === true || preview,
      role: effectiveRole(o.role === undefined ? pageRole : o.role),
      openDrawers: {},
    };
    let seats = {};
    let seatAccess = false;
    let seatGeneration = 0;

    function rerender(preserveFocus) {
      const active = preserveFocus && root.document && root.document.activeElement;
      let selector;
      if (active && containerEl.contains && containerEl.contains(active)) {
        if (active.getAttribute("data-acp-search") === "1") selector = '[data-acp-search="1"]';
        if (/^acp-seat-(name|role|host)$/.test(active.id)) selector = "#" + active.id;
      }

      containerEl.innerHTML = renderAdminConsole(currentPayload, { ...state, commercialSeats: seats });

      if (selector) {
        const inp = containerEl.querySelector(selector);
        if (inp) {
          inp.focus();
          if (typeof active.selectionStart === "number") inp.setSelectionRange(active.selectionStart, active.selectionEnd);
        }
      }
    }

    async function refreshSeats(generation, issuedId) {
      try {
        const page = await root.api("/api/phone");
        if (generation !== seatGeneration) return null;
        if (!page || !Array.isArray(page.viewers)) throw new Error("seat list unavailable");
        const links = page.viewers.filter((seat) => seat && typeof seat.id === "string" && seat.id);
        seats.links = links.map(({ id, name, role, edition }) => ({ id, name, role, edition }));
        seats.listStatus = "";
        return issuedId ? links.find((seat) => seat.id === issuedId) : null;
      } catch (_) {
        if (generation === seatGeneration) {
          seats.links = [];
          seats.listStatus = "Seat list unavailable. Reload Admin to try again.";
        }
        return null;
      }
    }

    function syncSeatAccess() {
      const allowed = currentPayload && currentPayload.owner_only === true && canManageSeats(state);
      if (Boolean(allowed) === seatAccess) return;
      seatAccess = Boolean(allowed);
      const generation = ++seatGeneration;
      seats = {};
      if (!seatAccess) return;
      seats.busy = true;
      seats.listStatus = "Loading seat links…";
      refreshSeats(generation).then(function () {
        if (generation !== seatGeneration) return;
        seats.busy = false;
        rerender(true);
      });
    }

    async function mutateSeat(path, body, onSuccess) {
      const generation = seatGeneration;
      seats.busy = true;
      seats.seatUrl = "";
      seats.message = "Updating seat links…";
      rerender(false);
      try {
        const result = await root.post(path, body);
        if (generation !== seatGeneration) return;
        if (!result || !result.ok) {
          const error = result && result.error;
          throw new Error(path === "/api/viewer/add" && /^(not found|HTTP 404)$/i.test(error || "")
            ? "Seat issuance is unavailable on this server." : error || "The server refused the request.");
        }
        const listed = await refreshSeats(generation, result.id);
        if (generation === seatGeneration) onSuccess(result, listed);
      } catch (error) {
        if (generation === seatGeneration) seats.message = (error && error.message) || "Seat update failed.";
      } finally {
        if (generation === seatGeneration) {
          seats.busy = false;
          rerender(true);
        }
      }
    }

    function onSubmit(ev) {
      const form = ev.target;
      if (!_readAttr(form, "data-acp-seat-form")) return;
      ev.preventDefault();
      if (!seatAccess || seats.busy) return;
      const name = form.elements.name.value.trim();
      const role = form.elements.role.value;
      const host = form.elements.host.value.trim();
      if (!name || (role !== "viewer" && role !== "licensed")) return;
      Object.assign(seats, { name, seatRole: role, host, seatUrl: "" });
      if (role === "licensed" && host && (host.length > 253 || !/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(host))) {
        seats.message = "Enter a public DNS hostname without a scheme, port or path.";
        rerender(true);
        return;
      }
      return mutateSeat("/api/viewer/add", { name, role, edition: role === "licensed" ? "terminal" : "prime" }, function (result, listed) {
        seats.name = "";
        const commercial = isCommercialSeat(result) || (listed && isCommercialSeat(listed));
        if (Boolean(commercial) !== (role === "licensed")) {
          seats.message = "The server did not confirm the requested role. Check the seat list before sharing.";
          return;
        }
        seats.seatUrl = issuedSeatUrl(result.url || (listed && listed.url), role, host);
        seats.message = seats.seatUrl ? "Seat issued. Share its URL privately." : "Seat issued. The server returned no usable HTTPS link.";
      });
    }

    function onClick(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;

      const revokeId = _readAttr(target, "data-acp-seat-revoke");
      if (revokeId) {
        ev.preventDefault();
        if (!seatAccess || seats.busy || !seats.links || !seats.links.some((seat) => seat.id === revokeId)) return;
        return mutateSeat("/api/control", { action: "phone", params: { value: "remove", target: revokeId } }, function () {
          seats.message = "Seat revoked.";
        });
      }

      /* Progressive-disclosure drawers: remember the operator's choice so a re-render never snaps them shut. */
      const drawerId = _readAttr(target, "data-fos-drawer-summary");
      if (drawerId) {
        const det = typeof target.closest === "function" ? target.closest("details") : null;
        state.openDrawers[String(drawerId)] = det && typeof det.open === "boolean" ? !det.open : state.openDrawers[String(drawerId)] !== true;
        return;
      }

      const tierVal = _readAttr(target, "data-acp-tier");
      if (tierVal) {
        state.tierFilter = String(tierVal).toUpperCase();
        rerender(false);
        return;
      }

      const statusVal = _readAttr(target, "data-acp-status");
      if (statusVal) {
        state.statusFilter = String(statusVal).toUpperCase();
        rerender(false);
        return;
      }

      const inspectVal = _readAttr(target, "data-acp-inspect") || _readAttr(target, "data-acp-tenant-row");
      if (inspectVal) {
        state.selectedTenantId = String(inspectVal);
        rerender(false);
      }
    }

    function onInput(ev) {
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;
      if (seatAccess && _readAttr(target, "data-acp-seat-form")) {
        if (target.name === "name") seats.name = target.value;
        if (target.name === "host") seats.host = target.value;
        if (target.name === "role") {
          seats.seatRole = target.value;
          rerender(true);
        }
        return;
      }
      const isSearch = _readAttr(target, "data-acp-search");
      if (isSearch) {
        state.search = String(target.value !== undefined ? target.value : "");
        rerender(true);
      }
    }

    if (typeof containerEl.addEventListener === "function") {
      containerEl.addEventListener("click", onClick);
      containerEl.addEventListener("input", onInput);
      containerEl.addEventListener("submit", onSubmit);
    }

    syncSeatAccess();
    rerender(false);

    const controller = {
      getState: function () {
        return Object.assign({}, state);
      },
      setState: function (patch) {
        if (patch && typeof patch === "object") {
          if (patch.theme !== undefined) state.theme = String(patch.theme);
          if (patch.search !== undefined) state.search = String(patch.search);
          if (patch.tierFilter !== undefined) state.tierFilter = String(patch.tierFilter).toUpperCase();
          if (patch.statusFilter !== undefined) state.statusFilter = String(patch.statusFilter).toUpperCase();
          if (patch.selectedTenantId !== undefined) state.selectedTenantId = String(patch.selectedTenantId);
          if (patch.edition !== undefined) state.edition = String(patch.edition);
          if (patch.viewer !== undefined) state.viewer = patch.viewer === true || preview;
          if (patch.role !== undefined) state.role = effectiveRole(patch.role);
        }
        syncSeatAccess();
        rerender(false);
      },
      update: function (nextPayload) {
        if (nextPayload === currentPayload) return;
        currentPayload = nextPayload;
        syncSeatAccess();
        rerender(true);
      },
      rerender: function () {
        rerender(false);
      },
      destroy: function () {
        if (typeof containerEl.removeEventListener === "function") {
          containerEl.removeEventListener("click", onClick);
          containerEl.removeEventListener("input", onInput);
          containerEl.removeEventListener("submit", onSubmit);
        }
        if (seatAccess) {
          seatGeneration++;
          seatAccess = false;
          seats = {};
          const seatPanel = containerEl.querySelector && containerEl.querySelector("[data-acp-seat-manager]");
          if (seatPanel) seatPanel.remove();
        }
        MOUNT_REGISTRY.delete(containerEl);
      },
    };

    MOUNT_REGISTRY.set(containerEl, controller);
    return controller;
  }

  function _acpCsvCell(v) {
    if (v === null || v === undefined) return "";
    let s = typeof v === "number" ? (Number.isFinite(v) ? String(v) : "") : String(v);
    s = s.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, " ")
      .replace(/\b0x[0-9a-fA-F]{64}\b/g, "[REDACTED_HEX64]")
      .replace(/\b0x([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})\b/g, "0x$1…$2");
    if (/^[=+\-@\t\r]/.test(s) && !/^[+-]?\d+(?:\.\d+)?%?$/.test(s)) s = "'" + s;
    return /[",\r\n]/.test(s) ? ('"' + s.replace(/"/g, '""') + '"') : s;
  }

  function exportTenantsJson(payload) {
    if (!payload || typeof payload !== "object" || payload.owner_only !== true) {
      return JSON.stringify({ error: "OWNER_ONLY_REQUIRED", ok: false, tenants: [] }, null, 2);
    }
    const list = Array.isArray(payload.tenants) ? payload.tenants : [];
    return JSON.stringify({
      mode: String(payload.mode || "LIVE_REGISTRY"),
      ok: true,
      schema: "apex.export.admin_tenants.v1",
      tenants: list.map(function (t) {
        return {
          active_mrr_usd: t.is_proprietary ? 0 : toFinite(t.active_mrr_usd, 0),
          firm_name: String(t.firm_name || ""),
          region: String(t.region || "global"),
          status: String(t.status || ""),
          tenant_id: String(t.tenant_id || ""),
          tier: String(t.tier || ""),
        };
      }),
    }, null, 2);
  }

  function exportTenantsCsv(payload) {
    if (!payload || typeof payload !== "object" || payload.owner_only !== true) {
      return "tenant_id,firm_name,tier,status,region,active_mrr_usd";
    }
    const list = Array.isArray(payload.tenants) ? payload.tenants : [];
    const lines = ["tenant_id,firm_name,tier,status,region,active_mrr_usd"];
    list.forEach(function (t) {
      lines.push([
        t.tenant_id || "",
        t.firm_name || "",
        t.tier || "",
        t.status || "",
        t.region || "global",
        t.is_proprietary ? "0" : String(toFinite(t.active_mrr_usd, 0)),
      ].map(_acpCsvCell).join(","));
    });
    return lines.join("\n");
  }

  /* ------------------------------------------------------------------ UMD / Global Export */
  const ApexAdminConsole = Object.freeze({
    OWNER_BANNER_TEXT: OWNER_BANNER_TEXT,
    THEME_PRESETS: THEME_PRESETS,
    TIER_CHIPS: TIER_CHIPS,
    STATUS_CHIPS: STATUS_CHIPS,
    esc: esc,
    escapeHtml: esc,
    filterTenants: filterTenants,
    exportTenantsJson: exportTenantsJson,
    exportTenantsCsv: exportTenantsCsv,
    renderAdminConsole: renderAdminConsole,
    renderCommercialSeatManagerHtml: renderCommercialSeatManagerHtml,
    renderAdminStrip: renderAdminStrip,
    mountAdminConsole: mountAdminConsole,
  });

  if (typeof window !== "undefined" && window) {
    window.ApexAdminConsole = ApexAdminConsole;
  }
  if (typeof globalThis !== "undefined" && globalThis) {
    globalThis.ApexAdminConsole = ApexAdminConsole;
  }
  if (root && typeof root === "object") {
    root.ApexAdminConsole = ApexAdminConsole;
  }
  if (typeof module !== "undefined" && module && module.exports) {
    module.exports = ApexAdminConsole;
  }
})(typeof window !== "undefined" ? window : (typeof globalThis !== "undefined" ? globalThis : this));
