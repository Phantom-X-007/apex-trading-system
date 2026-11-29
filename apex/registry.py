"""The whole estate in one place: what each part is, what the evidence says, and whether it gets capital.

Capital follows status, in one function. FUNDED parts share the book; everything else gets zero, whatever its appeal.
Status changes are edits to this file made after a test, with the evidence written next to them, so the record stays
readable. Fund only what passed its pre-registered test net of real venue costs.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

FUNDED = "funded"          # receives capital in the book (today: paper capital only)
SHADOW = "shadow"          # runs forward with no capital, scored net of costs
NO_VENUE = "no_venue"      # passed its tests but cannot run on an allowed venue
INFRA = "infrastructure"   # not a return source; used by the system
RETIRED = "retired"        # tested and failed, or nothing to test; kept for the record


@dataclass(frozen=True)
class Part:
    name: str
    kind: str
    source: str
    status: str
    evidence: str


REGISTRY: List[Part] = [
    Part("stack_all", "execution", "apex/live/stack_exec.py, apex/fund/estate_shadow.py", SHADOW,
         "HL_EDGE section 73, owner 2026-11-16: stack_max's eight parts plus chassis_robot_breakout and chassis_refined_gold at 0.12 each. Own paper record from its first pass; the testnet account follows it."),
    Part("stack_combo", "execution", "apex/live/dynamic.py, apex/live/stack_exec.py", SHADOW,
         "HL_EDGE section 80: half stack_best fixed weights and half stack_dyn governed shares. Audit S13: stack_core superseded it on testnet and the unarmed mainnet pilot on 2026-11-20. Paper shadow. Audit S07: the inherited legacy admission admitted zero-edge sleeves 34-40% of the time. apex/stack_admission_calibrator.py targets <5% false positives under calibrated nulls in paper research."),
    Part("stack_dyn", "execution", "apex/live/dynamic.py, apex/live/stack_exec.py", SHADOW,
         "HL_EDGE section 77: dynamic sleeve sizing from forward records and a governed 1-3x carry leg. The legacy 28-day Sharpe 1+ admission admitted zero-edge sleeves 34-40% of the time (Audit S07). apex/stack_admission_calibrator.py targets <5% false positives under calibrated nulls in paper research. Audit S13: stack_core superseded it on testnet and the unarmed mainnet pilot on 2026-11-20."),
    Part("mainnet_pilot", "execution", "apex/live/mainnet.py", SHADOW,
         "HL_EDGE sections 78 & 109 (Audit S13): stack_core on the owner's mainnet account (carry at 3x before throttle, bayes_band 0.25, weekend fade, no hedge; historically stack_dyn/stack_combo before 2026-11-20), sized on at most $5,000, 2x gross, 5 % coin cap, flattening at 10 % drawdown or a 3 % day. Disarmed until the owner arms it with every readiness check green; an API wallet that cannot withdraw."),
    Part("stack_best", "execution", "apex/live/stack_exec.py, apex/fund/estate_shadow.py", SHADOW,
         "HL_EDGE section 76, owner 2026-11-16: stack_all plus the owner's three picks from the estate's first forward week, superatr_stop_1h, superatr_breadth and lab_bayesian_trend, each at 0.12 of equity. Each pick failed its own test; they trade here on the owner's instruction. The testnet account follows it; stack_all keeps its paper record as the tested-only comparison."),
    Part("xa_pairs", "strategy", "apex/statarb.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 254, HL_EDGE section 72: 15 cross-asset spreads on builder markets (commodities, indices, XYZ100 against its megacap basket, currencies, sector peers), rolling-OLS z-score reversion on 4h bars. Development -1.99, -1.37 before cost, under its random-side control: fails, holdout locked. Paper forward run from 2026-11-16, verdict at 12 weeks."),
    Part("xa_pairs_gated", "strategy", "apex/statarb.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 255: xa_pairs entering only when the reversion pays three round trips and the position is not paying funding. Development -0.47, -0.11 before cost: fails, holdout locked. Paper forward run from 2026-11-16, verdict at 12 weeks."),
    Part("twin_gated", "strategy", "apex/statarb.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 256, HL_EDGE section 74: twin_gap entering only when the gap pays three round trips. 1.80 before cost, -0.20 after the 4-hour backtest's cost model. Paper forward run from 2026-11-16."),
    Part("lever_gated", "strategy", "apex/statarb.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 257: leveraged ETFs against their index, gated. -2.77, -0.56 before cost: no edge. Paper forward run from 2026-11-16."),
    Part("twin_tape", "strategy", "apex/twin_tape.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 258, HL_EDGE section 75: the three twin listings on the recorded order book at real prices, 1 % in, 0.25 % out, taker. First read on 11 days of tape: 8 of 8 trades won, +1.12 % on $10,000, about 10 bp cost per leg. Too few trades for a verdict. Paper forward from the live tape from 2026-11-16, verdict at 12 weeks. Builder markets: not on the testnet."),
    Part("twin_maker", "strategy", "apex/twin_tape.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 259: twin_tape with resting orders on both legs, crossing after 5 minutes. First read 8 of 8, +1.04 %; resting did not lower cost. Paper forward from 2026-11-16."),
    Part("twin_tight", "strategy", "apex/twin_tape.py, apex/fund/statarb_shadow.py", SHADOW,
         "Cluster 260: resting orders at 0.30 % in, 0.10 % out. First read 19 of 20 won, +1.17 %, Sharpe 9.9 (11 days), positive late and at double cost, above its random-side control: promising, not a verdict. Paper forward from 2026-11-16, verdict at 12 weeks."),
    # ---------------------------------------------------------------- return sources
    Part("crypto_book", "strategy", "apex/live/crypto_book.py", FUNDED,
         "xs_carry + xs_mom + ts_trend. Survivorship-free backtest Sharpe 0.77. Clustered DSR about 0, so it must earn it forward in the 12-week paper run. Warning from cluster 42: that benchmark ranks on Binance funding, and the paper book ranks on Hyperliquid's, where the same carry idea scored 0.07 in development, so the paper run may understate or miss what was tested."),
    Part("etf_multi_sleeve_book", "strategy", "apex/factors.py", NO_VENUE,
         "Passes all gates on futures (Sharpe 1.00, max DD 11.4 % at 6 % vol). Needs low-cost futures; the owner limits venues to Hyperliquid and OKX, and cluster 33 shows the Hyperliquid version fails."),
    Part("macro_perp_book", "strategy", "apex/perp_book.py, apex/fund/macro_shadow.py", SHADOW,
         "Cluster 33: the ETF book on 13 Hyperliquid perps fails at Sharpe 0.62, DSR 0.49, bootstrap drawdown 25.9 %. Correlation to crypto 0.06, combined 1.06 (cluster 34). Scored forward on the real perps from 2026-11-05."),
    Part("floor_carry", "strategy", "apex/hl_edge.py, apex/hl_search2.py, apex/fund/hl_shadow.py", SHADOW,
         "Cluster 44 plus the margin model: long spot, short perp on 5 coins. CAGR 3.6 %, trailing 12 months +1.39 %, 2 assumed liquidations, below cash. The uncharged 4.6 % overstated it. Fails trade count (57 of 100). Bridge failure and ADL are not in the sample. Scored forward from 2026-11-05, no capital."),
    Part("hl_core", "strategy", "apex/hl_search3.py, apex/fund/hl_shadow.py", SHADOW,
         "Cluster 51: half binance_carry, half hype_carry. All gates pass on seen dates: Sharpe 2.37, CAGR 12.9 %, max DD 5.4 %, DSR 0.94, 6,009 trades, trailing 12 months +15.53 %. Narrow: double cost DSR 0.86. Every stress still makes money. Scored forward from 2026-11-05; CANDIDATE at 12 weeks needs 4 %+ annualised, DD under 10 %, no day worse than -3 %. No capital."),
    Part("hl_core_exec", "execution", "apex/live/hl_core_exec.py", SHADOW,
         "Sends hl_core's targets through the Risk Officer and Executioner, in paper, or on testnet with --testnet. No mainnet path. Buys spot before shorting and never shorts more than the spot held. Flattens at 10 % drawdown or a -3 % day. Testnet not yet run: it needs the owner's testnet key."),
    Part("core_turbo", "strategy", "apex/fund/hl_shadow.py", SHADOW,
         "Cluster 54: hl_core with only the Binance sleeve levered, cut as the book falls. 20 % sleeve vol: CAGR 18.8 %, DD 10.1 %, DSR 0.83. 30 %: CAGR 24.2 %, DD 14.1 %, DSR 0.78. Both fail DSR on seen dates. At half the Sharpe the median year is only +6 % and +7 %. Paper scored, no capital and no orders."),
    Part("provider_audit", "tool", "apex/provider_audit.py", SHADOW,
         "Reads a trade history for martingale sizing, hidden tail risk, adding into losses, and too little history. Reads only. Run on 117 Hyperliquid wallets: adding into losses alone did not predict losing more, so it is a prompt. No real martingale account has been run through it yet."),
    Part("hype_carry", "strategy", "apex/hl_search2.py, apex/fund/hl_shadow.py", SHADOW,
         "Cluster 49, HYPE alone, the one pair with no bridge. With margin CAGR 12.3 %, max DD 0.6 %, no liquidation, trailing 12 months +5.61 %, 6 months +3.25 %. 2025 made most of it. Fails trade count (7 of 100), and it is one token. Must beat 4 % cash forward. No capital."),
    Part("rotation_calm", "strategy", "apex/hl_search2.py, apex/fund/hl_shadow.py", SHADOW,
         "Cluster 50, on dates already seen: hedged carry across every pair, refusing coins with a 20 % day in the last 90. CAGR 3.0 %, trailing 12 months +3.27 %, no liquidation, below cash. Fails trade count (28). Only forward results can confirm it. No capital."),
    Part("carry_rotation", "strategy", "apex/hl_search2.py", RETIRED,
         "Cluster 49: 9.2 % uncharged falls to 2.4 % with the registered margin model (15 assumed liquidations, 13 on PURR), DSR 0.34, and to -7.9 % at a 15 % liquidation loss."),
    Part("venue_gap", "strategy", "apex/hl_search2.py", RETIRED,
         "Cluster 46, hedged funding gap against Binance as a stand-in for OKX: development 4.69, holdout -1.69. Earns about 8 %/yr before costs of 9.6 %/yr on the holdout. Not tested on OKX itself."),
    Part("wallet_skill", "strategy", "apex/hl_wallets.py", RETIRED,
         "Cluster 39, seven months: follow_smart 2.22, t 1.64, beat over random wallets t 0.83, and fading the worst wallets also lost. Looks like shared positioning in one regime, not skill. One fixed re-run on or after 2027-05-01."),
    Part("hype_flow", "strategy", "apex/hl_search3.py", RETIRED, "Cluster 52: holdout 1.78, but beats always holding the pair by only 1.0 %/yr at t 0.14. The fee-buyback signal adds nothing."),
    Part("weekly_reversal", "strategy", "apex/hl_search3.py", RETIRED, "Cluster 53: development -0.95."),
    Part("young_short", "strategy", "apex/hl_search2.py", RETIRED, "Cluster 48: development 1.90, holdout -0.69."),
    Part("flow_signals", "strategy", "apex/hl_search2.py", RETIRED, "Cluster 47: liq_reversal -3.34, oi_growth_fade 0.45, both on development."),
    Part("vault_selection", "strategy", "apex/hl_edge.py", RETIRED, "Cluster 40: top five by prior return over volatility Sharpe -0.55, weak data. HLP's own recent return is low: trailing 12 months +7.3 %, 6 months +1.0 %, capital down from $604M to $151M. Not funded."),
    Part("binance_carry", "strategy", "apex/hl_edge.py, apex/fund/hl_shadow.py", SHADOW,
         "Rank by Binance funding, trade on Hyperliquid. Whole record 2024-01 to 2026-09: Sharpe 1.34, CAGR 14.1 %, max DD 15.6 %, t 2.23. All gates but DSR (0.59 of 0.90). Holdout 0.69. Untouched months 2.62, or 2.16 in its live form. Scored forward from 2026-11-05."),
    Part("committee", "llm_signal", "apex/fund/committee.py", SHADOW,
         "Cluster 36, no data yet: four analysts, bull, bear and a coded consensus, each scored alone. Off until APEX_COMMITTEE_PROVIDER is set. Advisory only."),
    Part("throne.momentum", "strategy", "apex/throne/strategies/momentum_strategy.py", SHADOW,
         "Cluster 30: net -0.001 R, gross +0.067 R, control -0.087 R. Cluster 32: no filter or partial exit passes. Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("throne.breakout_rr125", "strategy", "apex/throne/strategies/breakout_strategy.py", SHADOW,
         "Disclosed repair. Cluster 30: net -0.136 R. Default breakout cannot trade (reward:risk gate defect). Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("throne.scalping", "strategy", "apex/throne/strategies/scalping_strategy.py", SHADOW, "Cluster 30: net -0.130 R, gross +0.031 R. Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("throne.liquidity_sweep", "strategy", "apex/throne/strategies/liquidity_sweep.py", SHADOW, "Cluster 30: net -0.179 R, gross -0.031 R. Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("throne.trend_continuation", "strategy", "apex/throne/strategies/trend_continuation.py", SHADOW, "Cluster 30: net -0.201 R, gross -0.001 R. Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("throne.sr_fibo", "strategy", "apex/throne/strategies/sr_fibo_wrapper.py", SHADOW, "Cluster 30: net -0.316 R, gross -0.030 R. Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("throne.mean_reversion", "strategy", "apex/throne/strategies/mean_reversion_strategy.py", SHADOW, "Cluster 30: net -0.496 R on 59 trades. Rebuilt in the lab (228, 4h, ATR exits) and on the trend chassis (235): fails 2020-23 or 2026, see docs/ESTATE_LEDGER.md."),
    Part("analyst.grok", "llm_signal", "apex/desk/analyst.py", RETIRED, "Cluster 31, never ran. The committee replaces the single analyst, on the same scoring terms, and can use Grok."),
    Part("manual_calls", "discretionary", "scripts/call_logger.py", SHADOW, "Owner's live calls, net of 13 bp. No calls or trade export recorded yet."),
    # ---------------------------------------------------------------- tested, not funded
    Part("crypto_bot_lstm", "model", "crypto-bot family; throne/lstm", RETIRED, "OOS IC 0.024, +0.5 bp gross against about 3 bp cost: real signal, too small to trade at retail fees."),
    Part("cnn_1m_online", "model", "apex/deep1m.py", RETIRED, "Cluster 28: IC 0.018 at 15 min, untradeable at 13 bp or 3 bp. No help as a filter (cluster 32)."),
    Part("ml_1m_search", "model", "apex/m1search.py", RETIRED, "Cluster 25: fails development once the cutoff is causal. No help as a filter (cluster 32)."),
    Part("scalp_1m_layering", "strategy", "apex/scalp1m.py", RETIRED, "Cluster 24: 16 variants, best OOS Sharpe 0.19."),
    Part("pyramiding", "strategy", "apex/pyramid.py", RETIRED, "Clusters 22 and 29: layering lowers Sharpe against the no-layer control."),
    Part("volume_breakout_layering", "strategy", "apex/volume_layer.py", RETIRED, "Cluster 23: all variants Sharpe <= 0."),
    Part("ict_smc", "strategy", "apex/smc.py, apex/smc_confluence.py", RETIRED, "Clusters 26-27: wins 34.4 % at 2R; random entries win 34.5 %."),
    Part("hlp_position_signal", "strategy", "apex/hl_edge.py", RETIRED, "Clusters 38 and 41: HLP's net position. Best version 0.86 on development, 0.06 on the holdout."),
    Part("hl_crowding_signals", "strategy", "apex/hl_edge.py", RETIRED, "Clusters 38 and 41: attention fade -2.18; funding gap against Binance 0.33 on development, -2.59 on the holdout for liquid coins."),
    Part("hl_native_book", "strategy", "apex/hl_edge.py", RETIRED, "Cluster 42: carry 0.07 and momentum 0.08 on Hyperliquid's own data; trend 0.06 from 2024. Hybrid book 0.43 on the holdout."),
    Part("positioning_edges", "strategy", "apex/positioning.py", RETIRED, "OI, long/short and taker-flow edges all net negative."),
    Part("funding_carry_harvest", "strategy", "apex/carry.py", RETIRED, "About +10 %/yr in 2024, about 0 by 2026 on the majors. Optional overlay at most."),
    Part("new_listing_short", "strategy", "apex/broad.py", RETIRED, "Sharpe 0.10 after crowded funding and costs."),
    Part("market_making", "strategy", "apex/micro/mm.py", RETIRED, "Spread of 1 tick against retail maker fees. Not at this fee tier."),
    Part("gemini_bot", "llm_signal", "trading_research, PLUGOS engine", RETIRED, "30 calls, -0.22 R per call, about 3 independent bets: weak evidence, poor result."),
    Part("polymarket_bot", "llm_signal", "polymarket-bot", RETIRED, "Live bankroll $19.19 to $6.65."),
    Part("enigma_lstm", "model", "HQ/_REVIEW/enigma_ai_system", RETIRED, "Untested. LSTM on XAUUSD 1-minute through an MT5 demo account; MT5 is ruled out as a venue, and no native gold data is available here."),
    Part("combined_filters", "strategy", "apex/combine_test.py", RETIRED, "Cluster 32: consensus, trend, ML and partial-exit combinations, 14 variants, none passes."),
    Part("miro_fish_swarm", "concept", "THRONE_PILLAR_UPGRADE_SPEC.md", RETIRED, "Never built, never tested. Listed so the gap stays visible."),
    # ---------------------------------------------------------------- the machine
    Part("allocator", "control", "apex/fund/allocator.py", INFRA, "Inverse-vol risk budgets per pod and a book vol target. Pod drawdown rule not adopted (cluster 35: better on crypto, worse on macro), so it only logs."),
    Part("constructor", "control", "apex/fund/fund.py", INFRA, "Nets pods into one book. On its first real cycle gross fell from 0.91 to 0.54."),
    Part("risk_officer", "control", "apex/desk/risk.py, apex/fund/fund.py", INFRA, "Single gate, from Throne's GlobalRiskManager, with tighter limits, plus liquidity and sub-venue limits."),
    Part("executioner", "execution", "apex/desk/execution.py", INFRA, "Single entry point, from Throne's ExecutionRouter. Paper or testnet only."),
    Part("decision_trace", "control", "apex/desk/trace.py", INFRA, "From Throne's decision_trace, now hash-chained."),
    Part("circuit_breaker_controls", "control", "apex/live/control.py", INFRA, "Throne's 5-level breaker and the unified platform's operator controls."),
    Part("superatr_stop_1h", "strategy", "apex/tv_gold.py, apex/fund/estate_shadow.py", SHADOW, "Owner's TradingView SuperATR, slower with a stop (cluster 214). Beat its controls, missed the bar. Forward on the PAXG perp from 2026-11-09."),
    Part("superatr_breadth", "strategy", "apex/tv_gold.py, apex/fund/estate_shadow.py", SHADOW, "The same rule on 10 perps (cluster 219: development 0.92, holdout 1.06). 21 fresh coins 0.38 (220). Forward from 2026-11-09, verdict at 26 weeks."),
    Part("lab_five", "strategy", "apex/strat_lab.py, apex/fund/estate_shadow.py", SHADOW, "Cluster 225: bayesian_trend, scalp_slayer, super_volume, scalper_dd, robot_momentum rebuilt (4h, ATR exits, trend or calm filter). Passed on unseen 2020-23, then all five failed 2026 (cluster 227; blend -4.3 %). Forward records run to their verdict; no capital."),
    Part("bayes_band", "strategy", "apex/bayes_v2.py, apex/fund/estate_shadow.py", SHADOW, "Cluster 231: the owner's Bayesian Trend rebuilt as a vol-targeted 4h trend book (lengths 30/60/120 blended). Net of costs and funding: 2020-23 1.07 (control 0.91, every year up), 2026 1.02, 2024-25 0.47; 20 fresh perps 2020-23 1.20 (control 0.30, cluster 232). Every period positive; DSR at 231 trials 0.01, so not proven by backtest. Crypto only: fails gold, stocks, indices and commodities (233). 30 more unseen Binance perps 2020-26 (238b): 0.63, control p95 0.15, 29 of 30 coins up, 2025 a losing year. Forward from 2026-11-09, verdict at 26 weeks."),
    Part("stack_core", "book", "apex/live/stack_exec.py, apex/fund/estate_shadow.py", SHADOW, "hl_core's carry (5x on paper/testnet, 3x on the unarmed mainnet pilot with 5 % coin cap and 2x gross), no HYPE hedge (2026-11-20 06:00 amendment), the weekend fade and bayes_band at 0.25, as paper orders from 2026-11-20 (HL_EDGE 109, owner's pick, Audit S13); the testnet copy and the unarmed mainnet pilot follow it."),
    Part("stack_lab", "book", "apex/live/stack_exec.py, apex/fund/estate_shadow.py", SHADOW, "full_stack_c plus the bayes_band trend book at 0.12 (cluster 234), as paper orders from 2026-11-08. The lab's five were dropped from its orders on 2026-11-08 after failing 2026 (227) and the regime gate (229); their forward records continue."),
    Part("chassis_two", "strategy", "apex/chassis_lab.py, apex/fund/estate_shadow.py", SHADOW, "Cluster 235: robot_breakout and refined_gold on the trend chassis passed 2020-23 and 2026, each only just above its control. Forward records from 2026-11-09, in no stack."),
    Part("bot_rules", "strategy", "apex/bot_rules.py", RETIRED, "Cluster 237: the crypto bot's breakout and context engines and ai-trading-robot's vote rules, both chassis. None passes 2020-23 and 2026."),
    Part("regime_gate", "control", "apex/regime_gate.py", RETIRED, "Cluster 229: switching rules on and off by their own 90-day form or by BTC trend x vol state. No rule passes; both gated books worse. Not used live."),
    Part("tv_gold_rules", "strategy", "apex/tv_gold.py, apex/estate_screen.py", RETIRED, "CSS, TTrades, Scalp Slayer, V2 and ten more Pine rules (clusters 211 to 222). Fail at real cost. docs/ESTATE_LEDGER.md."),
    Part("throne_lstms", "model", "apex/throne_lstm.py, apex/lstm_v2.py", RETIRED, "Throne's 31 retrained LSTMs and a leak-free rebuild (212, 213). model_crypto has real IC that cannot pay its cost."),
    Part("order_slicing", "execution", "apex/desk/execution.py", INFRA, "From PLUG X INTA's TWAP engine. Testnet orders above $50k go out in up to five slices."),
    Part("regime_detector", "feature", "apex/throne/regime_detector.py", INFRA, "From Throne. Feeds the shadow strategies, as Throne's scheduler does."),
    Part("gates_dsr_pbo", "validation", "apex/research.py, apex/validation/overfit.py", INFRA, "The test every return source has to pass."),
    Part("microstructure", "feature", "apex/micro/features.py", INFRA, "VPIN and LOB features from QUANT-DASH. Recorder ready; no tradeable use yet."),
]


def allocation() -> Dict[str, float]:
    """Book weights: FUNDED parts share equally; everything else gets nothing."""
    funded = [p.name for p in REGISTRY if p.status == FUNDED]
    return {n: 1.0 / len(funded) for n in funded}
