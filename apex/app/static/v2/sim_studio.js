/* APEX Terminal — Interactive Strategy Sandbox, What-If Capital/Stress Simulator
   & Multi-Venue SOR Preview Studio.
   Zero-dependency vanilla JS, 100% CSP 'self' compliant, zero external URLs,
   zero network calls, zero inline event handlers, zero eval, safe in browser + Node VM.
   Clearly labeled: Interactive Simulation (Not Live Execution). */
(function (root) {
  "use strict";

  const BPS_SCALE = 10000;
  const SIMULATION_LABEL = "Interactive Simulation (Not Live Execution)";

  const DEFAULT_GUARDRAILS = {
    hard_cap_usd: 5000,
    min_equity_usd: 100,
    carry_mult: 3.0,
    gross_cap: 2.0,
    coin_cap_pct: 5.0,
    fee_tier_bp: 4.5,
    max_dd_pct: 10.0,
    max_day_loss_pct: 3.0,
    margin_max_pct: 80.0,
  };

  const DEFAULT_CALIBRATION = {
    reference_notional_usd: 250000,
    reference_fee_bp: 4.5,
    reference_coin_cap_pct: 5.0,
    impact_exponent: 0.5,
    normal_1x_pct: 0.16,
    crash_3x_pct: 0.71,
    severe_reopen_5x_pct: 1.24,
    regimes: {
      normal: { label: "Normal Depth (1x)", half_spread_pct: 0.035, ref_impact_pct: 0.080 },
      crash: { label: "Crash Liquidity (3x)", half_spread_pct: 0.105, ref_impact_pct: 0.560 },
      severe_reopen: { label: "Severe Reopen (5x)", half_spread_pct: 0.175, ref_impact_pct: 1.020 },
    },
  };

  const DEFAULT_CARRY_MODEL = {
    conservative_gross_apr_at_2x_pct: 8.0,
    base_gross_apr_at_2x_pct: 16.0,
    bull_gross_apr_at_2x_pct: 28.0,
    annual_turnover_per_gross_x: 24.0,
    maint_margin_rate_of_notional: 0.10,
  };

  /* ------------------------------------------------------------------ utilities */
  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function toNum(v, fallback) {
    if (typeof v === "boolean" || v === null || v === undefined || v === "") return fallback;
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function clamp(v, lo, hi) {
    return Math.min(hi, Math.max(lo, v));
  }

  function roundTo(v, digits) {
    if (!isFiniteNum(v)) return 0;
    const f = Math.pow(10, digits);
    const out = Math.round(v * f) / f;
    return Object.is(out, -0) ? 0 : out;
  }

  function escapeHtml(value) {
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

  function fmtUsd(v, decimals) {
    if (!isFiniteNum(v)) return "--";
    const d = decimals === undefined ? 0 : decimals;
    const sign = v < 0 ? "-" : "";
    return (
      sign +
      "$" +
      Math.abs(v).toLocaleString("en-US", {
        minimumFractionDigits: d,
        maximumFractionDigits: d,
      })
    );
  }

  function fmtSignedUsd(v, decimals) {
    if (!isFiniteNum(v)) return "--";
    const d = decimals === undefined ? 0 : decimals;
    const sign = v > 0 ? "+" : v < 0 ? "-" : "";
    return (
      sign +
      "$" +
      Math.abs(v).toLocaleString("en-US", {
        minimumFractionDigits: d,
        maximumFractionDigits: d,
      })
    );
  }

  function fmtCompactUsd(v) {
    if (!isFiniteNum(v)) return "--";
    const a = Math.abs(v);
    const sign = v < 0 ? "-" : "";
    if (a >= 1e9) return sign + "$" + (a / 1e9).toFixed(2) + "B";
    if (a >= 1e6) return sign + "$" + (a / 1e6).toFixed(2) + "M";
    if (a >= 1e4) return sign + "$" + (a / 1e3).toFixed(1) + "k";
    return fmtUsd(v, 0);
  }

  function fmtPct(v, decimals, signed) {
    if (!isFiniteNum(v)) return "--";
    const d = decimals === undefined ? 2 : decimals;
    const prefix = signed && v > 0 ? "+" : "";
    return prefix + v.toFixed(d) + "%";
  }

  function fmtBp(v, decimals) {
    if (!isFiniteNum(v)) return "--";
    const d = decimals === undefined ? 2 : decimals;
    return v.toFixed(d) + " bp";
  }

  /* ------------------------------------------------------------------ 1. Capital & Risk Lab */
  /**
   * Pure deterministic Capital & Risk What-If scenario engine.
   * Computes projected gross notional, max single-coin notional, modeled net carry range
   * (conservative / base / bull), crash-flatten exit cost (normal 1x / crash 3x / severe 5x),
   * estimated liquidation shock distance %, and safety verdict.
   */
  function computeCapitalScenario(params) {
    const p = params && typeof params === "object" ? params : {};
    const guardrails = Object.assign(
      {},
      DEFAULT_GUARDRAILS,
      p.guardrails && typeof p.guardrails === "object" ? p.guardrails : {}
    );
    const cal = Object.assign(
      {},
      DEFAULT_CALIBRATION,
      p.calibration && typeof p.calibration === "object" ? p.calibration : {}
    );
    const regimes = Object.assign(
      {},
      DEFAULT_CALIBRATION.regimes,
      cal.regimes && typeof cal.regimes === "object" ? cal.regimes : {}
    );
    const carryModel = Object.assign(
      {},
      DEFAULT_CARRY_MODEL,
      p.carry_model && typeof p.carry_model === "object" ? p.carry_model : {}
    );

    const equityUsd = clamp(toNum(p.equity_usd, guardrails.hard_cap_usd), 100, 1e9);
    const carryMult = clamp(toNum(p.carry_mult, guardrails.carry_mult), 0.25, 10.0);
    const grossCap = clamp(toNum(p.gross_cap, guardrails.gross_cap), 0.1, 10.0);
    const coinCapPct = clamp(toNum(p.coin_cap_pct, guardrails.coin_cap_pct), 0.5, 100.0);
    const feeTierBp = clamp(toNum(p.fee_tier_bp, guardrails.fee_tier_bp), 0.0, 50.0);

    /* Projected gross leverage responds smoothly to both carry multiplier and gross cap,
       hitting exactly 2.0x at verified pilot (carry_mult=3.0, gross_cap=2.0) and never
       exceeding gross_cap. */
    const rawDesiredGrossX = 0.50 * carryMult + 0.25 * grossCap;
    const projectedGrossX = Math.min(grossCap, rawDesiredGrossX);
    const grossCapBinding = rawDesiredGrossX > grossCap + 1e-9;

    const projectedGrossNotionalUsd = equityUsd * projectedGrossX;
    const maxSingleCoinNotionalUsd = equityUsd * (coinCapPct / 100.0);

    /* Real-tape $250k crash-flatten calibration:
       At notional = $250k, fee = 4.5 bp, coin_cap = 5%, carry_mult <= 3.0:
         normal_1x = 0.16%, crash_3x = 0.71%, severe_reopen_5x = 1.24%.
       Higher leverage/carry_mult, larger notional, or wider coin caps strictly increase
       depth walk & crowding impact. */
    const refNotional = Math.max(1000, toNum(cal.reference_notional_usd, 250000));
    const refCoinCap = Math.max(1, toNum(cal.reference_coin_cap_pct, 5.0));
    const impactExp = clamp(toNum(cal.impact_exponent, 0.5), 0.25, 1.0);

    const sizeScale = Math.pow(Math.max(1000, projectedGrossNotionalUsd) / refNotional, impactExp);
    const concScale = Math.pow(Math.max(1.0, coinCapPct) / refCoinCap, 0.5);
    const crowdScale = 1.0 + 0.08 * Math.max(0.0, carryMult - guardrails.carry_mult);
    const feePct = feeTierBp / 100.0;

    function calcFlattenRegime(key, fallbackSpread, fallbackImpact, fallbackLabel) {
      const reg = regimes[key] || {};
      const halfSpreadPct = toNum(reg.half_spread_pct, fallbackSpread);
      const refImpactPct = toNum(reg.ref_impact_pct, fallbackImpact);
      const costNotionalPct = feePct + halfSpreadPct + refImpactPct * sizeScale * concScale * crowdScale;
      const costUsd = projectedGrossNotionalUsd * (costNotionalPct / 100.0);
      const costEquityPct = (costUsd / equityUsd) * 100.0;
      return {
        label: reg.label || fallbackLabel,
        cost_notional_pct: roundTo(costNotionalPct, 4),
        cost_bp: roundTo(costNotionalPct * 100.0, 2),
        cost_equity_pct: roundTo(costEquityPct, 4),
        cost_usd: roundTo(costUsd, 2),
      };
    }

    const normalExit = calcFlattenRegime("normal", 0.035, 0.080, "Normal Depth (1x)");
    const crashExit = calcFlattenRegime("crash", 0.105, 0.560, "Crash Liquidity (3x)");
    const severeExit = calcFlattenRegime("severe_reopen", 0.175, 1.020, "Severe Reopen (5x)");

    /* Modeled net carry range (Conservative / Base / Bull):
       Gross carry scales with effective gross (with diminishing returns past 3x),
       minus honest annual turnover fee & normal-depth market impact drag. */
    const effectiveCarryScale =
      projectedGrossX <= 3.0
        ? projectedGrossX / 2.0
        : 1.5 + (projectedGrossX - 3.0) * 0.35;
    const annualTurnoverX = carryModel.annual_turnover_per_gross_x * projectedGrossX;
    const annualFeeDragPct = annualTurnoverX * (feeTierBp / 100.0);
    const annualImpactDragPct = annualTurnoverX * (normalExit.cost_notional_pct - feePct) * 0.45;
    const totalAnnualDragPct = annualFeeDragPct + annualImpactDragPct;

    function buildCarryTier(grossAt2x) {
      const grossAprPct = grossAt2x * effectiveCarryScale;
      const netAprPct = grossAprPct - totalAnnualDragPct;
      return {
        gross_apr_pct: roundTo(grossAprPct, 2),
        net_apr_pct: roundTo(netAprPct, 2),
        net_usd_per_yr: roundTo(equityUsd * (netAprPct / 100.0), 2),
      };
    }

    const carryRange = {
      conservative: buildCarryTier(carryModel.conservative_gross_apr_at_2x_pct),
      base: buildCarryTier(carryModel.base_gross_apr_at_2x_pct),
      bull: buildCarryTier(carryModel.bull_gross_apr_at_2x_pct),
      annual_fee_drag_pct: roundTo(annualFeeDragPct, 2),
      annual_impact_drag_pct: roundTo(annualImpactDragPct, 2),
      total_cost_drag_pct: roundTo(totalAnnualDragPct, 2),
    };

    /* Estimated liquidation shock distance %:
       Maintenance margin + stress beta increase strictly with gross leverage, carry_mult,
       and single-coin concentration, so higher leverage ALWAYS lowers liquidation distance. */
    const maintMarginRate = clamp(toNum(carryModel.maint_margin_rate_of_notional, 0.10), 0.02, 0.50);
    const maintMarginFrac =
      projectedGrossX * maintMarginRate +
      0.015 * Math.max(0.0, (coinCapPct - guardrails.coin_cap_pct) / Math.max(1.0, guardrails.coin_cap_pct));
    const equityBufferFrac = Math.max(0.02, 1.0 - maintMarginFrac);
    const stressBetaX = Math.max(
      0.20,
      0.35 * projectedGrossX + 0.12 * carryMult + 0.02 * coinCapPct
    );
    const liquidationShockDistancePct = (equityBufferFrac / stressBetaX) * 100.0;

    /* Hard cap flags anchored to APEX verified mainnet pilot */
    const hardCapFlags = {
      exceeds_hard_cap_usd: equityUsd > guardrails.hard_cap_usd + 1e-9,
      exceeds_gross_cap: grossCap > guardrails.gross_cap + 1e-9,
      exceeds_coin_cap: coinCapPct > guardrails.coin_cap_pct + 1e-9,
      exceeds_carry_mult: carryMult > guardrails.carry_mult + 1e-9,
      low_liq_buffer: liquidationShockDistancePct < 35.0,
    };

    const breachedGuardrails = [];
    if (hardCapFlags.exceeds_hard_cap_usd) {
      breachedGuardrails.push(
        "Equity (" + fmtCompactUsd(equityUsd) + ") exceeds mainnet pilot HARD_CAP_USD ($5,000)"
      );
    }
    if (hardCapFlags.exceeds_gross_cap) {
      breachedGuardrails.push(
        "Gross cap (" + grossCap.toFixed(1) + "x) exceeds pilot MAX_GROSS (2.0x)"
      );
    }
    if (hardCapFlags.exceeds_coin_cap) {
      breachedGuardrails.push(
        "Single-coin cap (" + coinCapPct.toFixed(1) + "%) exceeds pilot MAX_COIN (5.0%)"
      );
    }
    if (hardCapFlags.exceeds_carry_mult) {
      breachedGuardrails.push(
        "Carry multiplier (" + carryMult.toFixed(2) + "x) exceeds registered pilot 3.0x"
      );
    }
    if (hardCapFlags.low_liq_buffer) {
      breachedGuardrails.push(
        "Estimated liquidation shock distance (" + liquidationShockDistancePct.toFixed(1) + "%) below 35% floor"
      );
    }

    const elevatedReasons = [];
    if (feeTierBp > 5.5) {
      elevatedReasons.push("Fee tier (" + feeTierBp.toFixed(1) + " bp) erodes carry edge");
    }
    if (severeExit.cost_equity_pct >= 1.5) {
      elevatedReasons.push(
        "Severe reopen flatten consumes " + severeExit.cost_equity_pct.toFixed(2) + "% of equity (vs 3% day stop)"
      );
    }
    if (liquidationShockDistancePct < 60.0) {
      elevatedReasons.push(
        "Liquidation shock buffer tightened to " + liquidationShockDistancePct.toFixed(1) + "%"
      );
    }
    if (carryRange.conservative.net_apr_pct <= 0) {
      elevatedReasons.push("Conservative carry regime turns net-negative after fees & slippage");
    }

    let safetyVerdict = "WITHIN_PILOT_GUARDRAILS";
    if (breachedGuardrails.length > 0) {
      safetyVerdict = "EXCEEDS_HARD_CAP";
    } else if (elevatedReasons.length > 0) {
      safetyVerdict = "ELEVATED_RISK";
    }

    let plainEnglish = "";
    if (safetyVerdict === "WITHIN_PILOT_GUARDRAILS") {
      plainEnglish =
        "Configuration sits inside APEX's verified mainnet pilot envelope ($5k cap, 3x carry, 2x gross, 5% per coin). " +
        "A severe 5x reopen flatten costs " +
        severeExit.cost_equity_pct.toFixed(2) +
        "% of equity (" +
        fmtUsd(severeExit.cost_usd, 2) +
        ") with a " +
        liquidationShockDistancePct.toFixed(1) +
        "% modeled shock buffer.";
    } else if (safetyVerdict === "ELEVATED_RISK") {
      plainEnglish =
        "Within pilot hard limits, but risk friction is elevated: " +
        elevatedReasons.join("; ") +
        ". Consider lowering fee tier via passive fills or trimming gross exposure.";
    } else {
      plainEnglish =
        "Simulation exceeds live pilot guardrails (" +
        breachedGuardrails.join("; ") +
        "). Severe reopen flatten costs " +
        severeExit.cost_equity_pct.toFixed(2) +
        "% of equity (" +
        fmtUsd(severeExit.cost_usd, 0) +
        "). Requires formal owner authorization and code-level cap approval before real deployment.";
    }

    return {
      simulation_only: true,
      disclaimer: SIMULATION_LABEL,
      inputs: {
        equity_usd: roundTo(equityUsd, 2),
        carry_mult: roundTo(carryMult, 2),
        gross_cap: roundTo(grossCap, 2),
        coin_cap_pct: roundTo(coinCapPct, 2),
        fee_tier_bp: roundTo(feeTierBp, 2),
      },
      projected_gross_x: roundTo(projectedGrossX, 4),
      gross_cap_binding: grossCapBinding,
      projected_gross_notional_usd: roundTo(projectedGrossNotionalUsd, 2),
      max_single_coin_notional_usd: roundTo(maxSingleCoinNotionalUsd, 2),
      maint_margin_pct_of_equity: roundTo(maintMarginFrac * 100.0, 2),
      modeled_net_carry: carryRange,
      crash_flatten: {
        normal_1x: normalExit,
        crash_3x: crashExit,
        severe_reopen_5x: severeExit,
      },
      liquidation_shock_distance_pct: roundTo(liquidationShockDistancePct, 2),
      hard_cap_flags: hardCapFlags,
      breached_guardrails: breachedGuardrails,
      elevated_reasons: elevatedReasons,
      safety_verdict: safetyVerdict,
      plain_english: plainEnglish,
    };
  }

  /* ------------------------------------------------------------------ 2. Crisis Stress Replay */
  /**
   * Deterministic client-side historical/custom crisis stress replay engine.
   * Returns shock PnL USD & %, forced exit slippage USD, venue custody haircut USD,
   * post-shock margin utilization %, and SURVIVED vs MARGIN_BREACH status.
   */
  function computeStressReplay(portfolio, shock) {
    const port = portfolio && typeof portfolio === "object" ? portfolio : {};
    const sh = shock && typeof shock === "object" ? shock : {};

    /* Accept either raw portfolio params or output directly from computeCapitalScenario */
    const inputs = port.inputs && typeof port.inputs === "object" ? port.inputs : port;
    const equityUsd = clamp(toNum(inputs.equity_usd, toNum(port.equity_usd, 5000)), 100, 1e9);
    const carryMult = clamp(toNum(inputs.carry_mult, toNum(port.carry_mult, 3.0)), 0.25, 10.0);
    const coinCapPct = clamp(toNum(inputs.coin_cap_pct, toNum(port.coin_cap_pct, 5.0)), 0.5, 100.0);
    const feeTierBp = clamp(toNum(inputs.fee_tier_bp, toNum(port.fee_tier_bp, 4.5)), 0.0, 50.0);

    let grossLeverage = toNum(port.gross_leverage, NaN);
    if (!isFiniteNum(grossLeverage)) {
      if (isFiniteNum(port.projected_gross_x)) {
        grossLeverage = port.projected_gross_x;
      } else {
        const gCap = clamp(toNum(inputs.gross_cap, 2.0), 0.1, 10.0);
        grossLeverage = Math.min(gCap, 0.50 * carryMult + 0.25 * gCap);
      }
    }
    grossLeverage = clamp(grossLeverage, 0.0, 20.0);

    const grossNotionalUsd = equityUsd * grossLeverage;
    const maintMarginRate = clamp(toNum(port.maint_margin_rate, 0.125), 0.02, 0.50);
    const marginBreachPct = clamp(toNum(port.margin_breach_pct, 80.0), 20.0, 100.0);
    const dayStopPct = clamp(toNum(port.day_stop_pct, 3.0), 0.5, 50.0);
    const ddStopPct = clamp(toNum(port.dd_stop_pct, 10.0), 1.0, 80.0);

    /* Shock parameters */
    const btcShockPct = toNum(sh.btc_shock_pct, -25.0);
    const altShockPct = toNum(sh.alt_shock_pct, -38.0);
    const basisDispPct = toNum(sh.basis_dispersion_pct, -5.0);
    const fundingFlipBpH = toNum(sh.funding_flip_bp_per_h, -5.0);
    const durationH = Math.max(0.0, toNum(sh.shock_duration_h, 18.0));
    const spreadMult = Math.max(1.0, toNum(sh.spread_mult, 3.0));
    const depthCutFactor = clamp(toNum(sh.depth_cut_factor, 0.25), 0.05, 1.0);
    const exitSlipMult = Math.max(1.0, toNum(sh.exit_slippage_mult, 1.0 / depthCutFactor));
    const venueHaircutPct = clamp(toNum(sh.venue_haircut_pct, 0.0), 0.0, 100.0);
    const singleCoinWipeoutPct = clamp(toNum(sh.single_coin_wipeout_pct, 0.0), 0.0, 100.0);
    const adlUnhedgedFrac = clamp(toNum(sh.adl_unhedged_frac, 0.0), 0.0, 1.0);

    /* 1. Market directional residual + basis/squeeze dispersion */
    const blendedMoveFrac = (0.35 * btcShockPct + 0.65 * altShockPct) / 100.0;
    const netBetaFrac = isFiniteNum(port.net_beta)
      ? port.net_beta
      : Math.min(0.95, 0.075 * carryMult * Math.max(0.5, grossLeverage / 2.0));
    const directionalPnlUsd = equityUsd * netBetaFrac * blendedMoveFrac;

    /* Basis dislocation / short-squeeze dispersion hits gross book */
    const dispersionPnlUsd = grossNotionalUsd * (basisDispPct / 100.0) * 0.45;

    /* 2. Funding flip bleed over shock window */
    const fundingPnlUsd = grossNotionalUsd * (fundingFlipBpH / BPS_SCALE) * durationH * 0.5;

    /* 3. Single-coin wipeout capped directly by coin_cap_pct */
    const singleCoinLossUsd =
      -equityUsd * (coinCapPct / 100.0) * (singleCoinWipeoutPct / 100.0) * 0.55;

    /* 4. ADL forced unhedge loss (winning leg auto-deleveraged during cascade) */
    const adlLossUsd =
      -grossNotionalUsd * adlUnhedgedFrac * Math.abs(blendedMoveFrac) * 0.35;

    const marketShockPnlUsd =
      directionalPnlUsd + dispersionPnlUsd + fundingPnlUsd + singleCoinLossUsd + adlLossUsd;

    /* 5. Forced exit slippage anchored to $250k real-tape depth model */
    const sizeScale = Math.pow(Math.max(1000, grossNotionalUsd) / 250000.0, 0.5);
    const concScale = Math.pow(Math.max(1.0, coinCapPct) / 5.0, 0.5);
    const feeFrac = feeTierBp / BPS_SCALE;
    const spreadFrac = 0.00035 * spreadMult;
    const impactFrac = 0.00080 * exitSlipMult * sizeScale * concScale;
    const forcedExitSlippageUsd = grossNotionalUsd * (feeFrac + spreadFrac + impactFrac);

    /* 6. Exchange / collateral custody haircut (e.g., FTX insolvency or USDC depeg) */
    const venueHaircutUsd = equityUsd * (venueHaircutPct / 100.0);

    /* Net equity & margin utilization */
    const rawTotalPnlUsd = marketShockPnlUsd - forcedExitSlippageUsd - venueHaircutUsd;
    const postShockEquityUsd = Math.max(0.0, equityUsd + rawTotalPnlUsd);
    const shockPnlUsd = postShockEquityUsd - equityUsd;
    const shockPnlPct = (shockPnlUsd / equityUsd) * 100.0;

    const maintMarginUsd = grossNotionalUsd * maintMarginRate;
    const postShockMarginUtilPct =
      postShockEquityUsd > 1e-6
        ? Math.min(999.9, (maintMarginUsd / postShockEquityUsd) * 100.0)
        : 999.9;

    const marginBreached =
      postShockEquityUsd <= 1e-6 || postShockMarginUtilPct >= marginBreachPct;
    const status = marginBreached ? "MARGIN_BREACH" : "SURVIVED";

    const dayStopTripped = shockPnlPct <= -dayStopPct;
    const ddStopTripped = shockPnlPct <= -ddStopPct;

    const shockName = String(sh.name || sh.id || "Custom Stress Shock");
    let plainEnglish = "";
    if (status === "MARGIN_BREACH") {
      plainEnglish =
        "MARGIN BREACH under " +
        shockName +
        ": post-shock margin utilization hits " +
        postShockMarginUtilPct.toFixed(1) +
        "% (past APEX's " +
        marginBreachPct.toFixed(0) +
        "% ceiling) with " +
        fmtPct(shockPnlPct, 1, true) +
        " equity drawdown. Reduce gross leverage or single-coin concentration.";
    } else {
      plainEnglish =
        "SURVIVED " +
        shockName +
        ": ending equity " +
        fmtUsd(postShockEquityUsd, 0) +
        " (" +
        fmtPct(shockPnlPct, 1, true) +
        "), margin utilization " +
        postShockMarginUtilPct.toFixed(1) +
        "% (below " +
        marginBreachPct.toFixed(0) +
        "% cap)." +
        (ddStopTripped
          ? " APEX 10% drawdown kill switch triggers flatten & hold."
          : dayStopTripped
          ? " APEX 3% daily loss kill switch triggers flatten & hold."
          : " Stays inside daily & drawdown kill switches.");
    }

    return {
      simulation_only: true,
      disclaimer: SIMULATION_LABEL,
      shock_id: String(sh.id || "custom"),
      shock_name: shockName,
      status: status,
      pre_shock_equity_usd: roundTo(equityUsd, 2),
      post_shock_equity_usd: roundTo(postShockEquityUsd, 2),
      gross_leverage: roundTo(grossLeverage, 2),
      gross_notional_usd: roundTo(grossNotionalUsd, 2),
      shock_pnl_usd: roundTo(shockPnlUsd, 2),
      shock_pnl_pct: roundTo(shockPnlPct, 2),
      market_shock_pnl_usd: roundTo(marketShockPnlUsd, 2),
      forced_exit_slippage_usd: roundTo(forcedExitSlippageUsd, 2),
      venue_haircut_usd: roundTo(venueHaircutUsd, 2),
      maint_margin_usd: roundTo(maintMarginUsd, 2),
      post_shock_margin_util_pct: roundTo(postShockMarginUtilPct, 2),
      margin_breach_threshold_pct: roundTo(marginBreachPct, 1),
      day_stop_tripped: dayStopTripped,
      dd_stop_tripped: ddStopTripped,
      breakdown: {
        directional_pnl_usd: roundTo(directionalPnlUsd, 2),
        dispersion_pnl_usd: roundTo(dispersionPnlUsd, 2),
        funding_pnl_usd: roundTo(fundingPnlUsd, 2),
        single_coin_loss_usd: roundTo(singleCoinLossUsd, 2),
        adl_loss_usd: roundTo(adlLossUsd, 2),
        forced_exit_slippage_usd: roundTo(-forcedExitSlippageUsd, 2),
        venue_haircut_usd: roundTo(-venueHaircutUsd, 2),
      },
      plain_english: plainEnglish,
    };
  }

  /* ------------------------------------------------------------------ 3. Multi-Venue SOR Preview */
  function sanitizeLevels(rawLevels, descending) {
    if (!Array.isArray(rawLevels)) return [];
    const agg = new Map();
    for (let i = 0; i < rawLevels.length; i++) {
      const lv = rawLevels[i];
      let pxRaw;
      let szRaw;
      if (Array.isArray(lv) && lv.length >= 2) {
        pxRaw = lv[0];
        szRaw = lv[1];
      } else if (lv && typeof lv === "object") {
        pxRaw = lv.px !== undefined ? lv.px : lv.price;
        szRaw = lv.sz !== undefined ? lv.sz : (lv.size !== undefined ? lv.size : lv.qty);
      } else {
        continue;
      }
      const px = toNum(pxRaw, NaN);
      const sz = toNum(szRaw, NaN);
      if (!(px > 0) || !(sz > 0)) continue;
      agg.set(px, (agg.get(px) || 0) + sz);
    }
    const out = [];
    agg.forEach(function (sz, px) {
      if (sz > 0) out.push([px, sz]);
    });
    out.sort(function (a, b) {
      return descending ? b[0] - a[0] : a[0] - b[0];
    });
    return out;
  }

  function normalizeVenueList(venuesInput) {
    const list = [];
    if (Array.isArray(venuesInput)) {
      for (let i = 0; i < venuesInput.length; i++) {
        const v = venuesInput[i];
        if (!v || typeof v !== "object") continue;
        list.push(v);
      }
    } else if (venuesInput && typeof venuesInput === "object") {
      const keys = Object.keys(venuesInput).sort();
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        const v = venuesInput[k];
        if (!v || typeof v !== "object") continue;
        list.push(Object.assign({ id: k, name: k }, v));
      }
    }
    const cleaned = [];
    for (let i = 0; i < list.length; i++) {
      const v = list[i];
      if (v.enabled === false) continue;
      const bids = sanitizeLevels(v.bids, true);
      const asks = sanitizeLevels(v.asks, false);
      if (!bids.length && !asks.length) continue;
      const id = String(v.id || v.name || "venue_" + i);
      const name = String(v.name || v.id || "Venue " + (i + 1));
      const feeBp = Math.max(0, toNum(v.fee_bp, 4.5));
      cleaned.push({
        id: id,
        name: name,
        fee_bp: feeBp,
        maker_bp: Math.max(0, toNum(v.maker_bp, 1.5)),
        order_path: String(v.order_path || "none"),
        bids: bids,
        asks: asks,
        best_bid: bids.length ? bids[0][0] : null,
        best_ask: asks.length ? asks[0][0] : null,
      });
    }
    return cleaned;
  }

  function walkVenueForQty(levels, targetQty, feeBp, isBuy, refMid) {
    let remQty = targetQty;
    let filledQty = 0;
    let grossUsd = 0;
    let feeUsd = 0;
    let levelsConsumed = 0;
    let worstPx = null;

    for (let i = 0; i < levels.length && remQty > 1e-12; i++) {
      const px = levels[i][0];
      const sz = levels[i][1];
      const takeQty = Math.min(remQty, sz);
      if (!(takeQty > 0)) continue;
      const takeUsd = takeQty * px;
      filledQty += takeQty;
      grossUsd += takeUsd;
      feeUsd += takeUsd * (feeBp / BPS_SCALE);
      levelsConsumed += 1;
      worstPx = px;
      remQty -= takeQty;
    }

    if (!(filledQty > 0)) {
      return {
        filled_qty: 0,
        fill_pct: 0,
        gross_usd: 0,
        fee_usd: 0,
        all_in_usd: 0,
        vwap: null,
        all_in_price: null,
        slippage_bp: null,
        fee_bp: feeBp,
        all_in_cost_bp: null,
        levels_consumed: 0,
        worst_px: null,
        fully_filled: false,
      };
    }

    const vwap = grossUsd / filledQty;
    const allInUsd = isBuy ? grossUsd + feeUsd : grossUsd - feeUsd;
    const allInPrice = allInUsd / filledQty;
    const slippageBp = isBuy
      ? ((vwap - refMid) / refMid) * BPS_SCALE
      : ((refMid - vwap) / refMid) * BPS_SCALE;
    const allInCostBp = isBuy
      ? ((allInPrice - refMid) / refMid) * BPS_SCALE
      : ((refMid - allInPrice) / refMid) * BPS_SCALE;
    const fullyFilled = remQty <= Math.max(1e-10, targetQty * 1e-10);
    const fillPct = fullyFilled ? 100.0 : clamp((filledQty / targetQty) * 100.0, 0.0, 100.0);

    return {
      filled_qty: filledQty,
      fill_pct: fillPct,
      gross_usd: grossUsd,
      fee_usd: feeUsd,
      all_in_usd: allInUsd,
      vwap: vwap,
      all_in_price: allInPrice,
      slippage_bp: slippageBp,
      fee_bp: feeBp,
      all_in_cost_bp: allInCostBp,
      levels_consumed: levelsConsumed,
      worst_px: worstPx,
      fully_filled: fullyFilled,
    };
  }

  /**
   * Globally optimal fee-adjusted multi-venue L2 Smart Order Router comparator.
   * Compares Best Single Venue vs Optimal Multi-Venue Split for exact base quantity
   * ``target_qty = tradeUsd / ref_mid``. Because the greedy fee-adjusted level sweep
   * solves the convex separable allocation problem globally, optimal split all-in cost
   * is mathematically guaranteed <= every single venue's all-in cost.
   */
  function computeSorSplitPreview(tradeUsd, side, venuesInput) {
    const cleanSide = String(side || "buy").toLowerCase() === "sell" ? "sell" : "buy";
    const isBuy = cleanSide === "buy";
    const reqUsd = Math.max(0, toNum(tradeUsd, 0));
    const venues = normalizeVenueList(venuesInput);

    if (!venues.length || !(reqUsd > 0)) {
      return {
        simulation_only: true,
        disclaimer: SIMULATION_LABEL,
        side: cleanSide,
        trade_usd: roundTo(reqUsd, 2),
        ref_mid: null,
        target_qty: 0,
        best_single_venue: null,
        optimal_split: {
          filled_qty: 0,
          fill_pct: 0,
          total_notional_usd: 0,
          total_fee_usd: 0,
          total_all_in_usd: 0,
          blended_vwap: null,
          all_in_price: null,
          all_in_cost_bp: null,
          slippage_bp: null,
          weighted_fee_bp: null,
          active_venues: 0,
          allocations: [],
        },
        single_venue_results: [],
        savings_bp: 0,
        savings_usd: 0,
        additional_liquidity_usd: 0,
        plain_english: "Enable at least one venue with valid L2 depth and a positive trade size.",
      };
    }

    /* Consolidated NBBO reference mid */
    let nbboBid = null;
    let nbboAsk = null;
    for (let i = 0; i < venues.length; i++) {
      if (venues[i].best_bid !== null && (nbboBid === null || venues[i].best_bid > nbboBid)) {
        nbboBid = venues[i].best_bid;
      }
      if (venues[i].best_ask !== null && (nbboAsk === null || venues[i].best_ask < nbboAsk)) {
        nbboAsk = venues[i].best_ask;
      }
    }
    let refMid = null;
    if (nbboBid !== null && nbboAsk !== null) {
      refMid = 0.5 * (nbboBid + nbboAsk);
    } else if (nbboAsk !== null) {
      refMid = nbboAsk;
    } else if (nbboBid !== null) {
      refMid = nbboBid;
    }
    if (!(refMid > 0)) {
      return {
        simulation_only: true,
        disclaimer: SIMULATION_LABEL,
        side: cleanSide,
        trade_usd: roundTo(reqUsd, 2),
        ref_mid: null,
        target_qty: 0,
        best_single_venue: null,
        optimal_split: {
          filled_qty: 0,
          fill_pct: 0,
          total_notional_usd: 0,
          total_fee_usd: 0,
          total_all_in_usd: 0,
          blended_vwap: null,
          all_in_price: null,
          all_in_cost_bp: null,
          slippage_bp: null,
          weighted_fee_bp: null,
          active_venues: 0,
          allocations: [],
        },
        single_venue_results: [],
        savings_bp: 0,
        savings_usd: 0,
        additional_liquidity_usd: 0,
        plain_english: "No valid L2 price levels available for the chosen side.",
      };
    }

    const targetQty = reqUsd / refMid;

    /* 1. Evaluate each venue solo */
    const singleResults = [];
    for (let i = 0; i < venues.length; i++) {
      const v = venues[i];
      const bookSide = isBuy ? v.asks : v.bids;
      const res = walkVenueForQty(bookSide, targetQty, v.fee_bp, isBuy, refMid);
      singleResults.push({
        id: v.id,
        name: v.name,
        order_path: v.order_path,
        fee_bp: roundTo(v.fee_bp, 2),
        filled_qty: roundTo(res.filled_qty, 8),
        fill_pct: roundTo(res.fill_pct, 2),
        fully_filled: res.fully_filled,
        gross_usd: roundTo(res.gross_usd, 2),
        fee_usd: roundTo(res.fee_usd, 2),
        all_in_usd: roundTo(res.all_in_usd, 2),
        vwap: res.vwap !== null ? roundTo(res.vwap, 4) : null,
        all_in_price: res.all_in_price !== null ? roundTo(res.all_in_price, 6) : null,
        slippage_bp: res.slippage_bp !== null ? roundTo(res.slippage_bp, 3) : null,
        all_in_cost_bp: res.all_in_cost_bp !== null ? roundTo(res.all_in_cost_bp, 3) : null,
        levels_consumed: res.levels_consumed,
        _raw: res,
      });
    }

    /* Best single venue: prioritize highest fill_pct (100% first), then lowest all-in cost bp */
    const viableSingles = singleResults.filter(function (r) {
      return r._raw.filled_qty > 0;
    });
    viableSingles.sort(function (a, b) {
      if (a.fully_filled !== b.fully_filled) return a.fully_filled ? -1 : 1;
      if (Math.abs(b._raw.fill_pct - a._raw.fill_pct) > 1e-6) {
        return b._raw.fill_pct - a._raw.fill_pct;
      }
      if (a._raw.all_in_cost_bp !== b._raw.all_in_cost_bp) {
        return a._raw.all_in_cost_bp - b._raw.all_in_cost_bp;
      }
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    const bestSingle = viableSingles.length ? viableSingles[0] : null;

    /* 2. Globally optimal multi-venue split via fee-adjusted marginal price sweep */
    const mergedLevels = [];
    for (let i = 0; i < venues.length; i++) {
      const v = venues[i];
      const bookSide = isBuy ? v.asks : v.bids;
      const feeMult = isBuy ? 1.0 + v.fee_bp / BPS_SCALE : 1.0 - v.fee_bp / BPS_SCALE;
      for (let j = 0; j < bookSide.length; j++) {
        const px = bookSide[j][0];
        const sz = bookSide[j][1];
        mergedLevels.push({
          venue_id: v.id,
          venue_name: v.name,
          fee_bp: v.fee_bp,
          px: px,
          sz: sz,
          eff_px: px * feeMult,
        });
      }
    }

    mergedLevels.sort(function (a, b) {
      if (a.eff_px !== b.eff_px) {
        return isBuy ? a.eff_px - b.eff_px : b.eff_px - a.eff_px;
      }
      if (a.fee_bp !== b.fee_bp) return a.fee_bp - b.fee_bp;
      return a.venue_id < b.venue_id ? -1 : a.venue_id > b.venue_id ? 1 : 0;
    });

    function sweepMerged(qtyLimit) {
      let rem = qtyLimit;
      let totalQty = 0;
      let totalGrossUsd = 0;
      let totalFeeUsd = 0;
      const byVenue = new Map();

      for (let i = 0; i < mergedLevels.length && rem > 1e-12; i++) {
        const lv = mergedLevels[i];
        const takeQty = Math.min(rem, lv.sz);
        if (!(takeQty > 0)) continue;
        const takeUsd = takeQty * lv.px;
        const takeFee = takeUsd * (lv.fee_bp / BPS_SCALE);
        totalQty += takeQty;
        totalGrossUsd += takeUsd;
        totalFeeUsd += takeFee;
        rem -= takeQty;

        let acc = byVenue.get(lv.venue_id);
        if (!acc) {
          acc = {
            id: lv.venue_id,
            name: lv.venue_name,
            fee_bp: lv.fee_bp,
            qty: 0,
            notional_usd: 0,
            fee_usd: 0,
            levels_consumed: 0,
          };
          byVenue.set(lv.venue_id, acc);
        }
        acc.qty += takeQty;
        acc.notional_usd += takeUsd;
        acc.fee_usd += takeFee;
        acc.levels_consumed += 1;
      }

      const allInUsd = isBuy ? totalGrossUsd + totalFeeUsd : totalGrossUsd - totalFeeUsd;
      const vwap = totalQty > 0 ? totalGrossUsd / totalQty : null;
      const allInPrice = totalQty > 0 ? allInUsd / totalQty : null;
      const allInCostBp =
        allInPrice !== null
          ? isBuy
            ? ((allInPrice - refMid) / refMid) * BPS_SCALE
            : ((refMid - allInPrice) / refMid) * BPS_SCALE
          : null;
      const slippageBp =
        vwap !== null
          ? isBuy
            ? ((vwap - refMid) / refMid) * BPS_SCALE
            : ((refMid - vwap) / refMid) * BPS_SCALE
          : null;
      const weightedFeeBp = totalGrossUsd > 0 ? (totalFeeUsd / totalGrossUsd) * BPS_SCALE : 0;
      const fullyFilled = rem <= Math.max(1e-10, qtyLimit * 1e-10);
      const fillPct = fullyFilled ? 100.0 : clamp((totalQty / qtyLimit) * 100.0, 0.0, 100.0);

      return {
        filled_qty: totalQty,
        fill_pct: fillPct,
        fully_filled: fullyFilled,
        total_notional_usd: totalGrossUsd,
        total_fee_usd: totalFeeUsd,
        total_all_in_usd: allInUsd,
        blended_vwap: vwap,
        all_in_price: allInPrice,
        all_in_cost_bp: allInCostBp,
        slippage_bp: slippageBp,
        weighted_fee_bp: weightedFeeBp,
        byVenue: byVenue,
      };
    }

    const opt = sweepMerged(targetQty);

    /* Apples-to-apples savings comparison against best single venue */
    let savingsBpRaw = 0;
    let savingsUsdRaw = 0;
    let additionalLiquidityUsd = 0;

    if (bestSingle && opt.filled_qty > 0) {
      if (Math.abs(bestSingle._raw.filled_qty - opt.filled_qty) <= Math.max(1e-9, targetQty * 1e-9)) {
        savingsBpRaw = Math.max(0, bestSingle._raw.all_in_cost_bp - opt.all_in_cost_bp);
        savingsUsdRaw = Math.max(
          0,
          isBuy
            ? bestSingle._raw.all_in_usd - opt.total_all_in_usd
            : opt.total_all_in_usd - bestSingle._raw.all_in_usd
        );
      } else {
        /* Multi-venue filled strictly more quantity than any single venue: compare on matched qty */
        const matchedQty = Math.min(bestSingle._raw.filled_qty, opt.filled_qty);
        const optMatched = sweepMerged(matchedQty);
        savingsBpRaw = Math.max(0, bestSingle._raw.all_in_cost_bp - optMatched.all_in_cost_bp);
        savingsUsdRaw = Math.max(
          0,
          isBuy
            ? bestSingle._raw.all_in_usd - optMatched.total_all_in_usd
            : optMatched.total_all_in_usd - bestSingle._raw.all_in_usd
        );
        additionalLiquidityUsd = Math.max(0, opt.total_notional_usd - bestSingle._raw.gross_usd);
      }
    }

    const allocations = [];
    for (let i = 0; i < venues.length; i++) {
      const v = venues[i];
      const acc = opt.byVenue.get(v.id);
      if (!acc || !(acc.qty > 0)) continue;
      const vVwap = acc.notional_usd / acc.qty;
      const vAllInUsd = isBuy ? acc.notional_usd + acc.fee_usd : acc.notional_usd - acc.fee_usd;
      const vAllInPx = vAllInUsd / acc.qty;
      const vAllInBp = isBuy
        ? ((vAllInPx - refMid) / refMid) * BPS_SCALE
        : ((refMid - vAllInPx) / refMid) * BPS_SCALE;
      allocations.push({
        id: acc.id,
        name: acc.name,
        fee_bp: roundTo(acc.fee_bp, 2),
        qty: roundTo(acc.qty, 8),
        notional_usd: roundTo(acc.notional_usd, 2),
        share_pct: roundTo((acc.qty / opt.filled_qty) * 100.0, 2),
        fee_usd: roundTo(acc.fee_usd, 2),
        vwap: roundTo(vVwap, 4),
        all_in_cost_bp: roundTo(vAllInBp, 3),
        levels_consumed: acc.levels_consumed,
      });
    }
    allocations.sort(function (a, b) {
      return b.notional_usd - a.notional_usd;
    });

    /* Strip internal _raw from public return objects */
    const cleanSingleResults = singleResults.map(function (r) {
      return {
        id: r.id,
        name: r.name,
        order_path: r.order_path,
        fee_bp: r.fee_bp,
        filled_qty: r.filled_qty,
        fill_pct: r.fill_pct,
        fully_filled: r.fully_filled,
        gross_usd: r.gross_usd,
        fee_usd: r.fee_usd,
        all_in_usd: r.all_in_usd,
        vwap: r.vwap,
        all_in_price: r.all_in_price,
        slippage_bp: r.slippage_bp,
        all_in_cost_bp: r.all_in_cost_bp,
        levels_consumed: r.levels_consumed,
      };
    });
    const cleanBestSingle = bestSingle
      ? cleanSingleResults.find(function (x) {
          return x.id === bestSingle.id;
        })
      : null;

    const savingsBp = roundTo(savingsBpRaw, 3);
    const savingsUsd = roundTo(savingsUsdRaw, 2);

    let plainEnglish = "";
    if (!cleanBestSingle) {
      plainEnglish = "No venue had resting liquidity on the requested side.";
    } else if (allocations.length <= 1) {
      plainEnglish =
        cleanBestSingle.name +
        " captures 100% of this " +
        fmtCompactUsd(reqUsd) +
        " " +
        cleanSide.toUpperCase() +
        " order at " +
        fmtBp(opt.all_in_cost_bp, 2) +
        " all-in cost because its fee-adjusted top-of-book covers the full size cheaper than splitting.";
    } else {
      plainEnglish =
        "Splitting " +
        fmtCompactUsd(reqUsd) +
        " " +
        cleanSide.toUpperCase() +
        " across " +
        allocations.length +
        " venues lowers all-in execution cost from " +
        fmtBp(cleanBestSingle.all_in_cost_bp, 2) +
        " (" +
        cleanBestSingle.name +
        " solo) to " +
        fmtBp(opt.all_in_cost_bp, 2) +
        " — saving " +
        fmtBp(savingsBp, 2) +
        " (" +
        fmtUsd(savingsUsd, 2) +
        " per trade)." +
        (additionalLiquidityUsd > 1
          ? " SOR also unlocks " + fmtCompactUsd(additionalLiquidityUsd) + " of extra fillable liquidity."
          : "");
    }

    return {
      simulation_only: true,
      disclaimer: SIMULATION_LABEL,
      side: cleanSide,
      trade_usd: roundTo(reqUsd, 2),
      ref_mid: roundTo(refMid, 4),
      target_qty: roundTo(targetQty, 8),
      best_single_venue: cleanBestSingle,
      optimal_split: {
        filled_qty: roundTo(opt.filled_qty, 8),
        fill_pct: roundTo(opt.fill_pct, 2),
        fully_filled: opt.fully_filled,
        total_notional_usd: roundTo(opt.total_notional_usd, 2),
        total_fee_usd: roundTo(opt.total_fee_usd, 2),
        total_all_in_usd: roundTo(opt.total_all_in_usd, 2),
        blended_vwap: opt.blended_vwap !== null ? roundTo(opt.blended_vwap, 4) : null,
        all_in_price: opt.all_in_price !== null ? roundTo(opt.all_in_price, 6) : null,
        all_in_cost_bp: opt.all_in_cost_bp !== null ? roundTo(opt.all_in_cost_bp, 3) : null,
        slippage_bp: opt.slippage_bp !== null ? roundTo(opt.slippage_bp, 3) : null,
        weighted_fee_bp: roundTo(opt.weighted_fee_bp, 3),
        active_venues: allocations.length,
        allocations: allocations,
      },
      single_venue_results: cleanSingleResults,
      savings_bp: savingsBp,
      savings_usd: savingsUsd,
      additional_liquidity_usd: roundTo(additionalLiquidityUsd, 2),
      plain_english: plainEnglish,
    };
  }

  /* ------------------------------------------------------------------ Scoped Studio Styles */
  const STUDIO_CSS = [
    ".sim-studio{display:flex;flex-direction:column;gap:16px;color:var(--text,#e4e9dc);font-family:var(--sans,system-ui,sans-serif);}",
    ".sim-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:12px;padding:18px 20px;border-radius:var(--r,14px);background:linear-gradient(180deg,rgba(214,251,62,.05),rgba(13,15,13,.88));border:1px solid var(--edge,#272d24);}",
    ".sim-head-title{display:flex;flex-direction:column;gap:4px;min-width:0;}",
    ".sim-head-title h2{font-family:var(--num,sans-serif);font-size:21px;font-weight:700;letter-spacing:.01em;margin:0;color:var(--text,#e4e9dc);}",
    ".sim-head-title p{margin:0;font-size:13px;color:var(--soft,#a3ad9b);max-width:740px;}",
    ".sim-badge-sim{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;background:var(--warn-bg,#2a2410);border:1px solid rgba(255,207,112,.4);color:var(--warn,#ffcf70);font-size:11.5px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;white-space:nowrap;}",
    ".sim-tabs{display:flex;flex-wrap:wrap;gap:8px;padding:4px;background:var(--card,#0d0f0d);border:1px solid var(--line,#1f241d);border-radius:12px;}",
    ".sim-tab{flex:1 1 170px;min-height:42px;padding:8px 14px;border-radius:9px;border:1px solid transparent;background:transparent;color:var(--soft,#a3ad9b);font:600 13px var(--sans,sans-serif);cursor:pointer;text-align:center;transition:background .15s,color .15s,border-color .15s;}",
    ".sim-tab:hover{color:var(--text,#e4e9dc);background:var(--hover,#151915);}",
    ".sim-tab[aria-selected='true']{background:rgba(214,251,62,.14);border-color:var(--acid,#d6fb3e);color:var(--acid,#d6fb3e);}",
    ".sim-panel{display:flex;flex-direction:column;gap:14px;}",
    ".sim-grid-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;}",
    ".sim-grid-3{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;}",
    ".sim-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;}",
    ".sim-kpi{background:var(--card,#0d0f0d);border:1px solid var(--line,#1f241d);border-radius:12px;padding:14px 16px;display:flex;flex-direction:column;gap:5px;min-width:0;}",
    ".sim-kpi .sim-lbl{font-size:11.5px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted,#8d9686);font-weight:600;}",
    ".sim-kpi .sim-val{font-family:var(--num,sans-serif);font-variant-numeric:tabular-nums;font-size:24px;font-weight:700;line-height:1.15;color:var(--text,#e4e9dc);overflow-wrap:anywhere;}",
    ".sim-kpi .sim-sub{font-size:12px;color:var(--soft,#a3ad9b);}",
    ".sim-card{background:var(--card,#0d0f0d);border:1px solid var(--line,#1f241d);border-radius:var(--r,14px);padding:16px 18px;display:flex;flex-direction:column;gap:12px;min-width:0;}",
    ".sim-card h3{margin:0;font-size:14.5px;font-weight:650;color:var(--text,#e4e9dc);display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;}",
    ".sim-presets{display:flex;flex-wrap:wrap;gap:8px;}",
    ".sim-chip{min-height:36px;padding:6px 12px;border-radius:999px;border:1px solid var(--edge,#272d24);background:var(--raise,#111410);color:var(--text2,#c9d1c0);font:600 12.5px var(--sans,sans-serif);cursor:pointer;}",
    ".sim-chip:hover{border-color:var(--acid,#d6fb3e);color:var(--text,#e4e9dc);}",
    ".sim-chip.on{background:var(--acid,#d6fb3e);border-color:var(--acid,#d6fb3e);color:var(--bg,#060706);}",
    ".sim-sliders{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;}",
    ".sim-slider-box{background:var(--raise,#111410);border:1px solid var(--line,#1f241d);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:4px;}",
    ".sim-slider-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:12.5px;}",
    ".sim-slider-head label{font-weight:600;color:var(--text2,#c9d1c0);}",
    ".sim-slider-val{font-family:var(--mono,monospace);font-variant-numeric:tabular-nums;font-weight:700;color:var(--acid,#d6fb3e);}",
    ".sim-slider-box input[type='range']{width:100%;accent-color:var(--acid,#d6fb3e);min-height:34px;margin:0;cursor:pointer;}",
    ".sim-slider-foot{display:flex;justify-content:space-between;font-size:11px;color:var(--muted,#8d9686);}",
    ".sim-verdict{padding:12px 16px;border-radius:12px;border:1px solid var(--edge,#272d24);border-left:4px solid var(--acid,#d6fb3e);background:var(--raise,#111410);display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;}",
    ".sim-verdict.warn{border-left-color:var(--warn,#ffcf70);background:var(--warn-bg,#2a2410);}",
    ".sim-verdict.bad{border-left-color:var(--danger,#ff4f5e);background:var(--bad-bg,#2a1013);}",
    ".sim-explain{padding:12px 14px;border-radius:10px;background:rgba(156,195,255,.06);border:1px solid rgba(156,195,255,.22);color:var(--text2,#c9d1c0);font-size:13px;line-height:1.5;}",
    ".sim-explain b{color:var(--info,#9cc3ff);}",
    ".sim-bars{display:flex;flex-direction:column;gap:9px;}",
    ".sim-bar-row{display:grid;grid-template-columns:150px minmax(0,1fr) 130px;gap:10px;align-items:center;font-size:12.5px;}",
    ".sim-track{height:10px;border-radius:5px;background:var(--line,#1f241d);overflow:hidden;position:relative;}",
    ".sim-fill{height:100%;border-radius:5px;background:var(--acid,#d6fb3e);}",
    ".sim-fill.warn{background:var(--warn,#ffcf70);}",
    ".sim-fill.bad{background:var(--danger,#ff4f5e);}",
    ".sim-fill.info{background:var(--info,#9cc3ff);}",
    ".sim-fill.cyan{background:#38e8d6;}",
    ".sim-pill{display:inline-flex;align-items:center;padding:3px 9px;border-radius:999px;font-size:11.5px;font-weight:700;letter-spacing:.03em;white-space:nowrap;background:var(--muted-bg,#1a1d19);color:var(--soft,#a3ad9b);}",
    ".sim-pill.ok{background:var(--ok-bg,#1d2a0c);color:var(--acid,#d6fb3e);}",
    ".sim-pill.warn{background:var(--warn-bg,#2a2410);color:var(--warn,#ffcf70);}",
    ".sim-pill.bad{background:var(--bad-bg,#2a1013);color:var(--down,#ff8a94);}",
    ".sim-pill.info{background:var(--info-bg,#0f1a2a);color:var(--info,#9cc3ff);}",
    ".sim-strat-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px;}",
    ".sim-strat-card{background:var(--raise,#111410);border:1px solid var(--edge,#272d24);border-radius:12px;padding:14px 16px;display:flex;flex-direction:column;gap:8px;}",
    ".sim-strat-top{display:flex;justify-content:space-between;align-items:flex-start;gap:8px;}",
    ".sim-strat-name{font-size:15px;font-weight:700;color:var(--text,#e4e9dc);}",
    ".sim-strat-meta{display:flex;flex-wrap:wrap;gap:6px;font-size:11.5px;color:var(--muted,#8d9686);}",
    ".sim-strat-edge{font-size:13px;color:var(--text2,#c9d1c0);line-height:1.45;margin:0;}",
    ".sim-strat-kv{display:flex;flex-direction:column;gap:4px;font-size:12px;padding-top:6px;border-top:1px solid var(--line,#1f241d);color:var(--soft,#a3ad9b);}",
    ".sim-strat-kv b{color:var(--text,#e4e9dc);}",
    ".sim-table-wrap{overflow-x:auto;}",
    ".sim-table{width:100%;border-collapse:collapse;font-size:12.5px;}",
    ".sim-table th{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line,#1f241d);color:var(--muted,#8d9686);font-weight:600;white-space:nowrap;}",
    ".sim-table td{padding:8px 10px;border-bottom:1px solid var(--line2,#151915);vertical-align:middle;}",
    ".sim-table th.n,.sim-table td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;}",
    ".sim-search{min-height:40px;padding:0 12px;border-radius:10px;border:1px solid var(--edge,#272d24);background:var(--raise,#111410);color:var(--text,#e4e9dc);font:13.5px var(--sans,sans-serif);min-width:220px;flex:1 1 220px;}",
    "@media(max-width:980px){.sim-kpis{grid-template-columns:repeat(2,minmax(0,1fr));}.sim-grid-2,.sim-grid-3{grid-template-columns:1fr;}}",
    "@media(max-width:699px){.sim-tab,.sim-chip{min-height:44px;}.sim-bar-row{grid-template-columns:minmax(0,1fr);gap:4px;}.sim-verdict > div:first-child{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;line-height:1.4;}.sim-verdict > div:first-child > *{margin-left:0 !important;}}",
  ].join("\n");

  function injectStyles(container) {
    const doc = container && container.ownerDocument ? container.ownerDocument : typeof document !== "undefined" ? document : null;
    if (!doc || !doc.head || typeof doc.createElement !== "function") return;
    if (typeof doc.getElementById === "function" && doc.getElementById("apex-sim-studio-style")) return;
    try {
      const styleEl = doc.createElement("style");
      styleEl.id = "apex-sim-studio-style";
      styleEl.textContent = STUDIO_CSS;
      doc.head.appendChild(styleEl);
    } catch (e) {
      /* ignore in synthetic DOM hosts */
    }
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
    return '<span class="fos-pill' + fosToneCls(tone) + '">' + escapeHtml(label) + "</span>";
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
      '<div class="fos-kpi' + t + '"' + (key ? ' data-fos-kpi="' + escapeHtml(key) + '"' : "") + ">" +
      '<span class="fos-k">' + escapeHtml(label) + "</span>" +
      '<span class="fos-num fos-num-md fos-kpi-v">' + escapeHtml(value) + "</span>" +
      (sub ? '<span class="fos-sub">' + escapeHtml(sub) + "</span>" : "") +
      "</div>"
    );
  }

  function fosStrip(id, title, pillsHtml, kpisHtml, noteText) {
    return (
      '<section class="fos-console fos-strip" data-fos-strip="' + escapeHtml(id) + '" aria-label="' + escapeHtml(title) + '">' +
      '<div class="fos-head"><h2 class="fos-title"><span class="fos-idx">3-SEC</span> ' + escapeHtml(title) + "</h2>" +
      pillsHtml + "</div>" +
      '<div class="fos-kpis fos-kpi-grid">' + kpisHtml + "</div>" +
      (noteText ? '<div class="fos-prov">' + escapeHtml(noteText) + "</div>" : "") +
      "</section>"
    );
  }

  function fosDrawer(id, title, countLabel, bodyHtml, isOpen) {
    return (
      '<details class="fos-deep-drawer" data-fos-drawer="' + escapeHtml(id) + '"' + (isOpen ? " open" : "") + ">" +
      '<summary class="fos-deep-summary" data-fos-drawer-summary="' + escapeHtml(id) + '">' + escapeHtml(title) +
      (countLabel ? ' <span class="fos-pill is-info" data-fos-drawer-count="1">' + escapeHtml(countLabel) + "</span>" : "") +
      "</summary>" +
      '<div class="fos-deep-body">' + bodyHtml + "</div></details>"
    );
  }

  /* ------------------------------------------------------------------ 4. Interactive Studio Mount */
  function statusPillClass(status) {
    if (status === "FORWARD_LEDGER") return "ok";
    if (status === "PAPER_TWIN") return "info";
    if (status === "SIMULATOR_READY") return "warn";
    return "";
  }

  function verdictTone(verdict) {
    if (verdict === "WITHIN_PILOT_GUARDRAILS") return "ok";
    if (verdict === "ELEVATED_RISK") return "warn";
    return "bad";
  }

  function defaultFallbackData() {
    return {
      meta: {
        title: "APEX Simulation & Strategy Studio",
        disclaimer: SIMULATION_LABEL,
      },
      pilot_guardrails: DEFAULT_GUARDRAILS,
      calibration: DEFAULT_CALIBRATION,
      carry_model: DEFAULT_CARRY_MODEL,
      sliders: {
        equity_usd: { label: "Account Equity", min: 5000, max: 5000000, step: 5000, default: 5000 },
        carry_mult: { label: "Carry Multiplier", min: 1.0, max: 5.0, step: 0.25, default: 3.0 },
        gross_cap: { label: "Gross Leverage Cap", min: 0.5, max: 3.0, step: 0.1, default: 2.0 },
        coin_cap_pct: { label: "Single-Coin Cap", min: 2.0, max: 15.0, step: 0.5, default: 5.0 },
        fee_tier_bp: { label: "Execution Fee Tier", min: 1.5, max: 9.0, step: 0.5, default: 4.5 },
      },
      capital_presets: [],
      crisis_presets: [],
      sor_venues: [],
      sor_defaults: {
        trade_usd: 250000,
        min_trade_usd: 10000,
        max_trade_usd: 5000000,
        step_usd: 10000,
        side: "buy",
        size_presets_usd: [25000, 100000, 250000, 500000, 1000000],
      },
      strategies: [],
      strategy_status_legend: {},
    };
  }

  /**
   * Mounts the 4-tab interactive APEX Simulation & Strategy Studio into ``container``.
   * Zero inline event handlers; all controls wired via addEventListener with strict HTML escaping.
   */
  function mountSimStudio(container, initialData) {
    if (!container) return null;
    injectStyles(container);

    const fallback = defaultFallbackData();
    const data = Object.assign({}, fallback, initialData && typeof initialData === "object" ? initialData : {});
    const sliders = Object.assign({}, fallback.sliders, data.sliders || {});
    const crisisPresets = Array.isArray(data.crisis_presets) ? data.crisis_presets : [];
    const sorVenues = Array.isArray(data.sor_venues) ? data.sor_venues : [];
    const sorDefaults = Object.assign({}, fallback.sor_defaults, data.sor_defaults || {});
    const strategies = Array.isArray(data.strategies) ? data.strategies : [];
    const capitalPresets = Array.isArray(data.capital_presets) ? data.capital_presets : [];

    const enabledVenueIds = {};
    for (let i = 0; i < sorVenues.length; i++) {
      enabledVenueIds[String(sorVenues[i].id || sorVenues[i].name)] = true;
    }

    const firstCrisis = crisisPresets.length ? crisisPresets[0] : {
      id: "custom",
      name: "Custom Shock",
      btc_shock_pct: -30,
      alt_shock_pct: -45,
      basis_dispersion_pct: -6.0,
      funding_flip_bp_per_h: -6.0,
      shock_duration_h: 18,
      spread_mult: 4.0,
      depth_cut_factor: 0.2,
      exit_slippage_mult: 3.5,
      venue_haircut_pct: 0,
      single_coin_wipeout_pct: 0,
      adl_unhedged_frac: 0.15,
    };

    const state = {
      tab: "capital",
      capital: {
        equity_usd: toNum(sliders.equity_usd && sliders.equity_usd.default, 5000),
        carry_mult: toNum(sliders.carry_mult && sliders.carry_mult.default, 3.0),
        gross_cap: toNum(sliders.gross_cap && sliders.gross_cap.default, 2.0),
        coin_cap_pct: toNum(sliders.coin_cap_pct && sliders.coin_cap_pct.default, 5.0),
        fee_tier_bp: toNum(sliders.fee_tier_bp && sliders.fee_tier_bp.default, 4.5),
      },
      stress: {
        presetId: String(firstCrisis.id || "custom"),
        customShock: Object.assign({}, firstCrisis),
      },
      sor: {
        trade_usd: toNum(sorDefaults.trade_usd, 250000),
        side: sorDefaults.side === "sell" ? "sell" : "buy",
        enabledVenues: enabledVenueIds,
      },
      strategies: {
        statusFilter: "ALL",
        query: "",
      },
      drawers: {},
    };

    const TABS = [
      { id: "capital", label: "Capital & Risk Lab" },
      { id: "stress", label: "Crisis Stress Tester" },
      { id: "sor", label: "Multi-Venue SOR Calculator" },
      { id: "strategies", label: "Strategy Lab Scorecards" },
    ];


    /* ---- Wave 40-C: 3-second executive strip + progressive-disclosure drawers ---- */
    function drawerOpen(id, autoRule) {
      return state.drawers[id] === true || (state.drawers[id] !== false && Boolean(autoRule));
    }

    /* Reads the live <details> open flags before a re-render so an operator's choice survives slider ticks. */
    function harvestDrawers(scope) {
      try {
        const host = scope && typeof scope.querySelectorAll === "function" ? scope : container;
        if (!host || typeof host.querySelectorAll !== "function") return;
        const nodes = host.querySelectorAll("[data-fos-drawer]");
        for (let i = 0; i < nodes.length; i++) {
          const node = nodes[i];
          const id = node && typeof node.getAttribute === "function" ? node.getAttribute("data-fos-drawer") : null;
          if (!id) continue;
          if (typeof node.open === "boolean") state.drawers[id] = node.open;
          else if (typeof node.hasAttribute === "function") state.drawers[id] = node.hasAttribute("open");
        }
      } catch (_err) {
        /* synthetic DOM hosts may not model details elements */
      }
    }

    function activeScenarioLabel() {
      if (state.tab === "capital") {
        const hit = capitalPresets.find(function (pr) {
          return (
            Math.abs(state.capital.equity_usd - toNum(pr.equity_usd, NaN)) < 1 &&
            Math.abs(state.capital.carry_mult - toNum(pr.carry_mult, NaN)) < 0.01 &&
            Math.abs(state.capital.gross_cap - toNum(pr.gross_cap, NaN)) < 0.01 &&
            Math.abs(state.capital.coin_cap_pct - toNum(pr.coin_cap_pct, NaN)) < 0.01
          );
        });
        return { value: "Capital & Risk Lab", sub: hit && hit.label ? String(hit.label) : "Custom capital envelope" };
      }
      if (state.tab === "stress") {
        const shock = state.stress.customShock || {};
        return { value: "Crisis Stress Test", sub: String(shock.name || "Custom shock") };
      }
      if (state.tab === "sor") {
        return {
          value: "Smart-Order-Routing Preview",
          sub: String(state.sor.side).toUpperCase() + " " + fmtCompactUsd(state.sor.trade_usd) + " parent order",
        };
      }
      return { value: "Strategy Lab Scorecards", sub: strategies.length + " engines in the catalog" };
    }

    function renderSimStrip() {
      let res = null;
      try {
        res = currentCapitalScenario();
      } catch (_err) {
        res = null;
      }
      const scen = activeScenarioLabel();
      const baseApr = res && res.modeled_net_carry && res.modeled_net_carry.base ? toNum(res.modeled_net_carry.base.net_apr_pct, NaN) : NaN;
      const consApr = res && res.modeled_net_carry && res.modeled_net_carry.conservative ? toNum(res.modeled_net_carry.conservative.net_apr_pct, NaN) : NaN;
      const bullApr = res && res.modeled_net_carry && res.modeled_net_carry.bull ? toNum(res.modeled_net_carry.bull.net_apr_pct, NaN) : NaN;
      const hit = res && res.crash_flatten && res.crash_flatten.severe_reopen_5x ? toNum(res.crash_flatten.severe_reopen_5x.cost_equity_pct, NaN) : NaN;
      const liq = res ? toNum(res.liquidation_shock_distance_pct, NaN) : NaN;
      const verdict = res ? String(res.safety_verdict || "") : "";
      /* A simulated cap breach is a calm warning, never a crimson live alarm. */
      const verdictTone2 = verdict === "WITHIN_PILOT_GUARDRAILS" ? "ok" : verdict ? "warn" : "muted";
      const kpis =
        fosKpi("Active scenario", scen.value, scen.sub, "ok", "scenario") +
        fosKpi(
          "Capital base",
          fmtCompactUsd(state.capital.equity_usd),
          toNum(state.capital.carry_mult, 0).toFixed(2) + "x carry · " + toNum(state.capital.gross_cap, 0).toFixed(1) + "x gross cap",
          "ok",
          "capital"
        ) +
        fosKpi(
          "Projected net carry (CAGR proxy)",
          isFiniteNum(baseApr) ? fmtPct(baseApr, 1, true) : "--",
          isFiniteNum(consApr) && isFiniteNum(bullApr) ? "Range " + fmtPct(consApr, 1, true) + " to " + fmtPct(bullApr, 1, true) + " · simulated assumption" : "Simulated assumption, not a forecast",
          isFiniteNum(baseApr) && baseApr >= 0 ? "ok" : "warn",
          "net-carry"
        ) +
        fosKpi(
          "Worst modeled exit hit (max-DD proxy)",
          isFiniteNum(hit) ? "-" + hit.toFixed(2) + "%" : "--",
          (isFiniteNum(liq) ? "Liquidation shock distance " + liq.toFixed(1) + "% · " : "") + "Sharpe is not modeled here",
          verdictTone2,
          "max-dd"
        );
      const pills = fosPill("SIMULATED", "sim") + (verdict ? fosPill(verdict.replace(/_/g, " "), verdictTone2) : "");
      return (
        '<div class="fos-ip-shield" data-sim-shield="1" role="note">' +
        '<span class="fos-shield-glyph" aria-hidden="true">◆</span>' +
        "<span>SIMULATION STUDIO · ZERO LIVE ORDERS</span>" +
        "</div>" +
        fosStrip("sim-studio", "Scenario at a glance", pills, kpis, "Deterministic what-if engine. Nothing here sends, signs or routes an order.")
      );
    }

    function refreshStrip() {
      if (typeof container.querySelector !== "function") return;
      const el = container.querySelector("[data-sim-strip]");
      if (el) el.innerHTML = renderSimStrip();
    }

    function renderCapitalOutput(res) {
      const tone = verdictTone(res.safety_verdict);
      const maxExitPct = Math.max(1.5, res.crash_flatten.severe_reopen_5x.cost_equity_pct * 1.15);
      const maxCarryPct = Math.max(20, Math.abs(res.modeled_net_carry.bull.net_apr_pct) * 1.15);

      const flattenRows = [
        { key: "normal_1x", cls: "info", r: res.crash_flatten.normal_1x },
        { key: "crash_3x", cls: "warn", r: res.crash_flatten.crash_3x },
        { key: "severe_reopen_5x", cls: "bad", r: res.crash_flatten.severe_reopen_5x },
      ]
        .map(function (item) {
          const w = clamp((item.r.cost_equity_pct / maxExitPct) * 100, 2, 100);
          return (
            '<div class="sim-bar-row">' +
            "<span>" + escapeHtml(item.r.label) + "</span>" +
            '<div class="sim-track"><div class="sim-fill ' + item.cls + '" style="width:' + w.toFixed(1) + '%"></div></div>' +
            '<span class="n mono">' +
            escapeHtml(item.r.cost_notional_pct.toFixed(2) + "% ntl · " + fmtUsd(item.r.cost_usd, 0)) +
            "</span>" +
            "</div>"
          );
        })
        .join("");

      const carryRows = [
        { label: "Conservative", cls: "info", c: res.modeled_net_carry.conservative },
        { label: "Base Case", cls: "cyan", c: res.modeled_net_carry.base },
        { label: "Bull Funding", cls: "", c: res.modeled_net_carry.bull },
      ]
        .map(function (item) {
          const w = clamp((Math.max(0, item.c.net_apr_pct) / maxCarryPct) * 100, 2, 100);
          const fillCls = item.c.net_apr_pct < 0 ? "bad" : item.cls;
          return (
            '<div class="sim-bar-row">' +
            "<span>" + escapeHtml(item.label) + "</span>" +
            '<div class="sim-track"><div class="sim-fill ' + fillCls + '" style="width:' + w.toFixed(1) + '%"></div></div>' +
            '<span class="n mono">' +
            escapeHtml(fmtPct(item.c.net_apr_pct, 1, true) + " (" + fmtCompactUsd(item.c.net_usd_per_yr) + "/yr)") +
            "</span>" +
            "</div>"
          );
        })
        .join("");

      const flagChips = [
        { ok: !res.hard_cap_flags.exceeds_hard_cap_usd, text: "$5k Pilot Cap" },
        { ok: !res.hard_cap_flags.exceeds_gross_cap, text: "2.0x Gross Cap" },
        { ok: !res.hard_cap_flags.exceeds_coin_cap, text: "5% Coin Cap" },
        { ok: !res.hard_cap_flags.exceeds_carry_mult, text: "3.0x Carry Pilot" },
      ]
        .map(function (fl) {
          return '<span class="sim-pill ' + (fl.ok ? "ok" : "bad") + '">' + escapeHtml((fl.ok ? "OK · " : "CAP · ") + fl.text) + "</span>";
        })
        .join(" ");

      return (
        '<div class="sim-verdict ' + (tone === "ok" ? "" : tone) + '">' +
        '<div><span class="sim-pill ' + tone + '" data-sim-verdict="' + escapeHtml(res.safety_verdict) + '">' +
        escapeHtml(res.safety_verdict) +
        '</span> <span class="small soft" style="margin-left:8px">' + escapeHtml(SIMULATION_LABEL) + "</span></div>" +
        '<div class="sim-presets">' + flagChips + "</div>" +
        "</div>" +
        '<div class="sim-kpis">' +
        '<div class="sim-kpi"><span class="sim-lbl">Projected Gross Notional</span><span class="sim-val" data-kpi="gross-notional">' +
        escapeHtml(fmtCompactUsd(res.projected_gross_notional_usd)) +
        '</span><span class="sim-sub">' +
        escapeHtml(res.projected_gross_x.toFixed(2) + "x effective gross" + (res.gross_cap_binding ? " (cap binding)" : "")) +
        "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">Max Single-Coin Notional</span><span class="sim-val" data-kpi="coin-notional">' +
        escapeHtml(fmtCompactUsd(res.max_single_coin_notional_usd)) +
        '</span><span class="sim-sub">' + escapeHtml(res.inputs.coin_cap_pct.toFixed(1) + "% of account equity") + "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">Est. Liq Shock Distance</span><span class="sim-val" data-kpi="liq-dist">' +
        escapeHtml(res.liquidation_shock_distance_pct.toFixed(1) + "%") +
        '</span><span class="sim-sub">' + escapeHtml("Maint. margin " + res.maint_margin_pct_of_equity.toFixed(1) + "% of equity") + "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">Modeled Net Carry (Base)</span><span class="sim-val" data-kpi="carry-base">' +
        escapeHtml(fmtPct(res.modeled_net_carry.base.net_apr_pct, 1, true)) +
        '</span><span class="sim-sub">' +
        escapeHtml("Cost drag -" + res.modeled_net_carry.total_cost_drag_pct.toFixed(2) + "%/yr") +
        "</span></div>" +
        "</div>" +
        '<div class="sim-grid-2">' +
        '<div class="sim-card"><h3>Crash-Flatten Exit Cost <span class="small muted">Anchored to $250k real tape (0.16% / 0.71% / 1.24%)</span></h3>' +
        '<div class="sim-bars">' + flattenRows + "</div>" +
        '<div class="small muted">Equity hit: Normal ' +
        escapeHtml(res.crash_flatten.normal_1x.cost_equity_pct.toFixed(2) + "% · Crash " +
          res.crash_flatten.crash_3x.cost_equity_pct.toFixed(2) + "% · Severe " +
          res.crash_flatten.severe_reopen_5x.cost_equity_pct.toFixed(2) + "%") +
        "</div></div>" +
        '<div class="sim-card"><h3>Modeled Net Carry Range <span class="small muted">Simulated assumption — not guaranteed</span></h3>' +
        '<div class="sim-bars">' + carryRows + "</div>" +
        '<div class="small muted">Fee drag ' +
        escapeHtml(res.modeled_net_carry.annual_fee_drag_pct.toFixed(2) + "% + normal slippage drag " +
          res.modeled_net_carry.annual_impact_drag_pct.toFixed(2) + "% / yr") +
        "</div></div>" +
        "</div>" +
        '<div class="sim-explain"><b>Operator Interpretation:</b> ' + escapeHtml(res.plain_english) + "</div>"
      );
    }

    function capitalReadoutText(key, val) {
      if (key === "equity_usd") return fmtCompactUsd(val);
      if (key === "carry_mult") return toNum(val, 3.0).toFixed(2) + "x";
      if (key === "gross_cap") return toNum(val, 2.0).toFixed(1) + "x";
      if (key === "coin_cap_pct") return toNum(val, 5.0).toFixed(1) + "%";
      if (key === "fee_tier_bp") return toNum(val, 4.5).toFixed(1) + " bp";
      return String(val);
    }

    function currentCapitalScenario() {
      return computeCapitalScenario({
        equity_usd: state.capital.equity_usd,
        carry_mult: state.capital.carry_mult,
        gross_cap: state.capital.gross_cap,
        coin_cap_pct: state.capital.coin_cap_pct,
        fee_tier_bp: state.capital.fee_tier_bp,
        guardrails: data.pilot_guardrails,
        calibration: data.calibration,
        carry_model: data.carry_model,
      });
    }

    function renderCapitalTab() {
      const res = currentCapitalScenario();
      const presetHtml = capitalPresets
        .map(function (pr) {
          const active =
            Math.abs(state.capital.equity_usd - pr.equity_usd) < 1 &&
            Math.abs(state.capital.carry_mult - pr.carry_mult) < 0.01 &&
            Math.abs(state.capital.gross_cap - pr.gross_cap) < 0.01 &&
            Math.abs(state.capital.coin_cap_pct - pr.coin_cap_pct) < 0.01;
          return (
            '<button type="button" class="sim-chip' +
            (active ? " on" : "") +
            '" data-cap-preset="' +
            escapeHtml(pr.id) +
            '">' +
            escapeHtml(pr.label) +
            "</button>"
          );
        })
        .join("");

      const sliderDefs = [
        { key: "equity_usd", lo: "$5k", hi: "$5M" },
        { key: "carry_mult", lo: "1.0x", hi: "5.0x" },
        { key: "gross_cap", lo: "0.5x", hi: "3.0x" },
        { key: "coin_cap_pct", lo: "2%", hi: "15%" },
        { key: "fee_tier_bp", lo: "1.5 bp", hi: "9.0 bp" },
      ];

      const slidersHtml = sliderDefs
        .map(function (sd) {
          const cfg = sliders[sd.key] || {};
          const inputId = "sim-cap-" + sd.key;
          return (
            '<div class="sim-slider-box">' +
            '<div class="sim-slider-head">' +
            '<label for="' + escapeHtml(inputId) + '">' + escapeHtml(cfg.label || sd.key) + "</label>" +
            '<span class="sim-slider-val" data-cap-readout="' + escapeHtml(sd.key) + '">' +
            escapeHtml(capitalReadoutText(sd.key, state.capital[sd.key])) + "</span>" +
            "</div>" +
            '<input type="range" id="' + escapeHtml(inputId) + '" data-cap-slider="' + escapeHtml(sd.key) + '"' +
            ' min="' + escapeHtml(cfg.min) + '" max="' + escapeHtml(cfg.max) + '" step="' + escapeHtml(cfg.step) + '"' +
            ' value="' + escapeHtml(state.capital[sd.key]) + '">' +
            '<div class="sim-slider-foot"><span>' + escapeHtml(sd.lo) + "</span><span>Pilot: " +
            escapeHtml(cfg.pilot_anchor !== undefined ? cfg.pilot_anchor : cfg.default) +
            "</span><span>" + escapeHtml(sd.hi) + "</span></div>" +
            "</div>"
          );
        })
        .join("");

      return (
        '<div class="sim-panel" data-panel="capital">' +
        (presetHtml
          ? '<div class="sim-card"><h3>Quick Capital Envelopes <span class="small muted">1-click presets</span></h3><div class="sim-presets">' +
            presetHtml +
            "</div></div>"
          : "") +
        '<div class="sim-card"><h3>Interactive Capital & Risk Parameters <span class="small muted">Live deterministic recalculation</span></h3>' +
        '<div class="sim-sliders">' + slidersHtml + "</div></div>" +
        '<div class="sim-panel" data-cap-output="1">' + renderCapitalOutput(res) + "</div>" +
        "</div>"
      );
    }

    function renderStressOutput(capRes) {
      const replay = computeStressReplay(capRes, state.stress.customShock);
      const survived = replay.status === "SURVIVED";
      const sh = state.stress.customShock;

      const matrixRows = crisisPresets
        .map(function (pr) {
          const r = computeStressReplay(capRes, pr);
          const cls = r.status === "SURVIVED" ? "ok" : "bad";
          return (
            "<tr>" +
            "<td><b>" + escapeHtml(pr.name) + '</b><div class="small muted">' + escapeHtml(pr.date || "") + "</div></td>" +
            '<td class="n">' + escapeHtml(fmtSignedUsd(r.shock_pnl_usd, 0)) + " (" + escapeHtml(fmtPct(r.shock_pnl_pct, 1, true)) + ")</td>" +
            '<td class="n">' + escapeHtml(fmtUsd(r.forced_exit_slippage_usd, 0)) + "</td>" +
            '<td class="n">' + escapeHtml(fmtUsd(r.venue_haircut_usd, 0)) + "</td>" +
            '<td class="n">' + escapeHtml(r.post_shock_margin_util_pct.toFixed(1) + "%") + "</td>" +
            '<td><span class="sim-pill ' + cls + '">' + escapeHtml(r.status) + "</span></td>" +
            "</tr>"
          );
        })
        .join("");

      const eqRef = Math.max(1, replay.pre_shock_equity_usd);
      const barItems = [
        { label: "Market & Basis PnL", val: replay.market_shock_pnl_usd, cls: replay.market_shock_pnl_usd < 0 ? "warn" : "" },
        { label: "Forced Exit Slippage", val: -replay.forced_exit_slippage_usd, cls: "bad" },
        { label: "Venue Custody Haircut", val: -replay.venue_haircut_usd, cls: "bad" },
        { label: "Post-Shock Equity", val: replay.post_shock_equity_usd, cls: survived ? "cyan" : "bad" },
      ]
        .map(function (b) {
          const w = clamp((Math.abs(b.val) / eqRef) * 100, 2, 100);
          return (
            '<div class="sim-bar-row">' +
            "<span>" + escapeHtml(b.label) + "</span>" +
            '<div class="sim-track"><div class="sim-fill ' + b.cls + '" style="width:' + w.toFixed(1) + '%"></div></div>' +
            '<span class="n mono">' + escapeHtml(fmtSignedUsd(b.val, 0)) + "</span>" +
            "</div>"
          );
        })
        .join("");

      return (
        '<div class="sim-verdict ' + (survived ? "" : "bad") + '">' +
        '<div><span class="sim-pill ' + (survived ? "ok" : "bad") + '" data-stress-status="' + escapeHtml(replay.status) + '">' +
        escapeHtml(replay.status) +
        '</span> <b style="margin-left:8px">' + escapeHtml(replay.shock_name) + "</b>" +
        '<span class="small soft" style="margin-left:8px">Testing ' +
        escapeHtml(fmtCompactUsd(capRes.inputs.equity_usd) + " equity · " + capRes.projected_gross_x.toFixed(2) + "x gross · " + capRes.inputs.coin_cap_pct.toFixed(1) + "% coin cap") +
        "</span></div>" +
        '<div class="sim-presets">' +
        '<span class="sim-pill ' + (replay.day_stop_tripped ? "warn" : "ok") + '">' + escapeHtml(replay.day_stop_tripped ? "3% Day Stop Tripped" : "Inside 3% Day Stop") + "</span>" +
        '<span class="sim-pill ' + (replay.dd_stop_tripped ? "bad" : "ok") + '">' + escapeHtml(replay.dd_stop_tripped ? "10% DD Stop Tripped" : "Inside 10% DD Stop") + "</span>" +
        "</div></div>" +
        '<div class="sim-kpis">' +
        '<div class="sim-kpi"><span class="sim-lbl">Total Shock PnL</span><span class="sim-val">' +
        escapeHtml(fmtSignedUsd(replay.shock_pnl_usd, 0)) +
        '</span><span class="sim-sub">' + escapeHtml(fmtPct(replay.shock_pnl_pct, 2, true) + " of starting equity") + "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">Forced Exit Slippage</span><span class="sim-val">' +
        escapeHtml(fmtUsd(replay.forced_exit_slippage_usd, 0)) +
        '</span><span class="sim-sub">Stressed L2 flatten cost</span></div>' +
        '<div class="sim-kpi"><span class="sim-lbl">Venue Custody Haircut</span><span class="sim-val">' +
        escapeHtml(fmtUsd(replay.venue_haircut_usd, 0)) +
        '</span><span class="sim-sub">' + escapeHtml(toNum(sh.venue_haircut_pct, 0).toFixed(1) + "% collateral/exchange loss") + "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">Post-Shock Margin Util</span><span class="sim-val">' +
        escapeHtml(replay.post_shock_margin_util_pct.toFixed(1) + "%") +
        '</span><span class="sim-sub">Breach threshold: 80.0%</span></div>' +
        "</div>" +
        '<div class="sim-card"><h3>Loss Attribution Breakdown</h3><div class="sim-bars">' + barItems + "</div></div>" +
        (matrixRows
          ? fosDrawer(
              "stress-matrix",
              "All-7 crisis survival matrix",
              crisisPresets.length + " crises",
              '<div class="sim-card"><h3>All-7 Crisis Survival Matrix <span class="small muted">Current Capital Lab portfolio across every shock</span></h3>' +
                '<div class="sim-table-wrap"><table class="sim-table"><thead><tr><th>Crisis Event</th><th class="n">Shock PnL</th><th class="n">Exit Slippage</th><th class="n">Venue Haircut</th><th class="n">Post Margin</th><th>Verdict</th></tr></thead><tbody>' +
                matrixRows +
                "</tbody></table></div></div>",
              drawerOpen("stress-matrix", false)
            )
          : "") +
        '<div class="sim-explain"><b>Crisis Replay Diagnosis:</b> ' + escapeHtml(replay.plain_english) +
        (sh.lesson ? " " + escapeHtml(sh.lesson) : "") + "</div>"
      );
    }

    function stressReadoutText(key, val) {
      if (key === "alt_shock_pct") return toNum(val, -35).toFixed(0) + "%";
      if (key === "venue_haircut_pct") return toNum(val, 0).toFixed(0) + "%";
      if (key === "exit_slippage_mult") return toNum(val, 3.0).toFixed(1) + "x";
      if (key === "adl_unhedged_frac") return (toNum(val, 0) * 100).toFixed(0) + "%";
      return String(val);
    }

    function renderStressTab() {
      const capRes = currentCapitalScenario();
      const presetButtons = crisisPresets
        .map(function (pr) {
          const active = state.stress.presetId === pr.id;
          return (
            '<button type="button" class="sim-chip' +
            (active ? " on" : "") +
            '" data-stress-preset="' +
            escapeHtml(pr.id) +
            '">' +
            escapeHtml(pr.name) +
            "</button>"
          );
        })
        .join("");

      const sh = state.stress.customShock;
      const shockSlidersHtml =
        '<div class="sim-sliders">' +
        '<div class="sim-slider-box"><div class="sim-slider-head"><label for="sim-sh-alt">Alt Market Shock</label><span class="sim-slider-val" data-stress-readout="alt_shock_pct">' +
        escapeHtml(stressReadoutText("alt_shock_pct", sh.alt_shock_pct)) +
        '</span></div><input type="range" id="sim-sh-alt" data-stress-slider="alt_shock_pct" min="-80" max="0" step="2" value="' +
        escapeHtml(toNum(sh.alt_shock_pct, -35)) + '"></div>' +
        '<div class="sim-slider-box"><div class="sim-slider-head"><label for="sim-sh-haircut">Venue Custody Haircut</label><span class="sim-slider-val" data-stress-readout="venue_haircut_pct">' +
        escapeHtml(stressReadoutText("venue_haircut_pct", sh.venue_haircut_pct)) +
        '</span></div><input type="range" id="sim-sh-haircut" data-stress-slider="venue_haircut_pct" min="0" max="60" step="1" value="' +
        escapeHtml(toNum(sh.venue_haircut_pct, 0)) + '"></div>' +
        '<div class="sim-slider-box"><div class="sim-slider-head"><label for="sim-sh-slip">Liquidity Slippage Mult</label><span class="sim-slider-val" data-stress-readout="exit_slippage_mult">' +
        escapeHtml(stressReadoutText("exit_slippage_mult", sh.exit_slippage_mult)) +
        '</span></div><input type="range" id="sim-sh-slip" data-stress-slider="exit_slippage_mult" min="1" max="8" step="0.5" value="' +
        escapeHtml(toNum(sh.exit_slippage_mult, 3.0)) + '"></div>' +
        '<div class="sim-slider-box"><div class="sim-slider-head"><label for="sim-sh-adl">ADL Unhedged Fraction</label><span class="sim-slider-val" data-stress-readout="adl_unhedged_frac">' +
        escapeHtml(stressReadoutText("adl_unhedged_frac", sh.adl_unhedged_frac)) +
        '</span></div><input type="range" id="sim-sh-adl" data-stress-slider="adl_unhedged_frac" min="0" max="0.8" step="0.05" value="' +
        escapeHtml(toNum(sh.adl_unhedged_frac, 0)) + '"></div>' +
        "</div>";

      return (
        '<div class="sim-panel" data-panel="stress">' +
        '<div class="sim-card"><h3>Historical Crypto Crisis Presets <span class="small muted">7 real market shocks · 1-click replay</span></h3>' +
        '<div class="sim-presets">' + presetButtons + "</div>" +
        (sh.summary ? '<div class="small soft">' + escapeHtml(sh.summary) + "</div>" : "") +
        shockSlidersHtml +
        "</div>" +
        '<div class="sim-panel" data-stress-output="1">' + renderStressOutput(capRes) + "</div>" +
        "</div>"
      );
    }

    function renderSorOutput() {
      const activeVenues = sorVenues.filter(function (v) {
        return state.sor.enabledVenues[String(v.id || v.name)] !== false;
      });
      const res = computeSorSplitPreview(state.sor.trade_usd, state.sor.side, activeVenues);
      const bestSingle = res.best_single_venue;
      const opt = res.optimal_split;

      const allocBars = (opt.allocations || [])
        .map(function (a) {
          return (
            '<div class="sim-bar-row">' +
            "<span><b>" + escapeHtml(a.name) + "</b></span>" +
            '<div class="sim-track"><div class="sim-fill cyan" style="width:' + clamp(a.share_pct, 2, 100).toFixed(1) + '%"></div></div>' +
            '<span class="n mono">' + escapeHtml(a.share_pct.toFixed(1) + "% · " + fmtCompactUsd(a.notional_usd)) + "</span>" +
            "</div>"
          );
        })
        .join("");

      const allocMap = {};
      for (let i = 0; i < (opt.allocations || []).length; i++) {
        allocMap[opt.allocations[i].id] = opt.allocations[i];
      }

      const venueTableRows = (res.single_venue_results || [])
        .map(function (sv) {
          const al = allocMap[sv.id];
          const isBest = bestSingle && bestSingle.id === sv.id;
          const deltaBp =
            sv.all_in_cost_bp !== null && opt.all_in_cost_bp !== null
              ? sv.all_in_cost_bp - opt.all_in_cost_bp
              : null;
          return (
            "<tr>" +
            "<td><b>" + escapeHtml(sv.name) + "</b>" +
            (isBest ? ' <span class="sim-pill info">Best Solo</span>' : "") + "</td>" +
            '<td class="n">' + escapeHtml(fmtBp(sv.fee_bp, 1)) + "</td>" +
            '<td class="n">' + escapeHtml(sv.slippage_bp !== null ? fmtBp(sv.slippage_bp, 2) : "--") + "</td>" +
            '<td class="n">' + escapeHtml(sv.all_in_cost_bp !== null ? fmtBp(sv.all_in_cost_bp, 2) : "--") + "</td>" +
            '<td class="n">' + escapeHtml(sv.fill_pct.toFixed(1) + "%") + "</td>" +
            '<td class="n">' + escapeHtml(al ? fmtCompactUsd(al.notional_usd) + " (" + al.share_pct.toFixed(0) + "%)" : "$0 (0%)") + "</td>" +
            '<td class="n">' + escapeHtml(deltaBp !== null ? "+" + deltaBp.toFixed(2) + " bp" : "--") + "</td>" +
            "</tr>"
          );
        })
        .join("");

      return (
        '<div class="sim-kpis">' +
        '<div class="sim-kpi"><span class="sim-lbl">Best Single Venue</span><span class="sim-val">' +
        escapeHtml(bestSingle && bestSingle.all_in_cost_bp !== null ? fmtBp(bestSingle.all_in_cost_bp, 2) : "--") +
        '</span><span class="sim-sub">' + escapeHtml(bestSingle ? bestSingle.name + " solo" : "No venue enabled") + "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">Optimal Multi-Venue SOR</span><span class="sim-val">' +
        escapeHtml(opt.all_in_cost_bp !== null ? fmtBp(opt.all_in_cost_bp, 2) : "--") +
        '</span><span class="sim-sub">' + escapeHtml(opt.active_venues + " active venues · " + opt.fill_pct.toFixed(1) + "% fill") + "</span></div>" +
        '<div class="sim-kpi"><span class="sim-lbl">SOR Savings (bps)</span><span class="sim-val" style="color:var(--acid,#d6fb3e)">' +
        escapeHtml(fmtBp(res.savings_bp, 2)) +
        '</span><span class="sim-sub">Fee + L2 impact saved</span></div>' +
        '<div class="sim-kpi"><span class="sim-lbl">USD Saved / Trade</span><span class="sim-val" style="color:var(--acid,#d6fb3e)">' +
        escapeHtml(fmtUsd(res.savings_usd, 2)) +
        '</span><span class="sim-sub">' + escapeHtml("250 trades/yr: " + fmtCompactUsd(res.savings_usd * 250)) + "</span></div>" +
        "</div>" +
        '<div class="sim-card"><h3>Optimal Venue Split Allocation</h3>' +
        (allocBars ? '<div class="sim-bars">' + allocBars + "</div>" : '<div class="small muted">No fillable venues selected.</div>') +
        "</div>" +
        fosDrawer(
          "sor-compare",
          "Single venue vs SOR comparison",
          (res.single_venue_results || []).length + " venues",
          '<div class="sim-card"><h3>Single Venue vs SOR Execution Comparison</h3>' +
            '<div class="sim-table-wrap"><table class="sim-table"><thead><tr><th>Venue</th><th class="n">Taker Fee</th><th class="n">Solo Slip</th><th class="n">Solo All-In</th><th class="n">Solo Fill</th><th class="n">SOR Slice</th><th class="n">Extra Cost vs SOR</th></tr></thead><tbody>' +
            venueTableRows +
            "</tbody></table></div></div>",
          drawerOpen(
            "sor-compare",
            sorVenues.some(function (v) {
              return state.sor.enabledVenues[String(v.id || v.name)] === false;
            })
          )
        ) +
        '<div class="sim-explain"><b>Routing Insight:</b> ' + escapeHtml(res.plain_english) + "</div>"
      );
    }

    function renderSorTab() {
      const sizeChips = (sorDefaults.size_presets_usd || [])
        .map(function (sz) {
          const active = Math.abs(state.sor.trade_usd - sz) < 1;
          return (
            '<button type="button" class="sim-chip' +
            (active ? " on" : "") +
            '" data-sor-size="' + escapeHtml(sz) + '">' +
            escapeHtml(fmtCompactUsd(sz)) +
            "</button>"
          );
        })
        .join("");

      const venueToggles = sorVenues
        .map(function (v) {
          const vid = String(v.id || v.name);
          const on = state.sor.enabledVenues[vid] !== false;
          return (
            '<button type="button" class="sim-chip' +
            (on ? " on" : "") +
            '" data-sor-venue="' + escapeHtml(vid) + '" aria-pressed="' + (on ? "true" : "false") + '">' +
            escapeHtml(v.name + " (" + toNum(v.fee_bp, 0).toFixed(1) + " bp)") +
            "</button>"
          );
        })
        .join("");

      return (
        '<div class="sim-panel" data-panel="sor">' +
        '<div class="sim-card"><h3>Multi-Venue Order Parameters <span class="small muted">BTC-PERP L2 depth · fee-adjusted optimal routing</span></h3>' +
        '<div class="sim-presets">' +
        '<button type="button" class="sim-chip' + (state.sor.side === "buy" ? " on" : "") + '" data-sor-side="buy">BUY (Sweep Asks)</button>' +
        '<button type="button" class="sim-chip' + (state.sor.side === "sell" ? " on" : "") + '" data-sor-side="sell">SELL (Sweep Bids)</button>' +
        sizeChips +
        "</div>" +
        '<div class="sim-slider-box"><div class="sim-slider-head"><label for="sim-sor-size">Parent Order Notional</label><span class="sim-slider-val" data-sor-readout="trade_usd">' +
        escapeHtml(fmtCompactUsd(state.sor.trade_usd)) +
        '</span></div><input type="range" id="sim-sor-size" data-sor-slider="trade_usd" min="' +
        escapeHtml(sorDefaults.min_trade_usd) + '" max="' + escapeHtml(sorDefaults.max_trade_usd) +
        '" step="' + escapeHtml(sorDefaults.step_usd) + '" value="' + escapeHtml(state.sor.trade_usd) + '">' +
        '<div class="sim-slider-foot"><span>$10k</span><span>Fee-adjusted convex sweep</span><span>$5M</span></div></div>' +
        '<div class="sim-presets">' + venueToggles + "</div>" +
        "</div>" +
        '<div class="sim-panel" data-sor-output="1">' + renderSorOutput() + "</div>" +
        "</div>"
      );
    }

    function filterStrategies() {
      const q = String(state.strategies.query || "").trim().toLowerCase();
      const sf = state.strategies.statusFilter;
      return strategies.filter(function (st) {
        if (sf !== "ALL" && st.status !== sf) return false;
        if (!q) return true;
        const hay = [
          st.name,
          st.category,
          st.status,
          st.edge_plain_english,
          st.causal_test_status,
          st.fee_hurdle_note,
          st.module_path,
          Array.isArray(st.venues) ? st.venues.join(" ") : "",
        ]
          .join(" ")
          .toLowerCase();
        return hay.indexOf(q) >= 0;
      });
    }

    function renderStrategyCardsHtml(filtered) {
      if (!filtered.length) {
        return '<div class="sim-card"><span class="small muted">No strategies match the active filter.</span></div>';
      }
      const cardsHtml = filtered
        .map(function (st) {
          const hurdleBp = toNum(st.fee_hurdle_bp, 0);
          const hurdleBarW = clamp((hurdleBp / 25.0) * 100, 6, 100);
          const hurdleCls = hurdleBp >= 18 ? "bad" : hurdleBp >= 12 ? "warn" : "cyan";
          const venuePills = (Array.isArray(st.venues) ? st.venues : [])
            .map(function (vn) {
              return '<span class="sim-pill">' + escapeHtml(vn) + "</span>";
            })
            .join(" ");

          return (
            '<article class="sim-strat-card" data-strategy-id="' + escapeHtml(st.id || st.name) + '">' +
            '<div class="sim-strat-top">' +
            '<div><div class="sim-strat-name">' + escapeHtml(st.name) + '</div><div class="small muted">' +
            escapeHtml((st.category || "") + (st.horizon ? " · " + st.horizon : "")) +
            "</div></div>" +
            '<span class="sim-pill ' + statusPillClass(st.status) + '">' + escapeHtml(st.status) + "</span>" +
            "</div>" +
            '<div class="sim-strat-meta">' + venuePills + "</div>" +
            '<p class="sim-strat-edge">' + escapeHtml(st.edge_plain_english) + "</p>" +
            '<div class="sim-strat-kv">' +
            "<div><b>Causal Tests:</b> " + escapeHtml(st.causal_test_status) + "</div>" +
            "<div><b>Fee Hurdle:</b> " + escapeHtml(fmtBp(hurdleBp, 1) + " round-trip — " + (st.fee_hurdle_note || "")) + "</div>" +
            '<div class="sim-track"><div class="sim-fill ' + hurdleCls + '" style="width:' + hurdleBarW.toFixed(1) + '%"></div></div>' +
            (st.primary_risk ? "<div><b>Primary Risk:</b> " + escapeHtml(st.primary_risk) + "</div>" : "") +
            (st.evidence_note ? "<div><b>Evidence Status:</b> " + escapeHtml(st.evidence_note) + "</div>" : "") +
            (st.module_path ? '<div class="mono small muted">Module: ' + escapeHtml(st.module_path) + "</div>" : "") +
            "</div>" +
            "</article>"
          );
        })
        .join("");
      return '<div class="sim-strat-grid">' + cardsHtml + "</div>";
    }

    function renderStrategiesTab() {
      const filtered = filterStrategies();
      const sf = state.strategies.statusFilter;
      const statuses = ["ALL", "FORWARD_LEDGER", "PAPER_TWIN", "SIMULATOR_READY", "RESEARCH_PENDING"];
      const filterChips = statuses
        .map(function (st) {
          const count =
            st === "ALL"
              ? strategies.length
              : strategies.filter(function (x) {
                  return x.status === st;
                }).length;
          return (
            '<button type="button" class="sim-chip' +
            (sf === st ? " on" : "") +
            '" data-strat-status="' + escapeHtml(st) + '">' +
            escapeHtml(st + " (" + count + ")") +
            "</button>"
          );
        })
        .join("");

      return (
        '<div class="sim-panel" data-panel="strategies">' +
        '<div class="sim-card"><h3>APEX Strategy Lab Catalog <span class="small muted" data-strat-count="1">' +
        escapeHtml(filtered.length + " of " + strategies.length + " engines shown") +
        "</span></h3>" +
        '<div class="sim-presets">' +
        filterChips +
        '<input type="search" class="sim-search" data-strat-search="1" placeholder="Filter strategy, venue, edge, or module..." value="' +
        escapeHtml(state.strategies.query) + '" aria-label="Filter strategies">' +
        "</div></div>" +
        '<div data-strat-output="1">' + renderStrategyCardsHtml(filtered) + "</div>" +
        '<div class="sim-explain"><b>Research Discipline (GROUND_TRUTH §5):</b> High Sharpe is a bug until proven. ' +
        "Every strategy is deflated across APEX's 292-trial registry; passing a simulator or paper gate earns a forward run, never automatic live capital.</div>" +
        "</div>"
      );
    }

    function render() {
      harvestDrawers(container);
      const tabsHtml = TABS.map(function (t) {
        const selected = state.tab === t.id;
        return (
          '<button type="button" role="tab" class="sim-tab" data-sim-tab="' +
          escapeHtml(t.id) +
          '" aria-selected="' +
          (selected ? "true" : "false") +
          '">' +
          escapeHtml(t.label) +
          "</button>"
        );
      }).join("");

      let bodyHtml = "";
      if (state.tab === "capital") bodyHtml = renderCapitalTab();
      else if (state.tab === "stress") bodyHtml = renderStressTab();
      else if (state.tab === "sor") bodyHtml = renderSorTab();
      else bodyHtml = renderStrategiesTab();

      const title = (data.meta && data.meta.title) || "APEX Simulation & Strategy Studio";
      const disclaimer = (data.meta && data.meta.disclaimer) || SIMULATION_LABEL;
      const stripHtml = '<div data-sim-strip="1">' + renderSimStrip() + "</div>";

      container.innerHTML =
        '<section class="sim-studio" aria-label="APEX Simulation and Strategy Studio">' +
        '<header class="sim-head">' +
        '<div class="sim-head-title">' +
        "<h2>" + escapeHtml(title) + "</h2>" +
        "<p>" + escapeHtml(disclaimer) + "</p>" +
        "</div>" +
        '<span class="sim-badge-sim">Simulation Only · Offline</span>' +
        "</header>" +
        stripHtml +
        '<nav class="sim-tabs" role="tablist" aria-label="Simulation Studio views">' + tabsHtml + "</nav>" +
        '<div role="tabpanel" aria-live="polite">' + bodyHtml + "</div>" +
        "</section>";

      wireEvents();
    }

    function wireEvents() {
      if (typeof container.querySelectorAll !== "function") return;

      /* Tab buttons */
      const tabBtns = container.querySelectorAll("[data-sim-tab]");
      for (let i = 0; i < tabBtns.length; i++) {
        tabBtns[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const nextTab = target && target.getAttribute ? target.getAttribute("data-sim-tab") : null;
          if (nextTab && nextTab !== state.tab) {
            state.tab = nextTab;
            render();
          }
        });
      }

      /* Capital presets */
      const capPresets = container.querySelectorAll("[data-cap-preset]");
      for (let i = 0; i < capPresets.length; i++) {
        capPresets[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const pid = target && target.getAttribute ? target.getAttribute("data-cap-preset") : null;
          const found = capitalPresets.find(function (p) {
            return p.id === pid;
          });
          if (found) {
            state.capital.equity_usd = toNum(found.equity_usd, state.capital.equity_usd);
            state.capital.carry_mult = toNum(found.carry_mult, state.capital.carry_mult);
            state.capital.gross_cap = toNum(found.gross_cap, state.capital.gross_cap);
            state.capital.coin_cap_pct = toNum(found.coin_cap_pct, state.capital.coin_cap_pct);
            state.capital.fee_tier_bp = toNum(found.fee_tier_bp, state.capital.fee_tier_bp);
            render();
          }
        });
      }

      /* Capital sliders — incremental output refresh preserves active drag focus */
      const capSliders = container.querySelectorAll("[data-cap-slider]");
      for (let i = 0; i < capSliders.length; i++) {
        capSliders[i].addEventListener("input", function (ev) {
          const target = ev.currentTarget || ev.target;
          const key = target && target.getAttribute ? target.getAttribute("data-cap-slider") : null;
          const val = toNum(target && target.value, NaN);
          if (key && isFiniteNum(val)) {
            state.capital[key] = val;
            const ro = container.querySelector('[data-cap-readout="' + key + '"]');
            if (ro) ro.textContent = capitalReadoutText(key, val);
            const outEl = container.querySelector("[data-cap-output]");
            if (outEl) {
              outEl.innerHTML = renderCapitalOutput(currentCapitalScenario());
              refreshStrip();
            } else {
              render();
            }
          }
        });
      }

      /* Stress presets */
      const stressBtns = container.querySelectorAll("[data-stress-preset]");
      for (let i = 0; i < stressBtns.length; i++) {
        stressBtns[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const pid = target && target.getAttribute ? target.getAttribute("data-stress-preset") : null;
          const found = crisisPresets.find(function (p) {
            return p.id === pid;
          });
          if (found) {
            state.stress.presetId = found.id;
            state.stress.customShock = Object.assign({}, found);
            render();
          }
        });
      }

      /* Stress fine-tune sliders — incremental output refresh preserves drag focus */
      const stressSliders = container.querySelectorAll("[data-stress-slider]");
      for (let i = 0; i < stressSliders.length; i++) {
        stressSliders[i].addEventListener("input", function (ev) {
          const target = ev.currentTarget || ev.target;
          const key = target && target.getAttribute ? target.getAttribute("data-stress-slider") : null;
          const val = toNum(target && target.value, NaN);
          if (key && isFiniteNum(val)) {
            state.stress.customShock[key] = val;
            const ro = container.querySelector('[data-stress-readout="' + key + '"]');
            if (ro) ro.textContent = stressReadoutText(key, val);
            const outEl = container.querySelector("[data-stress-output]");
            if (outEl) {
              harvestDrawers(outEl);
              outEl.innerHTML = renderStressOutput(currentCapitalScenario());
              refreshStrip();
            } else {
              render();
            }
          }
        });
      }

      /* SOR controls */
      const sideBtns = container.querySelectorAll("[data-sor-side]");
      for (let i = 0; i < sideBtns.length; i++) {
        sideBtns[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const s = target && target.getAttribute ? target.getAttribute("data-sor-side") : null;
          if (s === "buy" || s === "sell") {
            state.sor.side = s;
            render();
          }
        });
      }

      const sorSizes = container.querySelectorAll("[data-sor-size]");
      for (let i = 0; i < sorSizes.length; i++) {
        sorSizes[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const v = toNum(target && target.getAttribute ? target.getAttribute("data-sor-size") : null, NaN);
          if (isFiniteNum(v) && v > 0) {
            state.sor.trade_usd = v;
            render();
          }
        });
      }

      const sorSlider = container.querySelector("[data-sor-slider]");
      if (sorSlider) {
        sorSlider.addEventListener("input", function (ev) {
          const target = ev.currentTarget || ev.target;
          const v = toNum(target && target.value, NaN);
          if (isFiniteNum(v) && v > 0) {
            state.sor.trade_usd = v;
            const ro = container.querySelector('[data-sor-readout="trade_usd"]');
            if (ro) ro.textContent = fmtCompactUsd(v);
            const outEl = container.querySelector("[data-sor-output]");
            if (outEl) {
              harvestDrawers(outEl);
              outEl.innerHTML = renderSorOutput();
              refreshStrip();
            } else {
              render();
            }
          }
        });
      }

      const sorVenueBtns = container.querySelectorAll("[data-sor-venue]");
      for (let i = 0; i < sorVenueBtns.length; i++) {
        sorVenueBtns[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const vid = target && target.getAttribute ? target.getAttribute("data-sor-venue") : null;
          if (vid) {
            state.sor.enabledVenues[vid] = state.sor.enabledVenues[vid] === false;
            render();
          }
        });
      }

      /* Strategy filters */
      const stratBtns = container.querySelectorAll("[data-strat-status]");
      for (let i = 0; i < stratBtns.length; i++) {
        stratBtns[i].addEventListener("click", function (ev) {
          const target = ev.currentTarget || ev.target;
          const st = target && target.getAttribute ? target.getAttribute("data-strat-status") : null;
          if (st) {
            state.strategies.statusFilter = st;
            render();
          }
        });
      }

      /* Strategy search — incremental grid refresh preserves input focus & cursor */
      const stratSearch = container.querySelector("[data-strat-search]");
      if (stratSearch) {
        stratSearch.addEventListener("input", function (ev) {
          const target = ev.currentTarget || ev.target;
          state.strategies.query = String((target && target.value) || "");
          const filtered = filterStrategies();
          const cntEl = container.querySelector("[data-strat-count]");
          if (cntEl) cntEl.textContent = filtered.length + " of " + strategies.length + " engines shown";
          const outEl = container.querySelector("[data-strat-output]");
          if (outEl) {
            outEl.innerHTML = renderStrategyCardsHtml(filtered);
          } else {
            render();
          }
        });
      }
    }

    render();

    return {
      getState: function () {
        return JSON.parse(JSON.stringify(state));
      },
      setTab: function (tabId) {
        if (TABS.some(function (t) { return t.id === tabId; })) {
          state.tab = tabId;
          render();
        }
      },
      updateCapital: function (patch) {
        if (patch && typeof patch === "object") {
          Object.assign(state.capital, patch);
          render();
        }
      },
      selectCrisis: function (presetId) {
        const found = crisisPresets.find(function (p) { return p.id === presetId; });
        if (found) {
          state.stress.presetId = found.id;
          state.stress.customShock = Object.assign({}, found);
          render();
        }
      },
      render: render,
    };
  }

  const API = {
    SIMULATION_LABEL: SIMULATION_LABEL,
    escapeHtml: escapeHtml,
    computeCapitalScenario: computeCapitalScenario,
    computeStressReplay: computeStressReplay,
    computeSorSplitPreview: computeSorSplitPreview,
    mountSimStudio: mountSimStudio,
  };

  if (typeof window !== "undefined") {
    window.ApexSimStudio = API;
  }
  if (typeof globalThis !== "undefined") {
    globalThis.ApexSimStudio = API;
  }
  if (root && typeof root === "object") {
    root.ApexSimStudio = API;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = API;
  }
})(typeof globalThis !== "undefined" ? globalThis : typeof window !== "undefined" ? window : this);
