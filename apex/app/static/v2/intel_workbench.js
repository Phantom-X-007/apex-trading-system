/* APEX Bloomberg Competitor Workstation — Institutional Multi-Vertical Intelligence Workbench (v21.5.0).
   Pure zero-dependency vanilla JS, 100% CSP 'self' compliant:
   - ZERO external URLs or network fetches
   - ZERO inline event handlers (delegated listeners wired in app.js / wire())
   - ZERO eval / Function / document.write / javascript: URIs
   - Strict HTML escaping on every dynamic field
   - 100% read-only & viewer-safe (ZERO data-act controls, MRR/ARR owner-only masked) */
(function (root) {
  "use strict";

  const VERSION = "21.5.0";
  const CATEGORIES = Object.freeze(["ALL", "OEV", "HIP-3", "DEPEG", "GEX", "CRISIS", "TCA"]);
  const SEV_RANK = Object.freeze({ CRIT: 3, WARN: 2, INFO: 1, OK: 0 });
  const THEME_OPTIONS = Object.freeze([
    { id: "apex-ember", label: "Ember", short: "EMBER" },
    { id: "bloomberg-amber", label: "Bloomberg Amber", short: "AMBER" },
    { id: "obsidian-acid", label: "Obsidian", short: "OBSIDIAN" },
  ]);

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function isNum(v) {
    return typeof v === "number" && isFinite(v);
  }

  function num(v, d) {
    if (!isNum(v)) return "–";
    const dec = typeof d === "number" ? d : 2;
    return v.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }

  function fmtCompactUsd(v, signed) {
    if (!isNum(v)) return "–";
    const a = Math.abs(v);
    const sign = v < 0 ? "−" : (signed && v > 0 ? "+" : "");
    if (a >= 1e9) return sign + "$" + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return sign + "$" + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e4) return sign + "$" + (a / 1e3).toFixed(1) + "k";
    return sign + "$" + a.toLocaleString("en-US", { maximumFractionDigits: a < 100 ? 2 : 0 });
  }

  function fmtBp(v, d) {
    if (!isNum(v)) return "–";
    const dec = typeof d === "number" ? d : 1;
    const sign = v > 0 ? "+" : v < 0 ? "−" : "";
    return sign + Math.abs(v).toFixed(dec) + " bp";
  }

  function fmtPct(v, d, signed) {
    if (!isNum(v)) return "–";
    const dec = typeof d === "number" ? d : 2;
    const sign = signed && v > 0 ? "+" : v < 0 ? "−" : "";
    return sign + Math.abs(v).toFixed(dec) + "%";
  }

  function fmtPx(v) {
    if (!isNum(v)) return "–";
    const a = Math.abs(v);
    const dec = a >= 1000 ? 0 : a >= 100 ? 2 : a >= 1 ? 3 : 5;
    return "$" + v.toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }

  function statusTone(status) {
    const s = String(status || "MISSING").toUpperCase();
    if (s === "OK" || s === "VERIFIED" || s === "POSITIVE_GAMMA_PIN") return "ok";
    if (s === "WARN" || s === "AMBER" || s === "NEUTRAL_GAMMA") return "warn";
    if (s === "CRIT" || s === "BAD" || s === "NEGATIVE_GAMMA_ACCEL") return "bad";
    if (s === "INFO") return "info";
    return "";
  }

  function pill(text, tone) {
    return '<span class="pill' + (tone ? " " + esc(tone) : "") + '">' + esc(text) + "</span>";
  }

  function kv(label, valueHtml, valueCls) {
    return (
      '<div class="iw-kv"><span class="iw-k">' +
      esc(label) +
      '</span><span class="iw-v num' +
      (valueCls ? " " + esc(valueCls) : "") +
      '">' +
      valueHtml +
      "</span></div>"
    );
  }

  function ageLabel(snap) {
    if (!snap || typeof snap !== "object") return "missing";
    if (isNum(snap.age_s)) {
      const s = Math.max(0, snap.age_s);
      if (s < 60) return Math.round(s) + "s ago";
      if (s < 3600) return Math.round(s / 60) + "m ago";
      if (s < 172800) return (s / 3600).toFixed(1) + "h ago";
      return (s / 86400).toFixed(1) + "d ago";
    }
    return snap.present ? "recorded" : "not on disk";
  }

  function cardFooter(snap, fallbackSource) {
    const srcName = (snap && snap.source) || fallbackSource || "";
    const parts = [];
    if (srcName) parts.push('<span class="mono">' + esc(srcName) + "</span>");
    if (snap && snap.present) parts.push("<span>" + esc(ageLabel(snap)) + "</span>");
    if (snap && snap.sha12) {
      parts.push('<span class="mono" title="Snapshot SHA-256 prefix">#' + esc(String(snap.sha12).slice(0, 12)) + "</span>");
    }
    return '<div class="iw-foot">' + parts.join(" · ") + "</div>";
  }

  function emptyState(snap, hintCmd) {
    if (snap && snap.present && snap.error) {
      return '<div class="iw-empty err">' + esc(snap.error) + "</div>";
    }
    return (
      '<div class="iw-empty muted small">Snapshot not on disk yet. ' +
      (hintCmd ? 'Generate offline with <code class="mono">' + esc(hintCmd) + "</code>." : "") +
      "</div>"
    );
  }

  function buildScreenerRows(intel, spine) {
    const out = [];
    const seen = new Set();
    function pushRow(row) {
      if (!row || typeof row !== "object") return;
      const cat = String(row.category || "OEV").toUpperCase();
      if (CATEGORIES.indexOf(cat) < 0 || cat === "ALL") return;
      const sev = String(row.severity || "INFO").toUpperCase();
      const normSev = sev in SEV_RANK ? sev : "INFO";
      const subj = String(row.subject || "–").trim();
      const key = cat + "|" + normSev + "|" + subj + "|" + String(row.metric_label || "");
      if (seen.has(key)) return;
      seen.add(key);
      out.push({
        category: cat,
        severity: normSev,
        subject: subj,
        metric_bp: isNum(row.metric_bp) ? row.metric_bp : null,
        metric_label: String(row.metric_label || (isNum(row.metric_bp) ? fmtBp(row.metric_bp, 1) : "–")),
        detail: String(row.detail || ""),
        card: String(row.card || ""),
      });
    }

    if (intel && Array.isArray(intel.screener)) {
      for (let i = 0; i < intel.screener.length; i++) {
        pushRow(intel.screener[i]);
      }
    }

    // Merge live HIP-3 & funding cap-pin dislocations from telemetry_spine.json
    if (spine && spine.available) {
      const hip3 = Array.isArray(spine.hip3_highlights) && spine.hip3_highlights.length
        ? spine.hip3_highlights
        : (spine.top_hip3 ? [spine.top_hip3] : []);
      for (let i = 0; i < hip3.length; i++) {
        const h = hip3[i];
        if (!h || !h.coin || !isNum(h.dislocation_bp)) continue;
        const absD = Math.abs(h.dislocation_bp);
        const sev = absD >= 150 ? "CRIT" : absD >= 50 ? "WARN" : "INFO";
        const oi = isNum(h.oi_usd) ? " · " + fmtCompactUsd(h.oi_usd, false) + " OI" : "";
        pushRow({
          category: "HIP-3",
          severity: sev,
          subject: h.coin,
          metric_bp: h.dislocation_bp,
          metric_label: fmtBp(h.dislocation_bp, 1),
          detail: "HIP-3 mark/oracle dislocation" + (h.dex ? " (" + h.dex + ")" : "") + oi,
          card: "hip3",
        });
      }
      const fund = Array.isArray(spine.funding_highlights) && spine.funding_highlights.length
        ? spine.funding_highlights
        : (spine.top_funding ? [spine.top_funding] : []);
      for (let i = 0; i < fund.length; i++) {
        const f = fund[i];
        if (!f || !f.coin || !f.hl_cap_pin) continue;
        const bp = isNum(f.spread_bp_h) ? f.spread_bp_h : (isNum(f.hl_bp_h) ? f.hl_bp_h : null);
        pushRow({
          category: "HIP-3",
          severity: "WARN",
          subject: f.coin,
          metric_bp: bp,
          metric_label: bp !== null ? fmtBp(bp, 2) + "/h" : "CAP PIN",
          detail: "Hyperliquid 4%/h funding cap pin" + (f.cex_venue ? " vs " + f.cex_venue : ""),
          card: "hip3",
        });
      }
    }

    out.sort(function (a, b) {
      const sr = (SEV_RANK[b.severity] || 0) - (SEV_RANK[a.severity] || 0);
      if (sr !== 0) return sr;
      const am = isNum(a.metric_bp) ? Math.abs(a.metric_bp) : -1;
      const bm = isNum(b.metric_bp) ? Math.abs(b.metric_bp) : -1;
      if (bm !== am) return bm - am;
      return a.subject < b.subject ? -1 : a.subject > b.subject ? 1 : 0;
    });
    return out;
  }

  function filterScreenerRows(rows, category) {
    const list = Array.isArray(rows) ? rows : [];
    const cat = String(category || "ALL").toUpperCase();
    if (cat === "ALL") return list;
    return list.filter(function (r) {
      return r && String(r.category || "").toUpperCase() === cat;
    });
  }

  function renderOevCard(oev) {
    const st = oev ? String(oev.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (oev && oev.available) {
      const wc = (oev.crit_count || 0) + " CRIT / " + (oev.warn_count || 0) + " WARN";
      const wcCls = (oev.crit_count || 0) > 0 ? "down" : (oev.warn_count || 0) > 0 ? "warn-t" : "up";
      const dispCls = isNum(oev.max_dispersion_bp) && oev.max_dispersion_bp >= 75 ? "down" : isNum(oev.max_dispersion_bp) && oev.max_dispersion_bp >= 25 ? "warn-t" : "";
      const highlights = Array.isArray(oev.highlights) ? oev.highlights.slice(0, 4) : [];
      const chips = highlights.length
        ? '<div class="iw-mini-chips">' +
          highlights
            .map(function (h) {
              const hs = String(h.severity || "OK").toUpperCase();
              const k = statusTone(hs);
              const d = isNum(h.dispersion_bp) ? " " + fmtBp(h.dispersion_bp, 0) : "";
              return '<span class="ops-hud-chip ' + esc(k) + '">' + esc(h.asset) + esc(d) + "</span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-kv-grid">' +
        kv("Assets Monitored", esc(String(oev.assets_monitored || 0))) +
        kv("Max Dispersion", esc(fmtBp(oev.max_dispersion_bp, 1)), dispCls) +
        kv("Oracle Alerts", esc(wc), wcCls) +
        kv("-20% Cliff Bonus", esc(fmtCompactUsd(oev.cliff_20pct_bonus_usd, false))) +
        kv("Top OEV EV", esc(fmtCompactUsd(oev.top_oev_ev_usd, false)), isNum(oev.top_oev_ev_usd) && oev.top_oev_ev_usd > 0 ? "up" : "") +
        kv("Viable / Unlocks", esc(String(oev.viable_opportunities || 0) + " / " + String(oev.oev_unlock_positions || 0))) +
        "</div>" +
        chips;
    } else {
      body = emptyState(oev, "python -m apex.oev_oracle_engine --offline-sample --out state/oev_oracle.json");
    }
    return (
      '<article class="iw-card" data-intel-card="oev" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">OEV</span><h3>OEV &amp; Multi-Oracle Radar</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(oev, "state/oev_oracle.json") +
      "</article>"
    );
  }

  function renderMultiExecCard(mx) {
    const st = mx ? String(mx.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    const isoPill = mx && mx.available
      ? (mx.three_plane_isolated === true ? pill("3-PLANE ISOLATED", "ok") : pill("ISOLATION BREACH", "bad"))
      : "";
    let body;
    if (mx && mx.available) {
      const sleeves = Array.isArray(mx.active_sleeves) ? mx.active_sleeves : [];
      const sleeveChips = sleeves.length
        ? '<div class="iw-mini-chips">' +
          sleeves
            .slice(0, 5)
            .map(function (s) {
              return '<span class="ops-hud-chip info">' + esc(s) + "</span>";
            })
            .join("") +
          "</div>"
        : '<div class="small muted">No active sleeves routed in latest cycle.</div>';
      const accRej = String(mx.accepted_intent_count || 0) + " / " + String(mx.rejected_count || 0);
      body =
        '<div class="iw-badge-row">' +
        isoPill +
        (mx.demo_simulation ? pill("PAPER SIM", "info") : pill("PAPER SHADOW", "")) +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Crossing Efficiency", esc(fmtPct(mx.crossing_efficiency_pct, 2, false)), isNum(mx.crossing_efficiency_pct) && mx.crossing_efficiency_pct > 0 ? "up" : "") +
        kv("Est. Fee Savings", esc(fmtCompactUsd(mx.estimated_fee_savings_usd, false)), "up") +
        kv("Accepted / Rejected", esc(accRej), (mx.rejected_count || 0) > 0 ? "warn-t" : "") +
        kv("Internal Crosses", esc(String(mx.internal_cross_count || 0) + " (" + fmtCompactUsd(mx.internal_crossed_notional_usd, false) + ")")) +
        "</div>" +
        sleeveChips;
    } else {
      body = emptyState(mx, "apex.fund.multi_exec_orchestrator -> state/portfolio_multi_exec.json");
    }
    return (
      '<article class="iw-card" data-intel-card="multi_exec" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">CROSS</span><h3>Multi-Exec &amp; Internal Crossing</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(mx, "state/portfolio_multi_exec.json") +
      "</article>"
    );
  }

  function renderVolCard(vol) {
    const st = vol ? String(vol.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (vol && vol.available) {
      const regime = String(vol.regime || "NO_DATA");
      const regTone = regime === "POSITIVE_GAMMA_PIN" ? "ok" : regime === "NEGATIVE_GAMMA_ACCEL" ? "bad" : "warn";
      const gexCls = isNum(vol.total_net_gex_usd) ? (vol.total_net_gex_usd < 0 ? "down" : "up") : "";
      const vrpCls = isNum(vol.vrp_vol_pts) ? (vol.vrp_vol_pts > 0 ? "up" : "warn-t") : "";
      const rrCls = isNum(vol.rr25_vol_pts) && vol.rr25_vol_pts < -3 ? "warn-t" : "";
      const badges =
        '<div class="iw-badge-row">' +
        pill(regime, regTone) +
        (vol.term_structure_alert ? pill("BACKWARDATION", "warn") : "") +
        (vol.top_asset ? pill(vol.top_asset, "info") : "") +
        "</div>";
      body =
        badges +
        '<div class="iw-kv-grid">' +
        kv("Top Net GEX", esc(fmtCompactUsd(vol.total_net_gex_usd, true)), gexCls) +
        kv("Zero-Gamma Flip", esc(fmtPx(vol.zero_gamma_flip_px))) +
        kv("25Δ Skew (RR25)", esc(isNum(vol.rr25_vol_pts) ? (vol.rr25_vol_pts > 0 ? "+" : "−") + Math.abs(vol.rr25_vol_pts).toFixed(2) + "v" : "–"), rrCls) +
        kv("IV−RV VRP (30d)", esc(isNum(vol.vrp_vol_pts) ? (vol.vrp_vol_pts > 0 ? "+" : "−") + Math.abs(vol.vrp_vol_pts).toFixed(2) + "v" : "–"), vrpCls) +
        "</div>";
    } else {
      body = emptyState(vol, "python -m apex.vol_surface_engine --offline-sample --out state/vol_surface.json");
    }
    return (
      '<article class="iw-card" data-intel-card="vol" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">VOL</span><h3>Vol Surface &amp; Dealer GEX</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(vol, "state/vol_surface.json") +
      "</article>"
    );
  }

  function renderRiskCard(rk) {
    const st = rk ? String(rk.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (rk && rk.available) {
      const grade = String(rk.risk_grade || "?");
      const gTone = grade === "A" || grade === "B" ? "ok" : grade === "C" ? "warn" : "bad";
      const surv = String(rk.survived_crises_count != null ? rk.survived_crises_count : 0) + "/" + String(rk.crises_total || 7);
      const survCls = (rk.survived_crises_count || 0) < (rk.crises_total || 7) ? "down" : "up";
      const vuln = Array.isArray(rk.liquidation_vulnerable_venues) ? rk.liquidation_vulnerable_venues : [];
      const trapCount = isNum(rk.independent_margin_trap_count) ? rk.independent_margin_trap_count : 0;
      const badges =
        '<div class="iw-badge-row">' +
        pill("GRADE " + grade, gTone) +
        (trapCount > 0 ? pill("INDEP-MARGIN TRAP ×" + trapCount, "bad") : pill("ISOLATED MARGIN OK", "ok")) +
        "</div>";
      const vulnLine = vuln.length
        ? '<div class="iw-note down">Vulnerable venues: <span class="mono">' + esc(vuln.join(", ")) + "</span></div>"
        : '<div class="iw-note muted">Zero venue liquidations across all ' + esc(String(rk.crises_total || 7)) + " crises.</div>";
      body =
        badges +
        '<div class="iw-kv-grid">' +
        kv("99% VaR", esc(fmtPct(rk.var_99_pct, 2, false))) +
        kv("99% CVaR", esc(fmtPct(rk.cvar_99_pct, 2, false)), isNum(rk.cvar_99_pct) && rk.cvar_99_pct > 5 ? "warn-t" : "") +
        kv("Crises Survived", esc(surv), survCls) +
        kv("Worst Drawdown", esc(fmtPct(rk.worst_drawdown_pct, 1, false)), isNum(rk.worst_drawdown_pct) && rk.worst_drawdown_pct >= 20 ? "down" : "") +
        "</div>" +
        vulnLine;
    } else {
      body = emptyState(rk, "python -m apex.fund.portfolio_risk_engine --offline-sample --out state/portfolio_risk.json");
    }
    return (
      '<article class="iw-card" data-intel-card="risk" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">VAR</span><h3>Portfolio VaR &amp; 7-Crisis Stress</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(rk, "state/portfolio_risk.json") +
      "</article>"
    );
  }

  function renderTcaCard(tca) {
    const st = tca ? String(tca.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (tca && tca.available) {
      const tox = tca.toxicity_alert === true;
      const badges =
        '<div class="iw-badge-row">' +
        (tox ? pill("TOXICITY ALERT", "bad") : pill("MARKOUT CLEAN", "ok")) +
        pill(String(tca.fill_count || 0) + " FILLS", "info") +
        "</div>";
      const isCls = isNum(tca.total_is_bp) ? (tca.total_is_bp > 10 ? "down" : tca.total_is_bp <= 2 ? "up" : "warn-t") : "";
      const mkCls = isNum(tca.avg_markout_30s_bp) ? (tca.avg_markout_30s_bp < -5 ? "down" : tca.avg_markout_30s_bp >= 0 ? "up" : "warn-t") : "";
      body =
        badges +
        '<div class="iw-kv-grid">' +
        kv("Weighted IS", esc(fmtBp(tca.total_is_bp, 2)), isCls) +
        kv("Maker Ratio", esc(fmtPct(tca.maker_fill_ratio_pct, 1, false))) +
        kv("30s Markout", esc(fmtBp(tca.avg_markout_30s_bp, 2)), mkCls) +
        kv("Cross Savings", esc(fmtCompactUsd(tca.internal_cross_savings_usd, false)), "up") +
        "</div>";
    } else {
      body = emptyState(tca, "python -m apex.tca_microstructure --offline-sample --out state/tca_report.json");
    }
    return (
      '<article class="iw-card" data-intel-card="tca" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">TCA</span><h3>Execution TCA &amp; Markout</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(tca, "state/tca_report.json") +
      "</article>"
    );
  }

  function renderOnchainCard(oc) {
    const st = oc ? String(oc.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (oc && oc.available) {
      const depegN = oc.depeg_alert_count || 0;
      const bankN = oc.bank_run_alert_count || 0;
      const crunchN = oc.utilization_crunch_count || 0;
      const flowLine =
        "Acc: " +
        (oc.top_accumulated_asset || "–") +
        " · Dist: " +
        (oc.top_distributed_asset || "–");
      body =
        '<div class="iw-kv-grid">' +
        kv("Depeg / Max Haircut", esc(depegN + " · " + fmtPct(oc.max_recommended_haircut_pct, 1, false)), depegN > 0 ? "down" : "up") +
        kv("Bank-Run Alerts", esc(String(bankN)), bankN > 0 ? "down" : "up") +
        kv("Util Crunch (≥90%)", esc(String(crunchN)), crunchN > 0 ? "warn-t" : "") +
        kv("Smart Money", esc(flowLine), "soft") +
        "</div>";
    } else {
      body = emptyState(oc, "python -m apex.onchain_flow_engine --offline-sample --out state/onchain_flow.json");
    }
    return (
      '<article class="iw-card" data-intel-card="onchain" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">FLOW</span><h3>On-Chain Flow &amp; Depeg Radar</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(oc, "state/onchain_flow.json") +
      "</article>"
    );
  }

  function renderLicensingCard(lic, isViewer, hideBalance) {
    const st = lic ? String(lic.status || "MISSING").toUpperCase() : "MISSING";
    const tone = statusTone(st);
    let body;
    if (lic && lic.available) {
      let billingText;
      let billingCls = "muted";
      if (isViewer) {
        billingText = "Owner-only · 403 locked";
      } else if (hideBalance) {
        billingText = "$•••• (hidden)";
      } else if (lic.billing_visible && isNum(lic.total_arr_usd) && isNum(lic.total_mrr_usd)) {
        billingText = fmtCompactUsd(lic.total_arr_usd, false) + " ARR · " + fmtCompactUsd(lic.total_mrr_usd, false) + "/mo";
        billingCls = "up";
      } else {
        billingText = "Owner-only · System / Admin";
      }
      const tc = lic.tier_counts && typeof lic.tier_counts === "object" ? Object.entries(lic.tier_counts).filter(function (e) { return e[1] > 0; }) : [];
      const tierChips = tc.length
        ? '<div class="iw-mini-chips">' +
          tc
            .map(function (e) {
              return '<span class="ops-hud-chip">' + esc(e[0].replace(/_/g, " ")) + ": <b>" + esc(String(e[1])) + "</b></span>";
            })
            .join("") +
          "</div>"
        : "";
      body =
        '<div class="iw-badge-row">' +
        pill(lic.isolation_badge || "OWNER_ONLY 403", "info") +
        pill(String(lic.licensable_modules_count || 14) + " MODULES", "ok") +
        "</div>" +
        '<div class="iw-kv-grid">' +
        kv("Active / Trial Tenants", esc(String(lic.active_tenants || 0) + " / " + String(lic.trial_tenants || 0))) +
        kv("Licensable Modules", esc(String(lic.licensable_modules_count || 14))) +
        kv("ARR / MRR", esc(billingText), billingCls) +
        kv("Investor Suite", '<a href="#/treasury/licensing">Open Audit Pack ›</a>') +
        "</div>" +
        tierChips;
    } else {
      body =
        '<div class="iw-badge-row">' +
        pill("OWNER_ONLY 403", "info") +
        pill("14 MODULES", "") +
        "</div>" +
        emptyState(lic, "apex.app.tenant_entitlements -> state/tenant_entitlements_snapshot.json");
    }
    return (
      '<article class="iw-card" data-intel-card="licensing" tabindex="-1">' +
      '<div class="iw-card-head"><div class="iw-title-wrap"><span class="iw-mnemonic">LIC</span><h3>Licensable SaaS &amp; Audit Pack</h3></div>' +
      pill(st, tone) +
      "</div>" +
      body +
      cardFooter(lic, "state/tenant_entitlements_snapshot.json") +
      "</article>"
    );
  }

  function renderScreenerHtml(allRows, activeFilter) {
    const cat = CATEGORIES.indexOf(String(activeFilter || "ALL").toUpperCase()) >= 0
      ? String(activeFilter || "ALL").toUpperCase()
      : "ALL";
    const counts = { ALL: allRows.length };
    for (let i = 1; i < CATEGORIES.length; i++) counts[CATEGORIES[i]] = 0;
    for (let i = 0; i < allRows.length; i++) {
      const c = allRows[i].category;
      if (c in counts) counts[c] += 1;
    }
    const filtered = filterScreenerRows(allRows, cat);
    const chipsHtml = CATEGORIES.map(function (c) {
      const on = c === cat;
      return (
        '<button type="button" class="iw-chip' +
        (on ? " on" : "") +
        '" data-intel-filter="' +
        esc(c) +
        '" aria-pressed="' +
        (on ? "true" : "false") +
        '">' +
        esc(c) +
        ' <span class="c">' +
        esc(String(counts[c] || 0)) +
        "</span></button>"
      );
    }).join("");

    let tableBody;
    if (!filtered.length) {
      tableBody =
        '<tr><td colspan="5" class="muted small">No active alerts or dislocations in ' +
        esc(cat) +
        ".</td></tr>";
    } else {
      tableBody = filtered
        .slice(0, 24)
        .map(function (r) {
          const tone = statusTone(r.severity);
          const jumpAttr = r.card ? ' data-intel-jump-card="' + esc(r.card) + '" class="click"' : "";
          return (
            "<tr" +
            jumpAttr +
            ">" +
            '<td><span class="iw-mnemonic">' +
            esc(r.category) +
            "</span></td>" +
            "<td>" +
            pill(r.severity, tone) +
            "</td>" +
            '<td><b class="mono small">' +
            esc(r.subject) +
            "</b></td>" +
            '<td class="n"><span class="' +
            (tone === "bad" ? "down" : tone === "warn" ? "warn-t" : tone === "ok" ? "up" : "soft") +
            '">' +
            esc(r.metric_label) +
            "</span></td>" +
            '<td class="small soft">' +
            esc(r.detail) +
            "</td>" +
            "</tr>"
          );
        })
        .join("");
    }

    return (
      '<div class="iw-screener" data-intel-screener="1" data-active-filter="' +
      esc(cat) +
      '">' +
      '<div class="iw-screener-head">' +
      '<div class="iw-screener-title"><b>Cross-Vertical Alert &amp; Dislocation Screener</b> ' +
      pill(String(filtered.length) + " SHOWN", filtered.some(function (r) { return r.severity === "CRIT"; }) ? "bad" : filtered.length ? "warn" : "ok") +
      "</div>" +
      '<div class="iw-filters" role="group" aria-label="Screener vertical filter">' +
      chipsHtml +
      "</div>" +
      "</div>" +
      '<div class="tw"><table class="iw-table"><thead><tr>' +
      "<th>Vertical</th><th>Severity</th><th>Asset / Subject</th><th class=\"n\">Signal / Impact</th><th>Detail</th>" +
      "</tr></thead><tbody>" +
      tableBody +
      "</tbody></table></div>" +
      "</div>"
    );
  }

  function renderWorkbenchHtml(srcObj, opts) {
    const data = srcObj && typeof srcObj === "object" ? srcObj : {};
    const options = opts && typeof opts === "object" ? opts : {};
    const iw = data.intel_workbench && typeof data.intel_workbench === "object" ? data.intel_workbench : {};
    const spine = data.telemetry_spine && typeof data.telemetry_spine === "object" ? data.telemetry_spine : null;
    const themeId = String(options.themeId || "apex-ember");
    const activeFilter = String(options.filter || "ALL").toUpperCase();
    const isViewer = !!options.isViewer;
    const hideBalance = !!options.hideBalance;

    const overall = String(iw.overall_status || "MISSING").toUpperCase();
    const presentCount = isNum(iw.present_count) ? iw.present_count : 0;
    const totalVerticals = isNum(iw.total_verticals) ? iw.total_verticals : 7;

    const themeBtns = THEME_OPTIONS.map(function (t) {
      const on = themeId === t.id;
      return (
        '<button type="button" class="iw-theme-btn' +
        (on ? " on" : "") +
        '" data-theme="' +
        esc(t.id) +
        '" aria-pressed="' +
        (on ? "true" : "false") +
        '" title="Switch terminal theme to ' +
        esc(t.label) +
        " (" +
        esc(t.short) +
        ')">' +
        esc(t.label) +
        "</button>"
      );
    }).join("");

    const summaryBar =
      iw.intel_summary && iw.intel_summary.available
        ? '<div class="iw-summary-bar">' +
          pill("INTEL " + String(iw.intel_summary.status || "OK").toUpperCase(), statusTone(iw.intel_summary.status)) +
          '<span class="small soft">' +
          esc(iw.intel_summary.headline || "Cross-engine intelligence summary active") +
          "</span>" +
          (iw.intel_summary.sha12 ? '<span class="mono small muted">#' + esc(String(iw.intel_summary.sha12).slice(0, 12)) + "</span>" : "") +
          "</div>"
        : "";

    const cardsHtml =
      renderOevCard(iw.oev) +
      renderMultiExecCard(iw.multi_exec) +
      renderVolCard(iw.vol) +
      renderRiskCard(iw.risk) +
      renderTcaCard(iw.tca) +
      renderOnchainCard(iw.onchain) +
      renderLicensingCard(iw.licensing, isViewer, hideBalance);

    const allRows = buildScreenerRows(iw, spine);
    const screenerHtml = renderScreenerHtml(allRows, activeFilter);

    return (
      '<div class="row"><section class="card full iw-shell" data-intel-workbench="1" data-iw-theme="' +
      esc(themeId) +
      '">' +
      '<div class="iw-header">' +
      '<div class="iw-header-l">' +
      '<div class="iw-eyebrow">BLOOMBERG COMPETITOR WORKSTATION · 7-VERTICAL READ-ONLY TELEMETRY</div>' +
      '<h2>Institutional Multi-Vertical Intelligence Workbench <span class="aside">' +
      pill(overall, statusTone(overall)) +
      pill(String(presentCount) + "/" + String(totalVerticals) + " LIVE", presentCount === totalVerticals ? "ok" : presentCount > 0 ? "info" : "") +
      "</span></h2>" +
      "</div>" +
      '<div class="iw-header-r">' +
      '<div class="iw-theme-switch" role="group" aria-label="Terminal theme preset">' +
      themeBtns +
      "</div>" +
      '<button type="button" class="iw-cmd-btn ghost small" data-intel-open-cmdk="1" title="Open Bloomberg Command Bar (Ctrl+K, :, /)"><span>Command</span> <span class="kbd">Ctrl+K / :</span></button>' +
      "</div>" +
      "</div>" +
      summaryBar +
      '<div class="iw-grid">' +
      cardsHtml +
      "</div>" +
      screenerHtml +
      '<span class="src">Read-only 7-vertical snapshots · PAPER_SHADOW_ONLY · zero orders · zero keys</span>' +
      "</section></div>"
    );
  }

  const ApexIntelWorkbench = Object.freeze({
    version: VERSION,
    CATEGORIES: CATEGORIES,
    THEME_OPTIONS: THEME_OPTIONS,
    esc: esc,
    buildScreenerRows: buildScreenerRows,
    filterScreenerRows: filterScreenerRows,
    renderWorkbenchHtml: renderWorkbenchHtml,
  });

  if (typeof window !== "undefined" && window) window.ApexIntelWorkbench = ApexIntelWorkbench;
  if (typeof globalThis !== "undefined" && globalThis) globalThis.ApexIntelWorkbench = ApexIntelWorkbench;
  if (root && typeof root === "object") root.ApexIntelWorkbench = ApexIntelWorkbench;
  if (typeof module === "object" && module && module.exports) module.exports = ApexIntelWorkbench;
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this);
